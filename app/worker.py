"""Webhook worker: python -m app.worker

A loop with two jobs, each in its own transaction:
1. fan_out: turn new outbox events into one delivery per subscribed endpoint.
2. deliver_due: POST due deliveries, signed, and record the result; failures retry with backoff.

Rows are claimed with SELECT ... FOR UPDATE SKIP LOCKED, so any number of workers can run side by side: each one
skips rows another worker holds instead of waiting for them or taking them twice.

Delivery is AT LEAST ONCE. Each delivery gets its own transaction: the row stays locked while its request is in
flight and is only marked done when that transaction commits. If the worker dies after the receiver got the request but before the commit, the
delivery is still pending and gets sent again. Receivers dedupe on the event id (Ledger-Event-Id header).
"""

import http.client
import json
import logging
import os
import random
import signal
import threading
import urllib.error
import urllib.request
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.logs import configure_logging
from app.metrics import WEBHOOK_ATTEMPTS
from app.models import OutboxEvent, WebhookDelivery, WebhookEndpoint
from app.webhooks import sign

MAX_ATTEMPTS = 10
BASE_DELAY = 1.0  # seconds before the first retry, at most; doubles each attempt
MAX_DELAY = 3600.0
TIMEOUT = 5.0  # seconds a receiver gets to answer
BATCH = 20

log = logging.getLogger("ledger.worker")


def backoff(attempts: int) -> float:
    """Seconds to wait after `attempts` failures: "full jitter", a random time up to min(cap, base * 2^(n-1)).

    The randomness spreads retries out: if a receiver comes back after an outage, its backlog doesn't all
    arrive in the same second and knock it over again.
    """
    return random.uniform(0, min(MAX_DELAY, BASE_DELAY * 2 ** (attempts - 1)))


def fan_out(session: Session, limit: int = 100) -> int:
    """Create the deliveries for undispatched events. Returns how many events were handled."""
    events = session.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.dispatched_at.is_(None))
        .order_by(OutboxEvent.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    for event in events:
        endpoint_ids = session.scalars(
            select(WebhookEndpoint.id).where(
                WebhookEndpoint.merchant_id == event.merchant_id,
                WebhookEndpoint.enabled,
                or_(func.cardinality(WebhookEndpoint.events) == 0, WebhookEndpoint.events.contains([event.type])),
            )
        ).all()
        if endpoint_ids:
            session.execute(insert(WebhookDelivery)
                            .values([{"event_id": event.id, "endpoint_id": id_} for id_ in endpoint_ids])
                            .on_conflict_do_nothing())  # the unique (event, endpoint) pair: never two deliveries
        event.dispatched_at = func.now()
    session.commit()
    return len(events)


def deliver_due(session: Session, limit: int = BATCH) -> int:
    """Send up to `limit` due deliveries, ONE PER TRANSACTION. Returns how many were attempted.

    Committing after each send means a crash re-sends only the delivery that was in flight, not every one sent
    earlier in the batch, and a replay waiting on a row's lock waits for one request, not for twenty.
    """
    attempted: list[int] = []
    while len(attempted) < limit:
        row = session.execute(
            select(WebhookDelivery, OutboxEvent, WebhookEndpoint)
            .join(OutboxEvent, OutboxEvent.id == WebhookDelivery.event_id)
            .join(WebhookEndpoint, WebhookEndpoint.id == WebhookDelivery.endpoint_id)
            .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= func.now(),
                   WebhookDelivery.id.not_in(attempted))  # at most one attempt per delivery per call
            .order_by(WebhookDelivery.next_attempt_at)
            .limit(1)
            .with_for_update(of=WebhookDelivery, skip_locked=True)
            .execution_options(populate_existing=True)
        ).first()
        if row is None:
            break
        delivery, event, endpoint = row
        attempted.append(delivery.id)
        status_code, error = send(endpoint.url, endpoint.secret, event)
        delivery.attempts += 1
        delivery.last_status_code, delivery.last_error = status_code, error
        succeeded = status_code is not None and 200 <= status_code < 300
        WEBHOOK_ATTEMPTS.labels("success" if succeeded else "failure").inc()
        if succeeded:
            delivery.status, delivery.delivered_at = "succeeded", func.clock_timestamp()
        elif delivery.attempts >= MAX_ATTEMPTS:
            delivery.status = "failed"  # stops here; POST /webhook-deliveries/{id}/replay sends it again
        else:
            delivery.next_attempt_at = func.clock_timestamp() + timedelta(seconds=backoff(delivery.attempts))
        log.info("webhook delivery", extra={"delivery_id": delivery.id, "event_id": event.id,
                                            "attempt": delivery.attempts, "status_code": status_code,
                                            "result": delivery.status, "error": error})
        session.commit()
    return len(attempted)


def event_body(event: OutboxEvent) -> str:
    return json.dumps({"id": event.id, "type": event.type, "created_at": event.created_at.isoformat(),
                       "data": event.payload}, sort_keys=True, separators=(",", ":"))


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx counts as a failure: following it would send a signed request somewhere unchecked


_opener = urllib.request.build_opener(_NoRedirects)


def send(url: str, secret: str, event: OutboxEvent) -> tuple[int | None, str | None]:
    """POST one event. Returns (HTTP status or None if there was no answer, error text or None)."""
    body = event_body(event)
    request = urllib.request.Request(url, data=body.encode(), method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "ledger-webhooks",
        "Ledger-Event-Id": str(event.id),
        "Ledger-Signature": sign(secret, body),
    })
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            return response.status, None
    except urllib.error.HTTPError as error:  # the receiver answered, with a non-2xx status
        return error.code, f"HTTP {error.code}"
    # No usable answer: refused, DNS, timeout (all OSErrors), a reply that isn't HTTP (HTTPException), a bad URL
    # (ValueError). Each is a failed attempt; letting one escape would roll back the work and stall the queue.
    except (OSError, http.client.HTTPException, ValueError) as error:
        return None, f"{type(error).__name__}: {error}"[:500]


def run_forever(stop: threading.Event, poll_interval: float = 1.0) -> None:
    while not stop.is_set():
        try:
            with SessionLocal() as session:
                handled = fan_out(session)
            with SessionLocal() as session:
                handled += deliver_due(session)
        except Exception:  # a database restart must not kill the worker: log, wait, try again
            log.exception("worker loop failed")
            handled = 0
        if not handled:
            stop.wait(poll_interval)  # nothing to do: sleep, but wake at once on shutdown


def main() -> None:
    configure_logging()
    from prometheus_client import start_http_server
    start_http_server(int(os.environ.get("WORKER_METRICS_PORT", "9100")))  # GET :9100/metrics
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())  # finish the current loop, then exit
    log.info("worker started")
    run_forever(stop)
    log.info("worker stopped")


if __name__ == "__main__":
    main()

import logging
import os
import re
import time
import uuid
from typing import Annotated

from fastapi import Depends, FastAPI, Path, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, generate_latest, multiprocess
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.admission import AdmissionControl
from app.db import get_session
from app.errors import ApiError, install_error_handlers
from app.idempotency import request_fingerprint, run_once
from app.logs import configure_logging, request_id
from app.metrics import LATENCY, REQUESTS, LedgerCollector
from app.ledger import capture_hold, create_hold, refund_hold, reverse_entry, transfer, void_hold
from app.merchants import current_merchant
from app.webhooks import new_secret, replay_delivery
from app.models import Account, JournalEntry, Merchant, OutboxEvent, Posting, WebhookDelivery, WebhookEndpoint
from app.money import BIGINT_MAX
from app.schemas import (AccountCreate, AccountEntryOut, AccountEntryPage, AccountOut, DeliveryOut, EventOut, EventPage, HoldCapture, HoldCreate, HoldOut, RefundCreate, RefundOut,
                         ReversalOut, TransferCreate, TransferOut, WebhookEndpointCreate, WebhookEndpointOut)

configure_logging()
log = logging.getLogger("ledger.api")
app = FastAPI(title="Ledger")
install_error_handlers(app)
LEDGER_STATE = LedgerCollector()
REGISTRY.register(LEDGER_STATE)
# Added before the logging middleware, so it sits inside it: a request's logged duration includes its wait.
app.add_middleware(AdmissionControl)

REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


@app.middleware("http")
async def log_request(request: Request, call_next):
    """One log line per request, and the request id on every line logged while handling it.

    A caller's X-Request-Id is kept (so one id follows a request across services) if it looks safe to log;
    otherwise a new one is made. Either way it is sent back in the response.
    """
    incoming = request.headers.get("X-Request-Id", "")
    request_id.set(incoming if REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex)
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-Id"] = request_id.get()
        return response
    except Exception:
        log.exception("unhandled error")  # the 500 itself is answered by the error handler
        raise
    finally:
        seconds = time.perf_counter() - started
        route = request.scope.get("route")
        # The template (/accounts/{account_id}), not the ids: one time series per endpoint, not one per account.
        path = route.path if route else "unmatched"
        REQUESTS.labels(request.method, path, str(status)).inc()
        LATENCY.labels(request.method, path).observe(seconds)
        log.info("request", extra={"method": request.method, "route": path, "status": status,
                                   "duration_ms": round(seconds * 1000, 2),
                                   "merchant_id": getattr(request.state, "merchant_id", None)})

DbSession = Annotated[Session, Depends(get_session)]
CurrentMerchant = Annotated[Merchant, Depends(current_merchant)]
Fingerprint = Annotated[tuple[str, str], Depends(request_fingerprint)]  # requires the Idempotency-Key header
PathId = Annotated[int, Path(gt=0, le=BIGINT_MAX)]  # larger ids would overflow BIGINT and become a 500
After = Annotated[int, Query(ge=0, le=BIGINT_MAX)]  # cursor: return items with an id above this
Limit = Annotated[int, Query(ge=1, le=100)]


@app.get("/metrics", include_in_schema=False)
def metrics():
    """Prometheus scrape target. Counts and timings only: no merchant data, so no API key needed."""
    registry = REGISTRY
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):  # several worker processes: add up the numbers of all of them
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        registry.register(LEDGER_STATE)
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health(session: DbSession):
    session.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.post("/accounts", status_code=201, response_model=AccountOut)
def create_account(body: AccountCreate, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        account = Account(merchant_id=merchant.id, **body.model_dump())
        session.add(account)
        session.flush()  # INSERT ... RETURNING loads id, balance, available and created_at
        return AccountOut.model_validate(account)

    return run_once(session, merchant.id, fingerprint, 201, work)


@app.get("/accounts/{account_id}", response_model=AccountOut)
def get_account(account_id: PathId, merchant: CurrentMerchant, session: DbSession):
    account = session.scalar(select(Account).where(Account.id == account_id, Account.merchant_id == merchant.id))
    if account is None:  # another merchant's account gets the same answer as a missing one
        raise ApiError(404, "account_not_found", "Account not found")
    return account


@app.get("/accounts/{account_id}/entries", response_model=AccountEntryPage)
def list_account_entries(account_id: PathId, merchant: CurrentMerchant, session: DbSession, after: After = 0,
                         limit: Limit = 50):
    """Every posting on the account, oldest first: the history its balance is the sum of."""
    get_account(account_id, merchant, session)  # 404 unless it is this merchant's account
    rows = session.execute(
        select(Posting, JournalEntry)
        .join(JournalEntry, JournalEntry.id == Posting.entry_id)
        .where(Posting.account_id == account_id, Posting.id > after)
        .order_by(Posting.id).limit(limit + 1)
    ).all()
    page = rows[:limit]
    return AccountEntryPage(
        data=[AccountEntryOut(id=posting.id, entry_id=entry.id, kind=entry.kind, amount=posting.amount,
                              currency=posting.currency, description=entry.description,
                              reverses_entry_id=entry.reverses_entry_id, created_at=entry.created_at)
              for posting, entry in page],
        next_after=page[-1][0].id if len(rows) > limit else None,
    )


@app.post("/transfers", status_code=201, response_model=TransferOut)
def create_transfer(body: TransferCreate, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        entry_id = transfer(session, merchant.id, body.from_account_id, body.to_account_id, body.amount,
                            body.currency, body.description)
        return TransferOut(id=entry_id, **body.model_dump())

    return run_once(session, merchant.id, fingerprint, 201, work)


@app.post("/holds", status_code=201, response_model=HoldOut)
def post_hold(body: HoldCreate, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        return HoldOut.model_validate(create_hold(session, merchant.id, body.account_id, body.amount, body.currency))

    return run_once(session, merchant.id, fingerprint, 201, work)


@app.post("/holds/{hold_id}/capture", response_model=HoldOut)
def post_capture(hold_id: PathId, body: HoldCapture, merchant: CurrentMerchant, session: DbSession,
                 fingerprint: Fingerprint):
    def work():
        return HoldOut.model_validate(capture_hold(session, merchant.id, hold_id, body.to_account_id, body.amount))

    return run_once(session, merchant.id, fingerprint, 200, work)


@app.post("/holds/{hold_id}/void", response_model=HoldOut)
def post_void(hold_id: PathId, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        return HoldOut.model_validate(void_hold(session, merchant.id, hold_id))

    return run_once(session, merchant.id, fingerprint, 200, work)


@app.post("/refunds", status_code=201, response_model=RefundOut)
def post_refund(body: RefundCreate, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        return RefundOut.model_validate(refund_hold(session, merchant.id, body.hold_id, body.amount))

    return run_once(session, merchant.id, fingerprint, 201, work)


@app.post("/entries/{entry_id}/reverse", status_code=201, response_model=ReversalOut)
def post_reversal(entry_id: PathId, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        return ReversalOut.model_validate(reverse_entry(session, merchant.id, entry_id))

    return run_once(session, merchant.id, fingerprint, 201, work)


@app.post("/webhook-endpoints", status_code=201, response_model=WebhookEndpointOut)
def create_webhook_endpoint(body: WebhookEndpointCreate, merchant: CurrentMerchant, session: DbSession,
                            fingerprint: Fingerprint):
    def work():
        endpoint = WebhookEndpoint(merchant_id=merchant.id, url=str(body.url), events=sorted(set(body.events)),
                                   secret=new_secret())
        session.add(endpoint)
        session.flush()
        return WebhookEndpointOut.model_validate(endpoint)

    return run_once(session, merchant.id, fingerprint, 201, work)


@app.get("/events", response_model=EventPage)
def list_events(merchant: CurrentMerchant, session: DbSession, after: After = 0, limit: Limit = 50):
    """The merchant's events, oldest first, with what happened to each webhook delivery."""
    events = session.scalars(
        select(OutboxEvent).where(OutboxEvent.merchant_id == merchant.id, OutboxEvent.id > after)
        .order_by(OutboxEvent.id).limit(limit + 1)  # one extra row tells us whether another page exists
    ).all()
    page = events[:limit]
    deliveries = session.scalars(select(WebhookDelivery).where(WebhookDelivery.event_id.in_([e.id for e in page]))
                                 .order_by(WebhookDelivery.id)).all()
    by_event = {}
    for delivery in deliveries:
        by_event.setdefault(delivery.event_id, []).append(DeliveryOut.model_validate(delivery))
    return EventPage(
        data=[EventOut(id=e.id, type=e.type, created_at=e.created_at, data=e.payload, deliveries=by_event.get(e.id, []))
              for e in page],
        next_after=page[-1].id if len(events) > limit else None,
    )


@app.post("/webhook-deliveries/{delivery_id}/replay", response_model=DeliveryOut)
def post_replay(delivery_id: PathId, merchant: CurrentMerchant, session: DbSession, fingerprint: Fingerprint):
    def work():
        return DeliveryOut.model_validate(replay_delivery(session, merchant.id, delivery_id))

    return run_once(session, merchant.id, fingerprint, 200, work)

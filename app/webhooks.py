"""Webhook signatures, the same scheme Stripe uses.

Header: Ledger-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<body>")>

Signing the timestamp with the body means a captured request can't be replayed later with a new time:
receivers check the signature, then reject timestamps older than TOLERANCE seconds.
"""

import hashlib
import hmac
import secrets
import time

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import WebhookDelivery, WebhookEndpoint

TOLERANCE = 300  # seconds


def new_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def sign(secret: str, body: str, timestamp: int | None = None) -> str:
    timestamp = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify(secret: str, header: str, body: str, now: float | None = None) -> bool:
    """What a receiver runs. True only for a correct signature made less than TOLERANCE seconds ago."""
    try:
        parts = dict(part.split("=", 1) for part in header.split(","))
        timestamp = int(parts["t"])
    except (KeyError, ValueError):
        return False
    now = time.time() if now is None else now
    if abs(now - timestamp) > TOLERANCE:
        return False
    expected = sign(secret, body, timestamp).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))  # constant time: no timing hints for forgers


def replay_delivery(session: Session, merchant_id: int, delivery_id: int) -> WebhookDelivery:
    """Queue a finished delivery (failed, or succeeded but lost by the receiver) to be sent again now."""
    delivery = session.scalar(
        select(WebhookDelivery)
        .join(WebhookEndpoint, WebhookEndpoint.id == WebhookDelivery.endpoint_id)
        .where(WebhookDelivery.id == delivery_id, WebhookEndpoint.merchant_id == merchant_id)
        # If a worker is sending it right now, wait for its result instead of racing it.
        .with_for_update(of=WebhookDelivery)
        .execution_options(populate_existing=True)
    )
    if delivery is None:
        raise ApiError(404, "delivery_not_found", "Delivery not found")
    if delivery.status == "pending":
        raise ApiError(409, "delivery_pending", "This delivery is already queued")
    delivery.status, delivery.attempts, delivery.next_attempt_at = "pending", 0, func.now()
    session.flush()
    return delivery

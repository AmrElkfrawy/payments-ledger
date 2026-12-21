"""Webhook signatures, the same scheme Stripe uses.

Header: Ledger-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<body>")>

Signing the timestamp with the body means a captured request can't be replayed later with a new time:
receivers check the signature, then reject timestamps older than TOLERANCE seconds.
"""

import hashlib
import hmac
import secrets
import time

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

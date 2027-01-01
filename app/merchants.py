"""Merchants and their API keys.

A key looks like `ldg_<prefix>_<secret>`. The prefix is public (safe to show in logs and dashboards) and
finds the merchant's row; the SHA-256 of the whole key is compared to prove the caller holds it.
A fast hash is enough here: the secret is 256 random bits, so there is nothing to brute-force. Slow hashes
(bcrypt, argon2) are for human passwords, which are short and guessable.
"""

import hashlib
import hmac
import secrets

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.errors import ApiError
from app.models import Merchant


def new_api_key() -> tuple[str, str, str]:
    """Returns (key, prefix, hash). Show the key once; store only the prefix and hash."""
    prefix = secrets.token_hex(6)
    key = f"ldg_{prefix}_{secrets.token_urlsafe(32)}"
    return key, prefix, _hash(key)


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_merchant(session: Session, name: str) -> tuple[Merchant, str]:
    """Creates a merchant and returns it with its API key. The caller commits."""
    key, prefix, key_hash = new_api_key()
    merchant = Merchant(name=name, api_key_prefix=prefix, api_key_hash=key_hash)
    session.add(merchant)
    session.flush()
    return merchant, key


# Declares Bearer auth in the OpenAPI spec (the Authorize button in /docs).
# auto_error=False: a missing key gets our own 401 error shape, not FastAPI's.
bearer = HTTPBearer(auto_error=False, description="Merchant API key: ldg_<prefix>_<secret>")


def current_merchant(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
                     session: Session = Depends(get_session)) -> Merchant:
    """FastAPI dependency: the merchant whose API key is in `Authorization: Bearer <key>`, or 401."""
    key = credentials.credentials if credentials else ""
    parts = key.split("_", 2)  # the secret may contain "_", the prefix never does
    if len(parts) != 3 or parts[0] != "ldg":
        raise ApiError(401, "unauthorized", "Missing or malformed API key")

    merchant = session.scalar(select(Merchant).where(Merchant.api_key_prefix == parts[1]))
    # compare_digest takes the same time whether the first or the last character differs,
    # so response timing can't reveal how much of a guessed key was right.
    if merchant is None or not hmac.compare_digest(merchant.api_key_hash, _hash(key)):
        raise ApiError(401, "unauthorized", "Invalid API key")
    request.state.merchant_id = merchant.id  # for the request log line
    return merchant

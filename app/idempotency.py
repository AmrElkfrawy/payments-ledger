"""Idempotency keys: a POST sent twice with the same `Idempotency-Key` runs once.

Everything happens in the request's single transaction:
1. Try a transaction-scoped advisory lock on (merchant, key). If another request holds it, the same key is
   in flight right now: answer 409 at once instead of waiting.
2. If the key was already used (within 24 hours): same request -> replay the stored response;
   different request -> 422.
3. Otherwise do the work, store the response under the key, and commit both together.

The primary key (merchant_id, key) is the final guarantee: even without the lock, a second INSERT of the
same key can't commit, so the work can't happen twice. The lock only turns that into a clean 409.
"""

import hashlib
import json
from collections.abc import Callable
from typing import Annotated

from fastapi import Header, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from app.errors import ApiError, error_response
from app.models import IdempotencyKey

IdempotencyHeader = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


async def request_fingerprint(request: Request, key: IdempotencyHeader) -> tuple[str, str]:
    """FastAPI dependency: (key, SHA-256 of method + path + canonical JSON body).

    Canonical JSON (sorted keys, no spaces) means the same request with different whitespace or field order
    still counts as the same request.
    """
    raw = await request.body()
    try:
        body = json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":"))
    except ValueError:  # not JSON: validation will reject it anyway
        body = raw.decode(errors="replace")
    return key, hashlib.sha256(f"{request.method} {request.url.path}\n{body}".encode()).hexdigest()


def run_once(session: Session, merchant_id: int, fingerprint: tuple[str, str], status_code: int,
             work: Callable[[], BaseModel]) -> Response:
    """Run `work` at most once per (merchant, key) and commit. Returns the response to send, original or replayed."""
    key, request_hash = fingerprint

    if not session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtextextended(key, merchant_id)))):
        raise ApiError(409, "request_in_progress", "A request with this Idempotency-Key is still running")

    # shortcut: expired keys are removed lazily, when reused; add a periodic cleanup job if the table grows.
    session.execute(delete(IdempotencyKey).where(
        IdempotencyKey.merchant_id == merchant_id, IdempotencyKey.key == key,
        IdempotencyKey.created_at < func.now() - text("interval '24 hours'")))
    stored = session.get(IdempotencyKey, (merchant_id, key))
    if stored is not None:
        if stored.request_hash != request_hash:
            raise ApiError(422, "idempotency_key_reused", "This Idempotency-Key was used for a different request")
        return _response(stored.response_body, stored.response_code, replayed=True)

    try:
        with session.begin_nested():  # a savepoint: on a business error, undo the work but keep the key
            body, code = work().model_dump_json(), status_code
    except ApiError as error:  # e.g. insufficient funds: stored too, so a retry gets the same answer
        body, code = error_response(error.status, error.code, error.message, error.field).body.decode(), error.status
    session.add(IdempotencyKey(merchant_id=merchant_id, key=key, request_hash=request_hash,
                               response_code=code, response_body=body))
    session.commit()
    return _response(body, code, replayed=False)


def _response(body: str, status_code: int, replayed: bool) -> Response:
    return Response(content=body, status_code=status_code, media_type="application/json",
                    headers={"Idempotent-Replayed": str(replayed).lower()})

"""Events for webhooks. emit() only adds a row to the caller's transaction: it commits or rolls back with the money."""

from sqlalchemy.orm import Session

from app.models import OutboxEvent

EVENT_TYPES = ("transfer.created", "hold.created", "hold.captured", "hold.voided", "refund.created",
               "entry.reversed")


def emit(session: Session, merchant_id: int, type: str, payload: dict) -> None:
    assert type in EVENT_TYPES, type
    session.add(OutboxEvent(merchant_id=merchant_id, type=type, payload=payload))

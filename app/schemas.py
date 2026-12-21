"""Request and response bodies. Strict types: the API never guesses what a client meant."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, StrictBool, StrictInt

from app.money import BIGINT_MAX, Amount, Currency
from app.outbox import EVENT_TYPES

Id = Annotated[StrictInt, Field(gt=0, le=BIGINT_MAX)]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a misspelled field is an error, not silently ignored


class AccountCreate(Request):
    currency: Currency
    kind: Literal["merchant", "customer", "fees", "external"]
    allow_negative: StrictBool = False


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    currency: str
    kind: str
    allow_negative: bool
    balance: int
    available: int
    created_at: datetime


class TransferCreate(Request):
    from_account_id: Id
    to_account_id: Id
    amount: Amount
    currency: Currency
    description: str = Field(default="", max_length=500)


class TransferOut(BaseModel):
    id: int  # the journal entry id
    from_account_id: int
    to_account_id: int
    amount: int
    currency: str
    description: str


class HoldCreate(Request):
    account_id: Id
    amount: Amount
    currency: Currency


class HoldCapture(Request):
    to_account_id: Id
    amount: Amount | None = None  # default: capture the whole hold


class HoldOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: int
    currency: str
    amount: int
    status: str
    captured_amount: int | None
    capture_entry_id: int | None
    created_at: datetime


class RefundCreate(Request):
    hold_id: Id
    amount: Amount | None = None  # default: everything not refunded yet


class RefundOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    hold_id: int
    amount: int
    entry_id: int
    created_at: datetime


class ReversalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    reverses_entry_id: int
    created_at: datetime


EventType = Literal[EVENT_TYPES]


class WebhookEndpointCreate(Request):
    url: Annotated[AnyHttpUrl, Field(max_length=2000)]
    events: list[EventType] = Field(default=[], max_length=len(EVENT_TYPES))  # empty = every event type


class WebhookEndpointOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    events: list[str]
    enabled: bool
    secret: str  # shown in this response only: store it to check the Ledger-Signature header
    created_at: datetime


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_id: int
    endpoint_id: int
    status: str
    attempts: int
    next_attempt_at: datetime
    last_status_code: int | None
    last_error: str | None
    delivered_at: datetime | None


class EventOut(BaseModel):
    id: int
    type: str
    created_at: datetime
    data: dict
    deliveries: list[DeliveryOut]


class EventPage(BaseModel):
    data: list[EventOut]
    next_after: int | None  # pass as ?after= for the next page; null on the last page


class AccountEntryOut(BaseModel):
    id: int  # the posting id: the cursor for ?after=
    entry_id: int
    kind: str
    amount: int  # signed, for this account: positive = money in
    currency: str
    description: str
    reverses_entry_id: int | None
    created_at: datetime


class AccountEntryPage(BaseModel):
    data: list[AccountEntryOut]
    next_after: int | None

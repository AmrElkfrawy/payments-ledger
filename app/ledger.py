"""Money movements. Each function does its writes in the caller's session; the caller commits."""

from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Account, Hold, JournalEntry, Posting, Refund
from app.outbox import emit


def transfer(session: Session, merchant_id: int, from_id: int, to_id: int, amount: int, currency: str,
             description: str = "") -> int:
    """Move `amount` minor units from one of the merchant's accounts to another. Returns the entry id."""
    check_amount(amount)
    if from_id == to_id:
        raise ApiError(422, "same_account", "Cannot transfer to the same account", "to")

    accounts = lock_accounts(session, merchant_id, from_id, to_id)
    source, target = accounts[from_id], accounts[to_id]
    if source.currency != currency or target.currency != currency:
        raise ApiError(422, "currency_mismatch", "Both accounts must be in the transfer currency", "currency")
    # Checked only now, while holding the lock: a value read before locking may already be stale.
    if not source.allow_negative and source.available < amount:
        raise ApiError(422, "insufficient_funds", "Not enough available balance", "amount")

    entry_id = post_entry(session, merchant_id, "transfer", source, target, amount, description)
    emit(session, merchant_id, "transfer.created", {"entry_id": entry_id, "from_account_id": from_id,
         "to_account_id": to_id, "amount": amount, "currency": currency, "description": description})
    return entry_id


def create_hold(session: Session, merchant_id: int, account_id: int, amount: int, currency: str) -> Hold:
    """Reserve `amount` on the account: `available` drops, `balance` stays. No money moves, so no entry."""
    check_amount(amount)
    account = lock_accounts(session, merchant_id, account_id)[account_id]
    if account.currency != currency:
        raise ApiError(422, "currency_mismatch", "The account is not in the hold currency", "currency")
    if not account.allow_negative and account.available < amount:
        raise ApiError(422, "insufficient_funds", "Not enough available balance", "amount")

    account.available -= amount
    hold = Hold(account_id=account.id, currency=currency, amount=amount)
    session.add(hold)
    session.flush()
    emit(session, merchant_id, "hold.created", {"hold_id": hold.id, "account_id": account.id, "amount": amount,
         "currency": currency})
    return hold


def capture_hold(session: Session, merchant_id: int, hold_id: int, to_account_id: int,
                 amount: int | None = None) -> Hold:
    """Move `amount` (default: all of it) of an active hold to another account; release the rest."""
    hold = _lock_active_hold(session, merchant_id, hold_id)
    amount = hold.amount if amount is None else amount
    check_amount(amount)
    if amount > hold.amount:
        raise ApiError(422, "invalid_amount", "Cannot capture more than the hold", "amount")
    if to_account_id == hold.account_id:
        raise ApiError(422, "same_account", "Cannot capture to the held account", "to_account_id")

    accounts = lock_accounts(session, merchant_id, hold.account_id, to_account_id)
    source, target = accounts[hold.account_id], accounts[to_account_id]
    if target.currency != hold.currency:
        raise ApiError(422, "currency_mismatch", "The target account is not in the hold currency", "to_account_id")

    source.available += hold.amount  # release the whole reservation, then move only what is captured
    entry_id = post_entry(session, merchant_id, "capture", source, target, amount)
    hold.status, hold.captured_amount, hold.capture_entry_id = "captured", amount, entry_id
    session.flush()
    emit(session, merchant_id, "hold.captured", {"hold_id": hold.id, "account_id": hold.account_id,
         "to_account_id": to_account_id, "captured_amount": amount, "currency": hold.currency, "entry_id": entry_id})
    return hold


def void_hold(session: Session, merchant_id: int, hold_id: int) -> Hold:
    """Release an active hold: `available` goes back up, nothing moves."""
    hold = _lock_active_hold(session, merchant_id, hold_id)
    account = lock_accounts(session, merchant_id, hold.account_id)[hold.account_id]
    account.available += hold.amount
    hold.status = "voided"
    session.flush()
    emit(session, merchant_id, "hold.voided", {"hold_id": hold.id, "account_id": hold.account_id,
         "amount": hold.amount, "currency": hold.currency})
    return hold


def refund_hold(session: Session, merchant_id: int, hold_id: int, amount: int | None = None) -> Refund:
    """Give back `amount` (default: everything not refunded yet) of a captured hold.

    The money goes from the account the capture paid into back to the held account.
    """
    hold = _lock_hold(session, merchant_id, hold_id)
    if hold.status != "captured":
        raise ApiError(409, "hold_not_captured", f"Only a captured hold can be refunded; this one is {hold.status}")
    # Read under the hold's lock: another refund of this hold waits for us, so this total can't go stale.
    # sum() of BIGINT is NUMERIC in PostgreSQL (a Decimal in Python): cast it back, money stays int.
    refunded = session.scalar(select(cast(func.coalesce(func.sum(Refund.amount), 0), BigInteger))
                              .where(Refund.hold_id == hold.id))
    remaining = hold.captured_amount - refunded
    if remaining == 0:
        raise ApiError(409, "fully_refunded", "This hold has already been fully refunded")
    amount = remaining if amount is None else amount
    check_amount(amount)
    if amount > remaining:
        raise ApiError(422, "refund_exceeds_capture", f"Only {remaining} is left to refund", "amount")

    paid_to = session.scalar(select(Posting.account_id)  # the capture's other side: who received the money
                             .where(Posting.entry_id == hold.capture_entry_id, Posting.amount > 0))
    accounts = lock_accounts(session, merchant_id, hold.account_id, paid_to)
    source, target = accounts[paid_to], accounts[hold.account_id]
    if not source.allow_negative and source.available < amount:
        raise ApiError(422, "insufficient_funds", "The account the capture paid into doesn't have enough available",
                       "amount")

    entry_id = post_entry(session, merchant_id, "refund", source, target, amount)
    refund = Refund(hold_id=hold.id, amount=amount, entry_id=entry_id)
    session.add(refund)
    session.flush()
    emit(session, merchant_id, "refund.created", {"refund_id": refund.id, "hold_id": hold.id, "amount": amount,
         "currency": hold.currency, "entry_id": entry_id})
    return refund


def reverse_entry(session: Session, merchant_id: int, entry_id: int) -> JournalEntry:
    """Undo a transfer with a new entry of opposite postings. History is never edited, only added to."""
    entry = session.scalar(
        select(JournalEntry)
        .where(JournalEntry.id == entry_id, JournalEntry.merchant_id == merchant_id)
        # FOR NO KEY UPDATE: a second reversal of this entry waits here, but rows that only reference the
        # entry (its postings, a refund of a capture) aren't blocked, as they would be by FOR UPDATE.
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if entry is None:
        raise ApiError(404, "entry_not_found", "Entry not found")
    if entry.kind != "transfer":  # a capture is undone by a refund; reversing a reversal would just redo it
        raise ApiError(422, "not_reversible", f"Only transfers can be reversed, this entry is a {entry.kind}")
    # Checked after the lock, like a hold's status. The unique index on reverses_entry_id is the final guard.
    if session.scalar(select(JournalEntry.id).where(JournalEntry.reverses_entry_id == entry.id)) is not None:
        raise ApiError(409, "already_reversed", "This entry has already been reversed")

    postings = session.scalars(select(Posting).where(Posting.entry_id == entry.id).order_by(Posting.id)).all()
    accounts = lock_accounts(session, merchant_id, *{posting.account_id for posting in postings})
    for posting in postings:  # an account that received money gives it back: it must still have it
        account = accounts[posting.account_id]
        if posting.amount > 0 and not account.allow_negative and account.available < posting.amount:
            raise ApiError(422, "insufficient_funds", "An account this transfer paid into no longer has the money")

    reversal = JournalEntry(merchant_id=merchant_id, kind="reversal", reverses_entry_id=entry.id)
    session.add(reversal)
    session.flush()
    for posting in postings:
        session.add(Posting(entry_id=reversal.id, account_id=posting.account_id, currency=posting.currency,
                            amount=-posting.amount))
        accounts[posting.account_id].balance -= posting.amount
        accounts[posting.account_id].available -= posting.amount
    session.flush()
    emit(session, merchant_id, "entry.reversed", {"entry_id": reversal.id, "reverses_entry_id": entry.id})
    return reversal


def _lock_active_hold(session: Session, merchant_id: int, hold_id: int) -> Hold:
    hold = _lock_hold(session, merchant_id, hold_id)
    # Checked after the lock: a second capture waiting here sees the first one's result, not a stale "active".
    if hold.status != "active":
        raise ApiError(409, "hold_not_active", f"Hold is already {hold.status}")
    return hold


def _lock_hold(session: Session, merchant_id: int, hold_id: int) -> Hold:
    """Lock the merchant's hold (FOR UPDATE OF holds only, not the joined account).

    Lock order everywhere: the hold first, then accounts by id. Nothing locks an account and then a hold,
    so the two kinds of lock can never wait on each other in a circle.
    """
    hold = session.scalar(
        select(Hold)
        .join(Account, Account.id == Hold.account_id)
        .where(Hold.id == hold_id, Account.merchant_id == merchant_id)
        .with_for_update(of=Hold)
        .execution_options(populate_existing=True)  # see lock_accounts
    )
    if hold is None:
        raise ApiError(404, "hold_not_found", "Hold not found")
    return hold


def check_amount(amount: object, field: str = "amount") -> None:
    if type(amount) is not int or amount <= 0:  # bool is an int subclass; a negative amount would reverse the move
        raise ApiError(422, "invalid_amount", "Amount must be a positive integer of minor units", field)


def lock_accounts(session: Session, merchant_id: int, *account_ids: int) -> dict[int, Account]:
    """Lock the merchant's accounts with SELECT ... FOR UPDATE, lowest id first, and return them by id.

    Every caller locks in the same order, so A->B and B->A queue behind each other instead of each holding
    one lock and waiting forever for the other (deadlock).

    The order only holds per transaction. To combine several operations in one transaction (say a hold and its
    capture), first lock every account they will touch with one call to this function; the operations then
    re-lock rows the transaction already holds, which never waits.
    """
    locked = session.scalars(
        select(Account)
        .where(Account.id.in_(account_ids), Account.merchant_id == merchant_id)
        .order_by(Account.id)
        .with_for_update()
        # Overwrite any copy this session already holds: the lock is only useful if we read the locked values.
        .execution_options(populate_existing=True)
    ).all()
    if len(locked) != len(set(account_ids)):  # missing, or another merchant's: same answer, so ids don't leak
        raise ApiError(404, "account_not_found", "Account not found")
    return {account.id: account for account in locked}


def post_entry(session: Session, merchant_id: int, kind: str, source: Account, target: Account, amount: int,
               description: str = "") -> int:
    """Write a two-posting entry moving `amount` from source to target and update both balances.

    The caller must hold both account locks and have checked the amount. Returns the entry id.
    """
    entry = JournalEntry(merchant_id=merchant_id, kind=kind, description=description)
    session.add(entry)
    session.flush()  # assigns entry.id
    session.add_all([
        Posting(entry_id=entry.id, account_id=source.id, currency=source.currency, amount=-amount),
        Posting(entry_id=entry.id, account_id=target.id, currency=target.currency, amount=amount),
    ])
    source.balance -= amount
    source.available -= amount
    target.balance += amount
    target.available += amount
    session.flush()
    return entry.id

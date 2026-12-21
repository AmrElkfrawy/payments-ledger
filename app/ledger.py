"""Money movements. Each function does its writes in the caller's session; the caller commits."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Account, JournalEntry, Posting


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

    return post_entry(session, merchant_id, "transfer", source, target, amount, description)


def check_amount(amount: object, field: str = "amount") -> None:
    if type(amount) is not int or amount <= 0:  # bool is an int subclass; a negative amount would reverse the move
        raise ApiError(422, "invalid_amount", "Amount must be a positive integer of minor units", field)


def lock_accounts(session: Session, merchant_id: int, *account_ids: int) -> dict[int, Account]:
    """Lock the merchant's accounts with SELECT ... FOR UPDATE, lowest id first, and return them by id.

    Every caller locks in the same order, so A->B and B->A queue behind each other instead of each holding
    one lock and waiting forever for the other (deadlock).
    """
    locked = session.scalars(
        select(Account)
        .where(Account.id.in_(account_ids), Account.merchant_id == merchant_id)
        .order_by(Account.id)
        .with_for_update()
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

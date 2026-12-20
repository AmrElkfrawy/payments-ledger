"""Money movements. Each function does its writes in the caller's session; the caller commits."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, JournalEntry, Posting


class LedgerError(Exception):
    def __init__(self, status: int, code: str, message: str, field: str | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.field = status, code, message, field


def transfer(session: Session, merchant_id: int, from_id: int, to_id: int, amount: int, currency: str,
             description: str = "") -> int:
    """Move `amount` minor units from one of the merchant's accounts to another. Returns the entry id."""
    if type(amount) is not int or amount <= 0:  # bool is an int subclass; a negative amount would reverse the transfer
        raise LedgerError(422, "invalid_amount", "Amount must be a positive integer of minor units", "amount")
    if from_id == to_id:
        raise LedgerError(422, "same_account", "Cannot transfer to the same account", "to")

    # Lock both rows, lowest id first. Every transfer takes its locks in the same order, so A->B and B->A
    # queue behind each other instead of each holding one lock and waiting forever for the other (deadlock).
    locked = session.scalars(
        select(Account)
        .where(Account.id.in_([from_id, to_id]), Account.merchant_id == merchant_id)
        .order_by(Account.id)
        .with_for_update()
    ).all()
    if len(locked) != 2:  # missing, or another merchant's: same answer, so ids don't leak
        raise LedgerError(404, "account_not_found", "Account not found")
    accounts = {account.id: account for account in locked}
    source, target = accounts[from_id], accounts[to_id]

    if source.currency != currency or target.currency != currency:
        raise LedgerError(422, "currency_mismatch", "Both accounts must be in the transfer currency", "currency")
    # Checked only now, while holding the lock: a value read before locking may already be stale.
    if not source.allow_negative and source.available < amount:
        raise LedgerError(422, "insufficient_funds", "Not enough available balance", "amount")

    entry = JournalEntry(merchant_id=merchant_id, kind="transfer", description=description)
    session.add(entry)
    session.flush()  # assigns entry.id
    session.add_all([
        Posting(entry_id=entry.id, account_id=source.id, currency=currency, amount=-amount),
        Posting(entry_id=entry.id, account_id=target.id, currency=currency, amount=amount),
    ])
    source.balance -= amount
    source.available -= amount
    target.balance += amount
    target.available += amount
    session.flush()
    return entry.id

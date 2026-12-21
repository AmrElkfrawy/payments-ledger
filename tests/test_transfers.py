import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import engine
from app.errors import ApiError
from app.ledger import transfer
from app.models import Account
from tests.helpers import create_account, create_merchant

MERCHANT = 1  # the `accounts` fixture's merchant (ids restart at 1 for every test)


def move(from_id, to_id, amount, currency="EGP", merchant_id=MERCHANT):
    """One transfer in its own session and transaction, like one API request."""
    with Session(engine) as session:
        entry_id = transfer(session, merchant_id, from_id, to_id, amount, currency)
        session.commit()
        return entry_id


def balances(db, *account_ids):
    rows = db.execute(text("SELECT id, balance, available FROM accounts WHERE id = ANY(:ids)"),
                      {"ids": list(account_ids)}).all()
    db.commit()  # end the read transaction so the next read sees fresh data
    by_id = {row.id: (row.balance, row.available) for row in rows}
    return [by_id[i] for i in account_ids]


def test_transfer_moves_money_and_writes_a_balanced_entry(db, accounts):
    (merchant, _), (fees, _), (external, _) = accounts[:3]
    move(external, merchant, 1000)
    entry_id = move(merchant, fees, 300)

    assert balances(db, merchant, fees, external) == [(700, 700), (300, 300), (-1000, -1000)]
    postings = db.execute(text("SELECT account_id, amount FROM postings WHERE entry_id = :e ORDER BY amount"),
                          {"e": entry_id}).all()
    assert [tuple(p) for p in postings] == [(merchant, -300), (fees, 300)]  # positive = money in (decision 0001)


def test_the_whole_balance_can_be_spent(db, accounts):
    (merchant, _), (fees, _), (external, _) = accounts[:3]
    move(external, merchant, 100)
    move(merchant, fees, 100)
    assert balances(db, merchant) == [(0, 0)]


def test_insufficient_funds_writes_nothing(db, accounts):
    (merchant, _), (fees, _), (external, _) = accounts[:3]
    move(external, merchant, 100)

    with pytest.raises(ApiError) as error:
        move(merchant, fees, 101)
    assert (error.value.status, error.value.code) == (422, "insufficient_funds")
    assert balances(db, merchant, fees) == [(100, 100), (0, 0)]
    assert db.execute(text("SELECT count(*) FROM journal_entries")).scalar_one() == 1  # only the funding


def test_an_account_that_allows_negative_can_be_overdrawn(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    move(external, merchant, 5000)
    assert balances(db, external) == [(-5000, -5000)]


def test_another_merchants_account_is_not_found(db, accounts):
    merchant, _ = accounts[0]
    other_merchant = create_merchant(db, "Other shop")
    theirs = create_account(db, other_merchant)
    db.commit()

    for from_id, to_id, as_merchant in [(merchant, theirs, MERCHANT), (theirs, merchant, MERCHANT),
                                        (merchant, theirs, other_merchant)]:
        with pytest.raises(ApiError) as error:
            move(from_id, to_id, 1, merchant_id=as_merchant)
        assert (error.value.status, error.value.code) == (404, "account_not_found")


def test_unknown_account_is_not_found(db, accounts):
    merchant, _ = accounts[0]
    with pytest.raises(ApiError) as error:
        move(merchant, 999_999, 1)
    assert error.value.code == "account_not_found"


def test_same_account_is_rejected(db, accounts):
    merchant, _ = accounts[0]
    with pytest.raises(ApiError) as error:
        move(merchant, merchant, 1)
    assert error.value.code == "same_account"


@pytest.mark.parametrize("currency, to_index", [("EGP", 3), ("USD", 1)])
def test_currency_must_match_both_accounts(db, accounts, currency, to_index):
    (external, _), (target, _) = accounts[2], accounts[to_index]
    with pytest.raises(ApiError) as error:
        move(external, target, 1, currency=currency)
    assert error.value.code == "currency_mismatch"


@pytest.mark.parametrize("amount", [0, -5, 10.5, True, "10"])
def test_amount_must_be_a_positive_integer(db, accounts, amount):
    (merchant, _), _, (external, _) = accounts[:3]
    with pytest.raises(ApiError) as error:
        move(external, merchant, amount)
    assert error.value.code == "invalid_amount"


def test_the_lock_rereads_an_account_the_session_already_loaded(db, accounts):
    # SQLAlchemy keeps one object per row per session. Without populate_existing, SELECT ... FOR UPDATE takes
    # the lock but hands back the object loaded earlier, with its old balance: the check passes on stale data.
    (merchant, _), (fees, _), (external, _) = accounts[:3]
    move(external, merchant, 100)
    with Session(engine) as session:
        loaded = session.get(Account, merchant)  # kept in a variable: the session only holds weak references
        assert loaded.available == 100
        move(merchant, fees, 100)  # another request spends it all
        with pytest.raises(ApiError, match="Not enough available balance"):
            transfer(session, MERCHANT, merchant, fees, 100, "EGP")
    assert balances(db, merchant, fees) == [(0, 0), (100, 100)]

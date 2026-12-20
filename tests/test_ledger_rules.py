"""Each test tries to break a ledger rule with raw SQL, and expects PostgreSQL to refuse."""

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.helpers import insert_entry


def count(db, table):
    return db.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_balanced_entry_commits(db, accounts):
    (merchant, _), (fees, _), (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -500), (merchant, "EGP", 490), (fees, "EGP", 10)])
    db.commit()
    assert count(db, "postings") == 3


def test_unbalanced_entry_is_rejected_at_commit_not_at_insert(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -500), (merchant, "EGP", 400)])  # no error yet: the check is deferred

    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()
    db.rollback()
    assert count(db, "journal_entries") == 0  # the whole transaction is gone, not just the postings


def test_entry_must_balance_per_currency_not_in_total(db, accounts):
    (merchant, _), _, _, (customer, _), _ = accounts
    insert_entry(db, [(merchant, "EGP", 100), (customer, "USD", -100)])  # sums to 0, but EGP != USD

    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_adding_a_posting_to_a_committed_entry_is_rejected(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    entry_id = insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    db.execute(text("INSERT INTO postings (entry_id, account_id, currency, amount) VALUES (:e, :a, 'EGP', 50)"),
               {"e": entry_id, "a": merchant})
    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_updating_a_posting_is_rejected_immediately(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    # Even an edit that keeps the entry balanced (swapping the two amounts) is refused.
    with pytest.raises(IntegrityError, match="postings are append-only: UPDATE"):
        db.execute(text("UPDATE postings SET amount = -amount"))


def test_deleting_a_posting_is_rejected_immediately(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    with pytest.raises(IntegrityError, match="postings are append-only: DELETE"):
        db.execute(text("DELETE FROM postings"))


# Defense in depth: if the append-only trigger were ever dropped, the zero-sum check must still catch
# edits that unbalance an entry. ALTER TABLE is transactional, so the failed commit re-enables the trigger.
def disable_append_only(db):
    db.execute(text("ALTER TABLE postings DISABLE TRIGGER postings_append_only"))


def test_without_append_only_an_unbalancing_update_still_fails_at_commit(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    disable_append_only(db)
    db.execute(text("UPDATE postings SET amount = 999 WHERE amount = 100"))
    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_without_append_only_moving_a_posting_still_fails_at_commit(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    first = insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    second = insert_entry(db, [(external, "EGP", -7), (merchant, "EGP", 7)])
    db.commit()

    disable_append_only(db)
    db.execute(text("UPDATE postings SET entry_id = :second WHERE entry_id = :first AND amount = 100"),
               {"first": first, "second": second})
    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_without_append_only_deleting_one_posting_still_fails_at_commit(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    disable_append_only(db)
    db.execute(text("DELETE FROM postings WHERE amount = 100"))
    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_overdrawing_an_account_directly_in_sql_is_rejected(db, accounts):
    merchant, _ = accounts[0]
    with pytest.raises(IntegrityError, match="ck_accounts_no_overdraft"):
        db.execute(text("UPDATE accounts SET balance = -1, available = -1 WHERE id = :id"), {"id": merchant})


def test_an_account_that_allows_negative_can_go_negative(db, accounts):
    external, _ = accounts[2]
    db.execute(text("UPDATE accounts SET balance = -1, available = -1 WHERE id = :id"), {"id": external})
    db.commit()


def test_posting_currency_must_match_the_account(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    # Rejected at INSERT, not COMMIT: foreign keys are checked immediately; only the zero-sum trigger is deferred.
    with pytest.raises(IntegrityError, match="fk_postings_account_id_accounts"):
        insert_entry(db, [(external, "USD", -100), (merchant, "USD", 100)])  # both accounts are EGP


def test_zero_amount_posting_is_rejected(db, accounts):
    (merchant, _), _, _ = accounts[:3]
    with pytest.raises(IntegrityError, match="ck_postings_amount_not_zero"):
        insert_entry(db, [(merchant, "EGP", 0)])

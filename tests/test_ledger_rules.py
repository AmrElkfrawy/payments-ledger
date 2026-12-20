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


def test_changing_a_posting_amount_is_rejected(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    db.execute(text("UPDATE postings SET amount = 999 WHERE amount = 100"))
    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_moving_a_posting_to_another_entry_is_rejected(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    first = insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    second = insert_entry(db, [(external, "EGP", -7), (merchant, "EGP", 7)])
    db.commit()

    db.execute(text("UPDATE postings SET entry_id = :second WHERE entry_id = :first AND amount = 100"),
               {"first": first, "second": second})
    with pytest.raises(IntegrityError, match="does not sum to zero"):
        db.commit()


def test_deleting_one_posting_is_rejected(db, accounts):
    (merchant, _), _, (external, _) = accounts[:3]
    insert_entry(db, [(external, "EGP", -100), (merchant, "EGP", 100)])
    db.commit()

    db.execute(text("DELETE FROM postings WHERE amount = 100"))
    with pytest.raises(IntegrityError, match="does not sum to zero"):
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

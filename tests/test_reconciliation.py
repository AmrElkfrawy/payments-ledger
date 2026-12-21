"""Reconciliation finds what the database rules should have made impossible, and nothing else."""

import os
import random
import subprocess
import sys
import threading

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.db import engine
from app.errors import ApiError
from app.ledger import capture_hold, create_hold, lock_accounts, transfer
from app.reconcile import reconcile
from tests.helpers import create_account, create_merchant, post


def run_reconcile():
    with Session(engine) as session:
        report = reconcile(session)
        return report.accounts_checked, report.mismatches


@pytest.fixture
def busy_ledger(client, shop):
    """Some of everything, through the API: transfers, a partial capture and refund, a void, a reversal."""
    headers = shop["headers"]
    entry = post(client, "/transfers", headers, {"from_account_id": shop["customer"], "to_account_id": shop["shop"],
                 "amount": 100, "currency": "EGP"}).json()["id"]
    hold = post(client, "/holds", headers, {"account_id": shop["customer"], "amount": 300, "currency": "EGP"}).json()
    post(client, f"/holds/{hold['id']}/capture", headers, {"to_account_id": shop["shop"], "amount": 200})
    post(client, "/refunds", headers, {"hold_id": hold["id"], "amount": 50})
    post(client, "/holds", headers, {"account_id": shop["customer"], "amount": 40, "currency": "EGP"})  # stays active
    post(client, f"/entries/{entry}/reverse", headers)
    return shop, hold["id"]


def test_a_healthy_ledger_has_no_mismatches(busy_ledger):
    assert run_reconcile() == (3, [])  # bank, customer, shop


def test_a_cached_balance_that_drifted_is_reported(db, busy_ledger):
    shop, _ = busy_ledger
    db.execute(text("UPDATE accounts SET balance = balance + 7 WHERE id = :a"), {"a": shop["shop"]})
    db.commit()

    _, mismatches = run_reconcile()

    balance = db.execute(text("SELECT balance FROM accounts WHERE id = :a"), {"a": shop["shop"]}).scalar_one()
    db.commit()
    assert mismatches == [
        {"check": "balance", "account_id": shop["shop"], "cached": balance, "expected": balance - 7},
        {"check": "available", "account_id": shop["shop"], "cached": balance - 7, "expected": balance},
    ]


def test_a_hold_released_twice_is_reported(db, busy_ledger):
    shop, _ = busy_ledger
    db.execute(text("UPDATE accounts SET available = available + 40 WHERE id = :a"), {"a": shop["customer"]})
    db.commit()  # the 40 is still held, but no longer counted as held

    _, mismatches = run_reconcile()

    assert [(m["check"], m["account_id"]) for m in mismatches] == [("available", shop["customer"])]


def test_money_created_from_nothing_is_reported(db, busy_ledger):
    shop, _ = busy_ledger
    db.execute(text("ALTER TABLE postings DISABLE TRIGGER postings_entry_balanced"))  # the zero-sum rule, gone
    db.commit()
    try:
        entry = db.execute(text("INSERT INTO journal_entries (merchant_id, kind) "
                                "VALUES ((SELECT min(id) FROM merchants), 'transfer') RETURNING id")).scalar_one()
        db.execute(text("INSERT INTO postings (entry_id, account_id, currency, amount) VALUES (:e, :a, 'EGP', 5)"),
                   {"e": entry, "a": shop["shop"]})
        db.commit()
    finally:
        db.execute(text("ALTER TABLE postings ENABLE TRIGGER postings_entry_balanced"))
        db.commit()

    _, mismatches = run_reconcile()

    assert {"check": "currency_total", "currency": "EGP", "cached": 5, "expected": 0} in mismatches
    assert ("balance", shop["shop"]) in [(m["check"], m.get("account_id")) for m in mismatches]


def test_a_hold_refunded_beyond_its_capture_is_reported(db, busy_ledger):
    _, hold_id = busy_ledger  # 200 captured, 50 refunded
    db.execute(text("ALTER TABLE refunds DISABLE TRIGGER refunds_within_capture"))
    db.commit()
    try:
        entry = db.execute(text("INSERT INTO journal_entries (merchant_id, kind) "
                                "VALUES ((SELECT min(id) FROM merchants), 'refund') RETURNING id")).scalar_one()
        db.execute(text("INSERT INTO refunds (hold_id, amount, entry_id) VALUES (:h, 151, :e)"),
                   {"h": hold_id, "e": entry})
        db.commit()
    finally:
        db.execute(text("ALTER TABLE refunds ENABLE TRIGGER refunds_within_capture"))
        db.commit()

    _, mismatches = run_reconcile()

    assert mismatches == [{"check": "refund_total", "hold_id": hold_id, "cached": 201, "expected": 200}]


def test_every_run_is_stored(db, busy_ledger):
    run_reconcile()
    db.execute(text("UPDATE accounts SET balance = balance + 1 WHERE id = (SELECT min(id) FROM accounts)"))
    db.commit()
    run_reconcile()

    rows = db.execute(text("SELECT accounts_checked, mismatch_count FROM reconciliation_reports ORDER BY id")).all()
    assert [tuple(row) for row in rows] == [(3, 0), (3, 2)]


def test_sql_a_reports_count_must_match_its_list(db):
    with pytest.raises(IntegrityError, match="ck_reconciliation_reports_count_matches_list"):
        db.execute(text("INSERT INTO reconciliation_reports (accounts_checked, mismatch_count, mismatches) "
                        "VALUES (0, 1, '[]')"))


def test_the_command_exits_1_when_anything_is_off(db, busy_ledger):
    def command():
        return subprocess.run([sys.executable, "-m", "app.reconcile"], capture_output=True, text=True,
                              env={**os.environ}).returncode  # conftest pointed DATABASE_URL at the test database

    assert command() == 0
    db.execute(text("UPDATE accounts SET balance = balance + 1 WHERE id = (SELECT min(id) FROM accounts)"))
    db.commit()
    assert command() == 1  # what a cron job or CI step can alert on


# The crash test

THREADS = 20
OPERATIONS_PER_THREAD = 30


def test_connections_killed_mid_transaction_leave_nothing_to_reconcile(db):
    """Money moves on 20 connections while another thread kills them at random, between statements and during
    commits. Whatever was cut off must vanish completely: no half transfer, no hold without its capture, no money
    without its outbox event. Reconciliation finds nothing."""
    merchant_id = create_merchant(db)
    external = create_account(db, merchant_id, kind="external", allow_negative=True)
    accounts = [create_account(db, merchant_id) for _ in range(4)]
    db.commit()
    with Session(engine) as session:
        for account in accounts:
            transfer(session, merchant_id, external, account, 5_000, "EGP")
        session.commit()

    pool = create_engine(engine.url, pool_size=THREADS, max_overflow=0,
                         connect_args={"application_name": "crash-test"})  # the killer only targets these
    done, lock = threading.Event(), threading.Lock()
    counts, errors = {"committed": 0, "killed": 0, "refused": 0}, []

    def operation(session, rng):
        from_id, to_id = rng.sample(accounts, 2)
        if rng.random() < 0.5:
            transfer(session, merchant_id, from_id, to_id, rng.randint(1, 300), "EGP")
        else:  # two steps in one transaction: a kill between them must undo the first too
            # Both accounts first, lowest id first: otherwise the hold locks from_id, the capture then wants
            # to_id, and when to_id is the lower id that is the deadlock ordered locks exist to prevent.
            lock_accounts(session, merchant_id, from_id, to_id)
            hold = create_hold(session, merchant_id, from_id, rng.randint(2, 300), "EGP")
            capture_hold(session, merchant_id, hold.id, to_id, hold.amount // 2)
        session.commit()

    def worker(seed):
        rng = random.Random(seed)
        for _ in range(OPERATIONS_PER_THREAD):
            try:
                with Session(pool) as session:
                    operation(session, rng)
                outcome = "committed"
            except ApiError as error:
                outcome = "refused" if error.code == "insufficient_funds" else repr(error)
            except DBAPIError as error:  # recorded, not asserted: an assert here would only end this thread
                outcome = "killed" if "terminat" in str(error) or error.connection_invalidated else repr(error)
            with lock:
                if outcome in counts:
                    counts[outcome] += 1
                else:
                    errors.append(outcome)

    def killer():
        rng = random.Random(0)
        with engine.connect() as conn:
            while not done.is_set():
                conn.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                  "WHERE application_name = 'crash-test' AND state <> 'idle' "
                                  "ORDER BY random() LIMIT 1"))
                conn.commit()
                done.wait(rng.uniform(0.01, 0.05))

    threads = [threading.Thread(target=worker, args=(seed,)) for seed in range(THREADS)]
    kill_thread = threading.Thread(target=killer)
    kill_thread.start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    done.set()
    kill_thread.join()
    pool.dispose()

    assert errors == []
    assert counts["killed"] > 0 and counts["committed"] > 0  # both really happened
    assert run_reconcile() == (5, [])
    # The outbox survived too: every committed money movement has exactly its event.
    entries = dict(db.execute(text("SELECT kind, count(*) FROM journal_entries GROUP BY kind")).all())
    events = dict(db.execute(text("SELECT type, count(*) FROM outbox_events GROUP BY type")).all())
    holds = db.execute(text("SELECT count(*) FROM holds")).scalar_one()
    db.commit()
    assert events.get("transfer.created", 0) == entries.get("transfer", 0)
    assert events.get("hold.captured", 0) == entries.get("capture", 0) == holds  # no hold left without its capture

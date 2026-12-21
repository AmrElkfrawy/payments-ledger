"""Holds, captures, voids, refunds, transfers and reversals on the same accounts at once: nothing lost,
no deadlocks, no rule broken."""

import random
import threading

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db import engine
from app.errors import ApiError
from app.ledger import capture_hold, create_hold, refund_hold, reverse_entry, transfer, void_hold
from tests.helpers import create_account, create_merchant

THREADS = 40
OPERATIONS_PER_THREAD = 25
ACCOUNT_COUNT = 4
START_BALANCE = 3_000
# Normal answers when other threads got there first.
EXPECTED_REFUSALS = {"insufficient_funds", "hold_not_active", "hold_not_captured", "fully_refunded",
                     "refund_exceeds_capture", "already_reversed"}


def test_every_kind_of_money_movement_at_once_keeps_every_account_consistent(db):
    merchant_id = create_merchant(db)
    external = create_account(db, merchant_id, kind="external", allow_negative=True)
    accounts = [create_account(db, merchant_id) for _ in range(ACCOUNT_COUNT)]
    db.commit()
    with Session(engine) as session:
        for account in accounts:
            transfer(session, merchant_id, external, account, START_BALANCE, "EGP")
        session.commit()

    pool = create_engine(engine.url, pool_size=THREADS, max_overflow=0)
    start, lock = threading.Barrier(THREADS), threading.Lock()
    hold_ids, entry_ids, refused, errors = [], [], [0], []

    def operation(session, rng):
        action = rng.choice(["hold", "hold", "capture", "void", "refund", "transfer", "transfer", "reverse"])
        with lock:
            some_hold = rng.choice(hold_ids) if hold_ids else None
            some_entry = rng.choice(entry_ids) if entry_ids else None
        if action == "hold" or some_hold is None:
            created = create_hold(session, merchant_id, rng.choice(accounts), rng.randint(1, 800), "EGP")
            session.commit()
            with lock:
                hold_ids.append(created.id)
        elif action == "capture":
            target = rng.choice(accounts + [external])
            amount = rng.choice([None, 1])  # all of it, or the smallest partial capture
            try:
                capture_hold(session, merchant_id, some_hold, target, amount)
            except ApiError as error:
                if error.code != "same_account":  # a random target can be the held account itself
                    raise
        elif action == "void":
            void_hold(session, merchant_id, some_hold)
        elif action == "refund":
            refund_hold(session, merchant_id, some_hold, rng.choice([None, 1, 100]))
        elif action == "reverse" and some_entry is not None:
            reverse_entry(session, merchant_id, some_entry)
        else:
            from_id, to_id = rng.sample(accounts, 2)
            entry_id = transfer(session, merchant_id, from_id, to_id, rng.randint(1, 800), "EGP")
            session.commit()
            with lock:
                entry_ids.append(entry_id)
        session.commit()

    def worker(seed):
        rng = random.Random(seed)
        start.wait()
        for _ in range(OPERATIONS_PER_THREAD):
            try:
                with Session(pool) as session:
                    operation(session, rng)
            except ApiError as error:  # recorded, not asserted: an assert here only kills this thread
                with lock:
                    if error.code in EXPECTED_REFUSALS:
                        refused[0] += 1
                    else:
                        errors.append(repr(error))
            except Exception as error:  # a deadlock or a broken database rule would surface here
                with lock:
                    errors.append(repr(error))

    threads = [threading.Thread(target=worker, args=(seed,)) for seed in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    pool.dispose()

    assert errors == []
    assert refused[0] > 0  # contention really happened: some operations had to be refused
    statuses = dict(db.execute(text("SELECT status, count(*) FROM holds GROUP BY status")).all())
    assert statuses.get("captured", 0) > 0 and statuses.get("voided", 0) > 0
    kinds = dict(db.execute(text("SELECT kind, count(*) FROM journal_entries GROUP BY kind")).all())
    assert kinds.get("refund", 0) > 0 and kinds.get("reversal", 0) > 0  # every path really ran

    # Every account: balance is the sum of its postings, and available is balance minus its active holds.
    rows = db.execute(text("""
        SELECT a.id, a.balance, a.available,
               (SELECT coalesce(sum(p.amount), 0) FROM postings p WHERE p.account_id = a.id),
               (SELECT coalesce(sum(h.amount), 0) FROM holds h WHERE h.account_id = a.id AND h.status = 'active')
        FROM accounts a
    """)).all()
    for account_id, balance, available, posted, held in rows:
        assert balance == posted, f"account {account_id}"
        assert available == balance - held, f"account {account_id}"
    # Every capture moved exactly its captured amount out of the held account.
    mismatched = db.execute(text("""
        SELECT h.id FROM holds h JOIN postings p ON p.entry_id = h.capture_entry_id AND p.account_id = h.account_id
        WHERE h.status = 'captured' AND p.amount <> -h.captured_amount
    """)).all()
    assert mismatched == []
    over_refunded = db.execute(text("""
        SELECT h.id FROM holds h JOIN refunds r ON r.hold_id = h.id
        GROUP BY h.id HAVING sum(r.amount) > max(h.captured_amount)
    """)).all()
    assert over_refunded == []

"""Many threads, each with its own database connection, move money between the same few accounts at once."""

import random
import threading

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db import engine
from app.errors import ApiError
from app.ledger import transfer
from tests.helpers import create_account, create_merchant

THREADS = 50
TRANSFERS_PER_THREAD = 20
ACCOUNT_COUNT = 5
START_BALANCE = 2_000  # low enough that some transfers are refused, so both paths run


def test_concurrent_transfers_lose_nothing_and_never_deadlock(db):
    merchant_id = create_merchant(db)
    external = create_account(db, merchant_id, kind="external", allow_negative=True)
    accounts = [create_account(db, merchant_id) for _ in range(ACCOUNT_COUNT)]
    db.commit()
    with Session(engine) as session:
        for account in accounts:
            transfer(session, merchant_id, external, account, START_BALANCE, "EGP")
        session.commit()

    # One connection per thread, so all 50 really run at the same time.
    pool = create_engine(engine.url, pool_size=THREADS, max_overflow=0)
    start = threading.Barrier(THREADS)
    lock = threading.Lock()
    done, refused, errors = [0], [0], []

    def worker(seed):
        rng = random.Random(seed)
        start.wait()
        for _ in range(TRANSFERS_PER_THREAD):
            from_id, to_id = rng.sample(accounts, 2)  # random direction: A->B and B->A both happen
            try:
                with Session(pool) as session:
                    transfer(session, merchant_id, from_id, to_id, rng.randint(1, 1_000), "EGP")
                    session.commit()
                with lock:
                    done[0] += 1
            except ApiError as error:  # an assert here would only kill this thread, not fail the test
                with lock:
                    if error.code == "insufficient_funds":
                        refused[0] += 1
                    else:
                        errors.append(repr(error))
            except Exception as error:  # a deadlock would surface here
                with lock:
                    errors.append(repr(error))

    threads = [threading.Thread(target=worker, args=(seed,)) for seed in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    pool.dispose()

    assert errors == []
    assert done[0] + refused[0] == THREADS * TRANSFERS_PER_THREAD
    assert done[0] > 0 and refused[0] > 0  # both paths were exercised

    rows = db.execute(text("""
        SELECT a.id, a.balance, a.available, COALESCE(SUM(p.amount), 0) AS posted
        FROM accounts a LEFT JOIN postings p ON p.account_id = a.id
        WHERE a.id = ANY(:ids) GROUP BY a.id
    """), {"ids": accounts}).all()
    for row in rows:
        assert row.balance == row.posted, f"account {row.id}: cached balance drifted from its postings"
        assert row.available == row.balance  # no holds yet
        assert row.balance >= 0
    assert sum(row.balance for row in rows) == ACCOUNT_COUNT * START_BALANCE  # money was moved, never made

    transfers = db.execute(text("SELECT count(*) FROM journal_entries")).scalar_one()
    assert transfers == ACCOUNT_COUNT + done[0]  # funding entries + every successful transfer, nothing else

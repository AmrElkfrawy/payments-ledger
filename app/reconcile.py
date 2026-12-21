"""Reconciliation: python -m app.reconcile   (run it nightly, e.g. from cron; exits 1 when anything is off)

The postings are the source of truth. This job recomputes from them and compares with what is cached:

- every account: balance = sum of its postings, and available = balance - its active holds
- every currency: all postings together sum to zero
- every captured hold: its refunds add up to no more than was captured

The database rules should make every check pass, always. That is the point: this is the independent audit that
would notice if a bug, a manual fix in SQL or a disabled trigger ever broke them. Each run is stored in
reconciliation_reports, and mismatches are logged one by one.
"""

import json
import logging
import sys

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.logs import configure_logging
from app.models import Account, ReconciliationReport

log = logging.getLogger("ledger.reconcile")

ACCOUNT_MISMATCHES = text("""
    SELECT a.id AS account_id, a.balance, a.available, coalesce(p.posted, 0) AS posted, coalesce(h.held, 0) AS held
    FROM accounts a
    LEFT JOIN (SELECT account_id, sum(amount)::bigint AS posted FROM postings GROUP BY account_id) p
           ON p.account_id = a.id
    LEFT JOIN (SELECT account_id, sum(amount)::bigint AS held FROM holds WHERE status = 'active' GROUP BY account_id) h
           ON h.account_id = a.id
    WHERE a.balance <> coalesce(p.posted, 0) OR a.available <> a.balance - coalesce(h.held, 0)
    ORDER BY a.id
""")
CURRENCY_TOTALS = text("""
    SELECT currency, sum(amount)::bigint AS total FROM postings GROUP BY currency HAVING sum(amount) <> 0
    ORDER BY currency
""")
OVER_REFUNDED = text("""
    SELECT h.id AS hold_id, h.captured_amount, sum(r.amount)::bigint AS refunded
    FROM holds h JOIN refunds r ON r.hold_id = h.id
    GROUP BY h.id HAVING sum(r.amount) > coalesce(h.captured_amount, 0)
    ORDER BY h.id
""")


def reconcile(session: Session) -> ReconciliationReport:
    # One snapshot for every query below: transfers committing while the job runs can't make the report mix
    # numbers from two different moments. Must be set before the session's transaction starts.
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    mismatches = []
    for row in session.execute(ACCOUNT_MISMATCHES):
        if row.balance != row.posted:
            mismatches.append({"check": "balance", "account_id": row.account_id, "cached": row.balance,
                               "expected": row.posted})
        if row.available != row.balance - row.held:
            mismatches.append({"check": "available", "account_id": row.account_id, "cached": row.available,
                               "expected": row.balance - row.held})
    for row in session.execute(CURRENCY_TOTALS):
        mismatches.append({"check": "currency_total", "currency": row.currency, "cached": row.total, "expected": 0})
    for row in session.execute(OVER_REFUNDED):
        mismatches.append({"check": "refund_total", "hold_id": row.hold_id, "cached": row.refunded,
                           "expected": row.captured_amount})

    report = ReconciliationReport(accounts_checked=session.scalar(select(func.count()).select_from(Account)),
                                  mismatch_count=len(mismatches), mismatches=mismatches)
    session.add(report)
    session.commit()
    for mismatch in mismatches:
        log.warning("reconciliation mismatch", extra={"report_id": report.id, **mismatch})
    log.info("reconciliation finished", extra={"report_id": report.id, "accounts_checked": report.accounts_checked,
                                               "mismatch_count": report.mismatch_count})
    return report


def main() -> int:
    configure_logging()
    with SessionLocal() as session:
        report = reconcile(session)
        print(json.dumps({"report_id": report.id, "accounts_checked": report.accounts_checked,
                          "mismatch_count": report.mismatch_count, "mismatches": report.mismatches}))
    return 1 if report.mismatch_count else 0


if __name__ == "__main__":
    sys.exit(main())

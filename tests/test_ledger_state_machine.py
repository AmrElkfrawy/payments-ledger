"""Model-based property test: random sequences of every money operation, checked against a simple model.

Hypothesis picks the operations and their arguments. A plain-Python model, written separately from the ledger
code, predicts each outcome (which refusal, or what moves). After every step the database must agree with the
model exactly, and pass the reconciliation checks. When something disagrees, Hypothesis shrinks the sequence
to the shortest one that still fails.
"""

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
from sqlalchemy import text

from app.db import SessionLocal, engine
from app.errors import ApiError
from app.ledger import capture_hold, create_hold, refund_hold, reverse_entry, transfer, void_hold
from app.reconcile import ACCOUNT_MISMATCHES, CURRENCY_TOTALS, OVER_REFUNDED
from tests.helpers import create_account, create_merchant

ACCOUNTS = 4  # index 0 is the outside world (may go negative), 1-3 are normal accounts
TRUNCATE = text("TRUNCATE merchants, accounts, journal_entries, postings, reconciliation_reports "
                "RESTART IDENTITY CASCADE")


class LedgerMachine(RuleBasedStateMachine):
    @initialize()
    def open_accounts(self):
        with engine.begin() as conn:
            conn.execute(TRUNCATE)
            self.merchant = create_merchant(conn)
            self.ids = [create_account(conn, self.merchant, allow_negative=(i == 0)) for i in range(ACCOUNTS)]
        self.balance = dict.fromkeys(range(ACCOUNTS), 0)
        self.available = dict.fromkeys(range(ACCOUNTS), 0)
        self.holds, self.transfers = {}, {}
        for i in range(1, ACCOUNTS):
            self.transfer(0, i, 1000)

    def teardown(self):
        with engine.begin() as conn:
            conn.execute(TRUNCATE)

    # Helpers

    def run(self, operation, expected_error):
        """Run one ledger call in its own transaction; it must fail with expected_error, or succeed if None."""
        with SessionLocal() as session:  # like a request: objects stay readable after commit
            try:
                result = operation(session)
                session.commit()
            except ApiError as error:
                assert error.code == expected_error, f"got {error.code}, model expected {expected_error}"
                return None
        assert expected_error is None, f"succeeded, model expected {expected_error}"
        return result

    def move(self, source, target, amount):
        self.balance[source] -= amount
        self.available[source] -= amount
        self.balance[target] += amount
        self.available[target] += amount

    def can_spend(self, account, amount):
        return account == 0 or self.available[account] >= amount

    # Operations

    # ("target" is reserved by Hypothesis for rule arguments, so the receiving account is "to".)
    @rule(source=st.integers(0, ACCOUNTS - 1), to=st.integers(0, ACCOUNTS - 1), amount=st.integers(1, 1500))
    def transfer(self, source, to, amount):
        expected = ("same_account" if source == to else
                    None if self.can_spend(source, amount) else "insufficient_funds")
        entry = self.run(lambda s: transfer(s, self.merchant, self.ids[source], self.ids[to], amount, "EGP"),
                         expected)
        if entry is not None:
            self.move(source, to, amount)
            self.transfers[entry] = {"source": source, "target": to, "amount": amount, "reversed": False}

    @rule(account=st.integers(0, ACCOUNTS - 1), amount=st.integers(1, 1500))
    def hold(self, account, amount):
        expected = None if self.can_spend(account, amount) else "insufficient_funds"
        hold = self.run(lambda s: create_hold(s, self.merchant, self.ids[account], amount, "EGP"), expected)
        if hold is not None:
            self.available[account] -= amount
            self.holds[hold.id] = {"account": account, "amount": amount, "status": "active", "captured": 0,
                                   "refunded": 0, "target": None}

    @precondition(lambda self: self.holds)
    @rule(data=st.data(), to=st.integers(0, ACCOUNTS - 1))
    def capture(self, data, to):
        hold_id = data.draw(st.sampled_from(sorted(self.holds)))
        h = self.holds[hold_id]
        amount = data.draw(st.none() | st.integers(1, h["amount"] + 50))
        captured = h["amount"] if amount is None else amount
        expected = ("hold_not_active" if h["status"] != "active" else
                    "invalid_amount" if captured > h["amount"] else
                    "same_account" if to == h["account"] else None)
        if self.run(lambda s: capture_hold(s, self.merchant, hold_id, self.ids[to], amount), expected):
            self.available[h["account"]] += h["amount"]  # the whole reservation is released...
            self.move(h["account"], to, captured)  # ...and only the captured part moves
            h.update(status="captured", captured=captured, target=to)

    @precondition(lambda self: self.holds)
    @rule(data=st.data())
    def void(self, data):
        hold_id = data.draw(st.sampled_from(sorted(self.holds)))
        h = self.holds[hold_id]
        expected = None if h["status"] == "active" else "hold_not_active"
        if self.run(lambda s: void_hold(s, self.merchant, hold_id), expected):
            self.available[h["account"]] += h["amount"]
            h["status"] = "voided"

    @precondition(lambda self: self.holds)
    @rule(data=st.data())
    def refund(self, data):
        hold_id = data.draw(st.sampled_from(sorted(self.holds)))
        h = self.holds[hold_id]
        remaining = h["captured"] - h["refunded"]
        amount = data.draw(st.none() | st.integers(1, max(remaining, 1) + 50))
        refunded = remaining if amount is None else amount
        expected = ("hold_not_captured" if h["status"] != "captured" else
                    "fully_refunded" if remaining == 0 else
                    "refund_exceeds_capture" if refunded > remaining else
                    None if self.can_spend(h["target"], refunded) else "insufficient_funds")
        if self.run(lambda s: refund_hold(s, self.merchant, hold_id, amount), expected):
            self.move(h["target"], h["account"], refunded)
            h["refunded"] += refunded

    @precondition(lambda self: self.transfers)
    @rule(data=st.data())
    def reverse(self, data):
        entry_id = data.draw(st.sampled_from(sorted(self.transfers)))
        t = self.transfers[entry_id]
        expected = ("already_reversed" if t["reversed"] else
                    None if self.can_spend(t["target"], t["amount"]) else "insufficient_funds")
        if self.run(lambda s: reverse_entry(s, self.merchant, entry_id), expected):
            self.move(t["target"], t["source"], t["amount"])
            t["reversed"] = True

    # Checked after every step

    @invariant()
    def database_matches_the_model_and_reconciles(self):
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, balance, available FROM accounts ORDER BY id")).all()
            assert [(row.balance, row.available) for row in rows] == [
                (self.balance[i], self.available[i]) for i in range(ACCOUNTS)]
            assert conn.execute(ACCOUNT_MISMATCHES).all() == []
            assert conn.execute(CURRENCY_TOTALS).all() == []
            assert conn.execute(OVER_REFUNDED).all() == []
        assert sum(self.balance.values()) == 0  # money only moves, so the whole ledger always sums to zero
        assert all(self.available[i] >= 0 for i in range(1, ACCOUNTS))


# Each example is a sequence of up to 30 steps, each a real transaction: 25 sequences by default, 100 in the
# thorough profile CI runs (capped: 200 took 2 min 20 s on its own here).
LedgerMachine.TestCase.settings = settings(max_examples=min(settings().max_examples // 2, 100),
                                           stateful_step_count=30, deadline=None)
TestLedgerStateMachine = LedgerMachine.TestCase

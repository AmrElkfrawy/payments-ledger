"""Property test: Hypothesis invents random entries, balanced and unbalanced, and the books must hold."""

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.helpers import ACCOUNTS, insert_entry

INDEXES_BY_CURRENCY = {}
for index, (currency, _, _) in enumerate(ACCOUNTS):
    INDEXES_BY_CURRENCY.setdefault(currency, []).append(index)

amounts = st.integers(min_value=-10**12, max_value=10**12).filter(lambda x: x != 0)


@st.composite
def entries(draw):
    """Returns ([(account_index, amount), ...], should_commit)."""
    postings = draw(st.lists(st.tuples(st.integers(0, len(ACCOUNTS) - 1), amounts), min_size=1, max_size=6))

    # Balance every currency with one extra posting on a random account of that currency.
    sums = {}
    for index, amount in postings:
        currency = ACCOUNTS[index][0]
        sums[currency] = sums.get(currency, 0) + amount
    for currency, total in sums.items():
        if total != 0:
            postings.append((draw(st.sampled_from(INDEXES_BY_CURRENCY[currency])), -total))

    # Half the time, break it: one extra non-zero posting makes its currency's sum non-zero.
    balanced = draw(st.booleans())
    if not balanced:
        postings.append((draw(st.integers(0, len(ACCOUNTS) - 1)), draw(amounts)))
    return postings, balanced


# Function-scoped fixtures are shared across examples; that's fine here, the assertions hold for any history.
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(entries(), min_size=5, max_size=50))
def test_only_balanced_entries_commit_and_the_books_always_balance(db, accounts, generated):
    for postings, balanced in generated:
        insert_entry(db, [(accounts[i][0], accounts[i][1], amount) for i, amount in postings])
        try:
            db.commit()
            committed = True
        except IntegrityError:
            db.rollback()
            committed = False
        assert committed == balanced

    unbalanced_entries = db.execute(text(
        "SELECT entry_id FROM postings GROUP BY entry_id, currency HAVING SUM(amount) <> 0"
    )).all()
    assert unbalanced_entries == []
    unbalanced_currencies = db.execute(text(
        "SELECT currency FROM postings GROUP BY currency HAVING SUM(amount) <> 0"
    )).all()
    assert unbalanced_currencies == []

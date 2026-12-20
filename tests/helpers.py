from sqlalchemy import text

# Fixed account layout used by the ledger tests: index -> (currency, kind, allow_negative).
ACCOUNTS = [
    ("EGP", "merchant", False),
    ("EGP", "fees", False),
    ("EGP", "external", True),
    ("USD", "customer", False),
    ("USD", "external", True),
]


def create_merchant(conn, name="Test shop"):
    return conn.execute(text("INSERT INTO merchants (name) VALUES (:n) RETURNING id"), {"n": name}).scalar_one()


def create_account(conn, merchant_id, currency="EGP", kind="merchant", allow_negative=False):
    return conn.execute(
        text("INSERT INTO accounts (merchant_id, currency, kind, allow_negative) VALUES (:m, :c, :k, :n) RETURNING id"),
        {"m": merchant_id, "c": currency, "k": kind, "n": allow_negative},
    ).scalar_one()


def insert_entry(conn, postings, kind="transfer"):
    """Insert a journal entry and its postings, WITHOUT committing. postings: [(account_id, currency, amount)]."""
    entry_id = conn.execute(
        text("INSERT INTO journal_entries (merchant_id, kind) VALUES ((SELECT min(id) FROM merchants), :k) "
             "RETURNING id"),
        {"k": kind},
    ).scalar_one()
    conn.execute(  # a list of parameters = executemany: one batch instead of one round trip per posting
        text("INSERT INTO postings (entry_id, account_id, currency, amount) VALUES (:e, :a, :c, :x)"),
        [{"e": entry_id, "a": account_id, "c": currency, "x": amount} for account_id, currency, amount in postings],
    )
    return entry_id

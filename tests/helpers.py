import uuid

from sqlalchemy import text

from app.merchants import new_api_key

# Fixed account layout used by the ledger tests: index -> (currency, kind, allow_negative).
ACCOUNTS = [
    ("EGP", "merchant", False),
    ("EGP", "fees", False),
    ("EGP", "external", True),
    ("USD", "customer", False),
    ("USD", "external", True),
]


def create_merchant(conn, name="Test shop"):
    _, prefix, key_hash = new_api_key()
    return conn.execute(
        text("INSERT INTO merchants (name, api_key_prefix, api_key_hash) VALUES (:n, :p, :h) RETURNING id"),
        {"n": name, "p": prefix, "h": key_hash},
    ).scalar_one()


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


def post(client, path, headers=None, json=None, key=None):
    """POST through the API with an Idempotency-Key: a fresh random one unless `key` is given."""
    return client.post(path, headers={**(headers or {}), "Idempotency-Key": key or str(uuid.uuid4())}, json=json)


def balances(client, headers, account_id):
    """(balance, available) of an account, read through the API."""
    account = client.get(f"/accounts/{account_id}", headers=headers).json()
    return account["balance"], account["available"]

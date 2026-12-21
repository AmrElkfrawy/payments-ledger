import os

# Point the app and Alembic at the test database before anything imports app.db.
os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402
from hypothesis import settings  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import merchants  # noqa: E402
from app.db import engine  # noqa: E402
from app.main import app  # noqa: E402
from tests.helpers import ACCOUNTS, create_account, create_merchant, post  # noqa: E402

# Quick by default; CI sets HYPOTHESIS_PROFILE=thorough for many more random cases.
settings.register_profile("default", max_examples=50)
settings.register_profile("thorough", max_examples=1200)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def db():
    """A real connection (no mocks, no wrapping transaction): tests COMMIT so deferred triggers run."""
    with engine.connect() as conn:
        yield conn
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE merchants, accounts, journal_entries, postings, reconciliation_reports RESTART IDENTITY CASCADE"))


def api_merchant(name):
    """A merchant created the real way. Returns (merchant_id, request headers carrying its API key)."""
    with Session(engine) as session:
        created, key = merchants.create_merchant(session, name)
        session.commit()
        return created.id, {"Authorization": f"Bearer {key}"}


@pytest.fixture
def merchant(db):
    return api_merchant("API shop")


@pytest.fixture
def other_merchant(db):
    return api_merchant("Other shop")


@pytest.fixture
def accounts(db):
    """One merchant with the ACCOUNTS layout. Returns [(account_id, currency), ...] in that order."""
    merchant_id = create_merchant(db)
    result = [(create_account(db, merchant_id, currency, kind, allow_negative), currency)
              for currency, kind, allow_negative in ACCOUNTS]
    db.commit()
    return result


@pytest.fixture
def shop(client, merchant):
    """A customer account holding 1000 EGP and a merchant account to capture into."""
    _, headers = merchant
    open_account = lambda **body: post(client, "/accounts", headers, {"currency": "EGP", "kind": "merchant", **body})
    bank = open_account(kind="external", allow_negative=True).json()["id"]
    customer = open_account(kind="customer").json()["id"]
    target = open_account().json()["id"]
    post(client, "/transfers", headers,
         {"from_account_id": bank, "to_account_id": customer, "amount": 1000, "currency": "EGP"})
    return {"headers": headers, "customer": customer, "shop": target}

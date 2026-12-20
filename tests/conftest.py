import os

# Point the app and Alembic at the test database before anything imports app.db.
os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402
from hypothesis import settings  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402
from app.main import app  # noqa: E402
from tests.helpers import ACCOUNTS  # noqa: E402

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
        conn.execute(text("TRUNCATE merchants, accounts, journal_entries, postings RESTART IDENTITY CASCADE"))


@pytest.fixture
def accounts(db):
    """One merchant with the ACCOUNTS layout. Returns [(account_id, currency), ...] in that order."""
    merchant_id = db.execute(text("INSERT INTO merchants (name) VALUES ('Test shop') RETURNING id")).scalar_one()
    result = []
    for currency, kind, allow_negative in ACCOUNTS:
        account_id = db.execute(
            text("INSERT INTO accounts (merchant_id, currency, kind, allow_negative) "
                 "VALUES (:m, :c, :k, :n) RETURNING id"),
            {"m": merchant_id, "c": currency, "k": kind, "n": allow_negative},
        ).scalar_one()
        result.append((account_id, currency))
    db.commit()
    return result

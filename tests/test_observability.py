"""JSON logs with request ids, and Prometheus metrics."""

import io
import json
import logging

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import app.main
from app.db import SessionLocal, engine
from app.logs import JsonFormatter
from app.main import app as api
from app.reconcile import reconcile
from tests.helpers import post


@pytest.fixture
def log_lines():
    """Every line the app logs during the test, formatted exactly as in production."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    root.removeHandler(handler)


def request_lines(lines):
    return [line for line in lines if line["message"] == "request"]


# Logs

def test_each_request_logs_one_json_line_with_its_route_and_merchant(client, merchant, log_lines):
    merchant_id, headers = merchant
    client.get("/accounts/999", headers={**headers, "X-Request-Id": "trace-1"})

    (line,) = request_lines(log_lines())
    assert line["request_id"] == "trace-1"
    assert (line["method"], line["route"], line["status"], line["merchant_id"]) == (
        "GET", "/accounts/{account_id}", 404, merchant_id)
    assert line["duration_ms"] >= 0


def test_the_request_id_is_sent_back_and_an_unsafe_one_is_replaced(client, merchant):
    _, headers = merchant
    kept = client.get("/accounts/1", headers={**headers, "X-Request-Id": "abc-123"})
    replaced = client.get("/accounts/1", headers={**headers, "X-Request-Id": "two words\nand a newline"})

    assert kept.headers["X-Request-Id"] == "abc-123"
    assert len(replaced.headers["X-Request-Id"]) == 32  # a fresh uuid4 hex, not the caller's text


def test_every_line_of_a_request_carries_its_id(client, shop, log_lines):
    post(client, "/transfers", {**shop["headers"], "X-Request-Id": "pay-42"}, {"from_account_id": shop["customer"],
         "to_account_id": shop["shop"], "amount": 1, "currency": "EGP"})
    logging.getLogger("ledger.test").info("outside any request")

    lines = log_lines()
    assert {line.get("request_id") for line in lines if line["message"] == "request"} >= {"pay-42"}
    assert "request_id" not in lines[-1]


def test_api_keys_never_reach_the_logs(client, merchant, log_lines):
    _, headers = merchant
    client.get("/accounts/1", headers=headers)
    client.get("/accounts/1", headers={"Authorization": headers["Authorization"] + "x"})  # a wrong key, logged as 401

    secret = headers["Authorization"].removeprefix("Bearer ")
    assert log_lines() and not any(secret in json.dumps(line) for line in log_lines())


def test_database_errors_never_carry_the_values_sent():
    secret = "whsec_fake_but_secret"
    with SessionLocal() as session, pytest.raises(DBAPIError) as error:
        session.execute(text("SELECT 1 / 0, CAST(:value AS text)"), {"value": secret})  # fails, without echoing it
    assert secret not in str(error.value)  # this text is what an unhandled error writes to the logs


def test_an_unhandled_error_is_logged_with_its_traceback(shop, log_lines, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(app.main, "transfer", broken)
    client = TestClient(api, raise_server_exceptions=False)

    response = post(client, "/transfers", {**shop["headers"], "X-Request-Id": "boom-1"}, {
        "from_account_id": shop["customer"], "to_account_id": shop["shop"], "amount": 1, "currency": "EGP"})

    assert (response.status_code, response.json()["error"]["code"]) == (500, "internal_error")
    (error,) = [line for line in log_lines() if line["level"] == "ERROR"]
    assert error["request_id"] == "boom-1"
    assert "RuntimeError: disk on fire" in error["exception"]
    assert request_lines(log_lines())[-1]["status"] == 500


# Metrics

def sample(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def scrape(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    return response.text


def test_requests_are_counted_by_route_template_and_status(client, merchant):
    _, headers = merchant
    labels = {"method": "GET", "route": "/accounts/{account_id}", "status": "404"}
    before = sample("ledger_http_requests_total", **labels)

    for account_id in (998, 999):  # two ids, one time series
        client.get(f"/accounts/{account_id}", headers=headers)

    assert sample("ledger_http_requests_total", **labels) == before + 2
    assert sample("ledger_http_request_duration_seconds_count", method="GET", route="/accounts/{account_id}") > 0
    assert "account_id=" not in scrape(client) and "merchant" not in scrape(client)  # no per-customer series


def test_outbox_lag_and_deliveries_come_from_the_database(client, db, shop):
    post(client, "/webhook-endpoints", shop["headers"], {"url": "http://127.0.0.1:9/hooks"})
    post(client, "/holds", shop["headers"], {"account_id": shop["customer"], "amount": 1, "currency": "EGP"})
    db.execute(text("UPDATE outbox_events SET created_at = now() - interval '90 seconds'"))  # a stuck worker
    db.commit()

    scrape(client)
    assert sample("ledger_database_up") == 1
    assert sample("ledger_outbox_lag_seconds") >= 90
    assert sample("ledger_webhook_deliveries", status="pending") == 0  # nothing fanned out yet


def test_the_last_reconciliation_is_exposed(client, db, shop):
    assert "ledger_reconciliation_mismatches" not in scrape(client)  # never run yet
    db.execute(text("UPDATE accounts SET balance = balance + 1 WHERE id = :a"), {"a": shop["shop"]})
    db.commit()
    with Session(engine) as session:
        reconcile(session)

    scrape(client)
    assert sample("ledger_reconciliation_mismatches") == 2
    assert sample("ledger_reconciliation_last_run_timestamp_seconds") > 0

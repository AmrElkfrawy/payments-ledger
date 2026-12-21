"""Idempotency keys over real HTTP: a POST sent twice runs once."""

import json
import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.main import app
from tests.helpers import post


def open_account(client, headers, **body):
    response = post(client, "/accounts", headers, {"currency": "EGP", "kind": "merchant", **body})
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.fixture
def bank_and_shop(client, merchant):
    _, headers = merchant
    return headers, open_account(client, headers, kind="external", allow_negative=True), open_account(client, headers)


def transfer_body(source, target, amount=1050):
    return {"from_account_id": source, "to_account_id": target, "amount": amount, "currency": "EGP"}


def count_transfers(db):
    count = db.execute(text("SELECT count(*) FROM journal_entries")).scalar_one()
    db.commit()
    return count


def balance(client, headers, account_id):
    return client.get(f"/accounts/{account_id}", headers=headers).json()["balance"]


def test_a_retry_with_the_same_key_replays_the_response_without_moving_money_again(client, db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    first = post(client, "/transfers", headers, transfer_body(bank, shop), key="retry-1")
    again = post(client, "/transfers", headers, transfer_body(bank, shop), key="retry-1")

    assert (first.status_code, again.status_code) == (201, 201)
    assert again.content == first.content  # byte for byte
    assert (first.headers["Idempotent-Replayed"], again.headers["Idempotent-Replayed"]) == ("false", "true")
    assert count_transfers(db) == 1
    assert balance(client, headers, shop) == 1050


def test_the_same_json_with_other_spacing_and_field_order_is_the_same_request(client, db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    body = transfer_body(bank, shop)
    post(client, "/transfers", headers, body, key="format-1")

    reordered = json.dumps(dict(reversed(list(body.items()))), indent=4)
    again = client.post("/transfers", content=reordered,
                        headers={**headers, "Idempotency-Key": "format-1", "Content-Type": "application/json"})
    assert again.status_code == 201
    assert again.headers["Idempotent-Replayed"] == "true"
    assert count_transfers(db) == 1


def test_reusing_a_key_for_a_different_request_is_422(client, db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    post(client, "/transfers", headers, transfer_body(bank, shop, 1050), key="reuse-1")
    different = post(client, "/transfers", headers, transfer_body(bank, shop, 9999), key="reuse-1")

    assert different.status_code == 422
    assert different.json()["error"]["code"] == "idempotency_key_reused"
    assert balance(client, headers, shop) == 1050


def test_the_path_is_part_of_the_request(client, bank_and_shop):
    headers, bank, shop = bank_and_shop
    post(client, "/accounts", headers, {"currency": "EGP", "kind": "fees"}, key="path-1")
    response = post(client, "/transfers", headers, transfer_body(bank, shop), key="path-1")
    assert response.json()["error"]["code"] == "idempotency_key_reused"


def test_a_business_error_is_stored_and_replayed_too(client, db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    empty = open_account(client, headers)
    refused = post(client, "/transfers", headers, transfer_body(empty, shop, 500), key="broke-1")
    assert refused.json()["error"]["code"] == "insufficient_funds"

    post(client, "/transfers", headers, transfer_body(bank, empty, 500))  # the account now has the money...
    retry = post(client, "/transfers", headers, transfer_body(empty, shop, 500), key="broke-1")
    assert retry.content == refused.content  # ...but a retry of the same request gets the same answer
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert balance(client, headers, empty) == 500  # the refused transfer never ran


def test_a_validation_error_does_not_use_up_the_key(client, db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    bad = post(client, "/transfers", headers, {**transfer_body(bank, shop), "amount": 10.5}, key="fixable-1")
    assert bad.status_code == 422
    fixed = post(client, "/transfers", headers, transfer_body(bank, shop), key="fixable-1")
    assert fixed.status_code == 201
    assert fixed.headers["Idempotent-Replayed"] == "false"


def test_keys_belong_to_one_merchant(client, db, merchant, other_merchant):
    for _, headers in (merchant, other_merchant):
        bank = open_account(client, headers, kind="external", allow_negative=True)
        shop = open_account(client, headers)
        response = post(client, "/transfers", headers, transfer_body(bank, shop), key="shared-key")
        assert (response.status_code, response.headers["Idempotent-Replayed"]) == (201, "false")
    assert count_transfers(db) == 2


def test_a_key_older_than_24_hours_counts_as_new(client, db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    post(client, "/transfers", headers, transfer_body(bank, shop), key="old-1")
    db.execute(text("UPDATE idempotency_keys SET created_at = now() - interval '25 hours' WHERE key = 'old-1'"))
    db.commit()

    again = post(client, "/transfers", headers, transfer_body(bank, shop), key="old-1")
    assert (again.status_code, again.headers["Idempotent-Replayed"]) == (201, "false")
    assert count_transfers(db) == 2


@pytest.mark.parametrize("key", [None, "", "k" * 256])
def test_the_key_is_required_and_at_most_255_characters(client, bank_and_shop, key):
    headers, bank, shop = bank_and_shop
    extra = {} if key is None else {"Idempotency-Key": key}
    response = client.post("/transfers", headers={**headers, **extra}, json=transfer_body(bank, shop))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert response.json()["error"]["field"] == "Idempotency-Key"


def test_20_identical_requests_at_the_same_moment_move_money_once(db, bank_and_shop):
    headers, bank, shop = bank_and_shop
    start = threading.Barrier(20)
    responses, lock = [], threading.Lock()

    def send():
        # One client per thread: 20 requests really in flight together. raise_server_exceptions=False turns a
        # crash into a 500 response; otherwise it raises inside this thread, where it can't fail the test.
        client = TestClient(app, raise_server_exceptions=False)
        start.wait()
        response = post(client, "/transfers", headers, transfer_body(bank, shop), key="race-1")
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=send) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(responses) == 20  # every request answered
    statuses = sorted(response.status_code for response in responses)
    assert set(statuses) <= {201, 409}, statuses  # anything else (a 500 from a duplicate key) is a failure
    created = [response.content for response in responses if response.status_code == 201]
    assert created and len(set(created)) == 1  # every success is the same response
    assert all(r.json()["error"]["code"] == "request_in_progress" for r in responses if r.status_code == 409)
    assert count_transfers(db) == 1
    assert balance(TestClient(app), headers, shop) == 1050

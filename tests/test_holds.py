"""Holds: reserve money now, capture it (fully or partly) or void it later."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.main import app
from tests.helpers import create_account, create_merchant, post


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


def balances(client, headers, account_id):
    account = client.get(f"/accounts/{account_id}", headers=headers).json()
    return account["balance"], account["available"]


def hold(client, shop, amount=600):
    return post(client, "/holds", shop["headers"], {"account_id": shop["customer"], "amount": amount, "currency": "EGP"})


def capture(client, shop, hold_id, amount=None):
    body = {"to_account_id": shop["shop"]} | ({"amount": amount} if amount is not None else {})
    return post(client, f"/holds/{hold_id}/capture", shop["headers"], body)


def void(client, shop, hold_id):
    return post(client, f"/holds/{hold_id}/void", shop["headers"])


def test_a_hold_lowers_available_but_not_balance(client, shop):
    response = hold(client, shop)

    assert response.status_code == 201
    assert response.json()["status"] == "active"
    assert balances(client, shop["headers"], shop["customer"]) == (1000, 400)


def test_held_money_cannot_be_spent_or_held_twice(client, shop):
    hold(client, shop, 600)

    response = hold(client, shop, 401)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "insufficient_funds")
    response = post(client, "/transfers", shop["headers"], {"from_account_id": shop["customer"],
                    "to_account_id": shop["shop"], "amount": 401, "currency": "EGP"})
    assert (response.status_code, response.json()["error"]["code"]) == (422, "insufficient_funds")
    assert hold(client, shop, 400).status_code == 201  # exactly what is left is fine


def test_a_full_capture_moves_the_held_money(client, shop):
    hold_id = hold(client, shop).json()["id"]

    response = capture(client, shop, hold_id)

    assert response.status_code == 200
    assert response.json()["status"] == "captured"
    assert response.json()["captured_amount"] == 600
    assert response.json()["capture_entry_id"] is not None
    assert balances(client, shop["headers"], shop["customer"]) == (400, 400)
    assert balances(client, shop["headers"], shop["shop"]) == (600, 600)


def test_a_partial_capture_moves_part_and_releases_the_rest(client, shop):
    hold_id = hold(client, shop, 600).json()["id"]

    response = capture(client, shop, hold_id, 450)

    assert response.json()["captured_amount"] == 450
    assert balances(client, shop["headers"], shop["customer"]) == (550, 550)  # the other 150 is free again
    assert balances(client, shop["headers"], shop["shop"]) == (450, 450)


def test_a_void_releases_everything_and_moves_nothing(client, shop):
    hold_id = hold(client, shop).json()["id"]

    response = void(client, shop, hold_id)

    assert (response.status_code, response.json()["status"]) == (200, "voided")
    assert balances(client, shop["headers"], shop["customer"]) == (1000, 1000)
    assert balances(client, shop["headers"], shop["shop"]) == (0, 0)


@pytest.mark.parametrize("first, second", [("capture", "capture"), ("capture", "void"),
                                           ("void", "capture"), ("void", "void")])
def test_a_finished_hold_cannot_be_captured_or_voided_again(client, shop, first, second):
    actions = {"capture": capture, "void": void}
    hold_id = hold(client, shop).json()["id"]
    actions[first](client, shop, hold_id)
    before = balances(client, shop["headers"], shop["customer"])

    response = actions[second](client, shop, hold_id)

    assert (response.status_code, response.json()["error"]["code"]) == (409, "hold_not_active")
    assert balances(client, shop["headers"], shop["customer"]) == before


def test_capturing_more_than_the_hold_is_refused(client, shop):
    hold_id = hold(client, shop, 600).json()["id"]

    response = capture(client, shop, hold_id, 601)

    assert (response.status_code, response.json()["error"]["code"]) == (422, "invalid_amount")
    assert balances(client, shop["headers"], shop["customer"]) == (1000, 400)  # still held, still active


def test_capturing_into_another_currency_or_the_same_account_is_refused(client, shop):
    usd = post(client, "/accounts", shop["headers"], {"currency": "USD", "kind": "merchant"}).json()["id"]
    hold_id = hold(client, shop).json()["id"]

    response = post(client, f"/holds/{hold_id}/capture", shop["headers"], {"to_account_id": usd})
    assert (response.status_code, response.json()["error"]["code"]) == (422, "currency_mismatch")
    response = post(client, f"/holds/{hold_id}/capture", shop["headers"], {"to_account_id": shop["customer"]})
    assert (response.status_code, response.json()["error"]["code"]) == (422, "same_account")


def test_a_hold_in_the_wrong_currency_is_refused(client, shop):
    response = post(client, "/holds", shop["headers"], {"account_id": shop["customer"], "amount": 1, "currency": "USD"})

    assert (response.status_code, response.json()["error"]["code"]) == (422, "currency_mismatch")


def test_another_merchants_holds_and_accounts_are_404(client, shop, other_merchant):
    _, other = other_merchant
    hold_id = hold(client, shop).json()["id"]
    theirs = post(client, "/accounts", other, {"currency": "EGP", "kind": "merchant"}).json()["id"]

    assert post(client, f"/holds/{hold_id}/capture", other, {"to_account_id": theirs}).status_code == 404
    assert post(client, f"/holds/{hold_id}/void", other).status_code == 404
    response = post(client, "/holds", other, {"account_id": shop["customer"], "amount": 1, "currency": "EGP"})
    assert response.status_code == 404
    # and a merchant can't capture its own hold into someone else's account
    response = post(client, f"/holds/{hold_id}/capture", shop["headers"], {"to_account_id": theirs})
    assert (response.status_code, response.json()["error"]["code"]) == (404, "account_not_found")


def test_a_capture_retried_with_the_same_key_is_replayed_not_rejected(client, shop):
    hold_id = hold(client, shop).json()["id"]
    body = {"to_account_id": shop["shop"]}

    first = post(client, f"/holds/{hold_id}/capture", shop["headers"], body, key="cap-1")
    retry = post(client, f"/holds/{hold_id}/capture", shop["headers"], body, key="cap-1")

    assert retry.status_code == 200  # the client sees its own success again, not 409 hold_not_active
    assert retry.content == first.content
    assert retry.headers["Idempotent-Replayed"] == "true"


def test_20_captures_and_voids_of_one_hold_at_the_same_moment_finish_it_once(client, shop):
    hold_id = hold(client, shop, 600).json()["id"]
    start, lock, responses = threading.Barrier(20), threading.Lock(), []

    def send(action):
        local = TestClient(app, raise_server_exceptions=False)  # a crash becomes a 500 the test can see
        start.wait()
        response = action(local, shop, hold_id)  # every request has its own Idempotency-Key
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=send, args=(capture if n % 2 else void,)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(responses) == 20
    winners = [response for response in responses if response.status_code == 200]
    assert len(winners) == 1
    assert all(response.json()["error"]["code"] == "hold_not_active" for response in responses if response not in winners)
    if winners[0].json()["status"] == "captured":
        assert balances(client, shop["headers"], shop["customer"]) == (400, 400)
        assert balances(client, shop["headers"], shop["shop"]) == (600, 600)
    else:
        assert balances(client, shop["headers"], shop["customer"]) == (1000, 1000)
        assert balances(client, shop["headers"], shop["shop"]) == (0, 0)


# The rules below are enforced by PostgreSQL itself: each test breaks one in raw SQL.

@pytest.fixture
def sql_hold(db):
    merchant_id = create_merchant(db)
    account = create_account(db, merchant_id, allow_negative=True)
    hold_id = db.execute(text("INSERT INTO holds (account_id, currency, amount) VALUES (:a, 'EGP', 100) RETURNING id"),
                         {"a": account}).scalar_one()
    db.commit()
    return hold_id


def test_sql_a_finished_hold_cannot_be_reopened(db, sql_hold):
    db.execute(text("UPDATE holds SET status = 'voided' WHERE id = :h"), {"h": sql_hold})
    db.commit()

    with pytest.raises(IntegrityError, match="already voided and cannot change"):
        db.execute(text("UPDATE holds SET status = 'active' WHERE id = :h"), {"h": sql_hold})


def test_sql_a_holds_amount_cannot_change(db, sql_hold):
    with pytest.raises(IntegrityError, match="cannot change"):
        db.execute(text("UPDATE holds SET amount = 1 WHERE id = :h"), {"h": sql_hold})


def test_sql_a_hold_cannot_be_deleted(db, sql_hold):
    with pytest.raises(IntegrityError, match="holds cannot be deleted"):
        db.execute(text("DELETE FROM holds WHERE id = :h"), {"h": sql_hold})


def test_sql_a_captured_hold_needs_its_amount_and_entry(db, sql_hold):
    with pytest.raises(IntegrityError, match="ck_holds_capture_fields"):
        db.execute(text("UPDATE holds SET status = 'captured' WHERE id = :h"), {"h": sql_hold})


def test_sql_cannot_capture_more_than_the_hold(db, sql_hold):
    entry = db.execute(text("INSERT INTO journal_entries (merchant_id, kind) "
                            "VALUES ((SELECT min(id) FROM merchants), 'capture') RETURNING id")).scalar_one()

    with pytest.raises(IntegrityError, match="ck_holds_captured_within_amount"):
        db.execute(text("UPDATE holds SET status = 'captured', captured_amount = 101, capture_entry_id = :e "
                        "WHERE id = :h"), {"e": entry, "h": sql_hold})


def test_sql_available_can_never_exceed_balance(db):
    account = create_account(db, create_merchant(db))

    with pytest.raises(IntegrityError, match="ck_accounts_available_within_balance"):
        db.execute(text("UPDATE accounts SET available = available + 1 WHERE id = :a"), {"a": account})

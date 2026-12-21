"""Refunds give back captured money; reversals undo a transfer. Neither edits history."""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app.db import engine
from app.main import app
from tests.helpers import balances, post


def error(response):
    return response.status_code, response.json()["error"]["code"]


@pytest.fixture
def captured(client, shop):
    """The customer's 1000: 600 held, 450 of it captured into the shop. Returns (shop, hold_id)."""
    hold_id = post(client, "/holds", shop["headers"],
                   {"account_id": shop["customer"], "amount": 600, "currency": "EGP"}).json()["id"]
    post(client, f"/holds/{hold_id}/capture", shop["headers"], {"to_account_id": shop["shop"], "amount": 450})
    return shop, hold_id


def refund(client, shop, hold_id, amount=None):
    return post(client, "/refunds", shop["headers"], {"hold_id": hold_id} | ({"amount": amount} if amount else {}))


def at_once(count, send):
    """Run send(client) in `count` threads released together; return every response."""
    start, lock, responses = threading.Barrier(count), threading.Lock(), []

    def run():
        local = TestClient(app, raise_server_exceptions=False)  # a crash becomes a 500 the test can see
        start.wait()
        response = send(local)
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=run) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(responses) == count
    return responses


# Refunds

def test_a_partial_refund_moves_money_back_to_the_customer(client, captured):
    shop, hold_id = captured

    response = refund(client, shop, hold_id, 100)

    assert response.status_code == 201
    assert (response.json()["hold_id"], response.json()["amount"]) == (hold_id, 100)
    assert balances(client, shop["headers"], shop["customer"]) == (650, 650)
    assert balances(client, shop["headers"], shop["shop"]) == (350, 350)


def test_without_an_amount_everything_left_is_refunded(client, captured):
    shop, hold_id = captured
    refund(client, shop, hold_id, 100)

    response = refund(client, shop, hold_id)

    assert response.json()["amount"] == 350
    assert balances(client, shop["headers"], shop["customer"]) == (1000, 1000)
    assert error(refund(client, shop, hold_id)) == (409, "fully_refunded")


def test_refunds_never_add_up_to_more_than_was_captured(client, captured):
    shop, hold_id = captured
    refund(client, shop, hold_id, 400)

    assert error(refund(client, shop, hold_id, 51)) == (422, "refund_exceeds_capture")
    assert refund(client, shop, hold_id, 50).status_code == 201


@pytest.mark.parametrize("finish", [None, "void"])
def test_only_a_captured_hold_can_be_refunded(client, shop, finish):
    hold_id = post(client, "/holds", shop["headers"],
                   {"account_id": shop["customer"], "amount": 600, "currency": "EGP"}).json()["id"]
    if finish:
        post(client, f"/holds/{hold_id}/{finish}", shop["headers"])

    assert error(refund(client, shop, hold_id, 1)) == (409, "hold_not_captured")


def test_a_refund_needs_the_money_to_still_be_there(client, captured):
    shop, hold_id = captured
    elsewhere = post(client, "/accounts", shop["headers"], {"currency": "EGP", "kind": "merchant"}).json()["id"]
    post(client, "/transfers", shop["headers"],  # the shop spends 400 of the 450 it was paid
         {"from_account_id": shop["shop"], "to_account_id": elsewhere, "amount": 400, "currency": "EGP"})

    assert error(refund(client, shop, hold_id, 51)) == (422, "insufficient_funds")
    assert refund(client, shop, hold_id, 50).status_code == 201


def test_another_merchants_hold_cannot_be_refunded(client, captured, other_merchant):
    _, hold_id = captured
    _, other = other_merchant

    assert error(post(client, "/refunds", other, {"hold_id": hold_id})) == (404, "hold_not_found")


def test_20_refunds_of_one_hold_at_once_never_exceed_the_capture(client, captured):
    shop, hold_id = captured  # 450 captured

    responses = at_once(20, lambda local: refund(local, shop, hold_id, 100))

    assert sorted(r.status_code for r in responses) == [201] * 4 + [422] * 16  # 4 x 100 fit, the 5th doesn't
    assert {r.json()["error"]["code"] for r in responses if r.status_code == 422} == {"refund_exceeds_capture"}
    assert balances(client, shop["headers"], shop["shop"]) == (50, 50)


# Reversals

@pytest.fixture
def paid(client, shop):
    """The customer paid the shop 300 by transfer. Returns (shop, entry_id)."""
    entry_id = post(client, "/transfers", shop["headers"], {"from_account_id": shop["customer"],
                    "to_account_id": shop["shop"], "amount": 300, "currency": "EGP"}).json()["id"]
    return shop, entry_id


def reverse(client, shop, entry_id):
    return post(client, f"/entries/{entry_id}/reverse", shop["headers"])


def test_a_reversal_writes_the_opposite_entry_and_restores_balances(client, db, paid):
    shop, entry_id = paid

    response = reverse(client, shop, entry_id)

    assert response.status_code == 201
    assert response.json()["reverses_entry_id"] == entry_id
    assert balances(client, shop["headers"], shop["customer"]) == (1000, 1000)
    assert balances(client, shop["headers"], shop["shop"]) == (0, 0)
    original, reversal = (
        sorted(db.execute(text("SELECT account_id, amount FROM postings WHERE entry_id = :e"), {"e": e}).all())
        for e in (entry_id, response.json()["id"]))
    assert reversal == [(account, -amount) for account, amount in original]  # history kept, plus its mirror


def test_an_entry_can_be_reversed_only_once(client, paid):
    shop, entry_id = paid
    reverse(client, shop, entry_id)

    assert error(reverse(client, shop, entry_id)) == (409, "already_reversed")


def test_reversals_and_captures_cannot_be_reversed(client, paid):
    shop, entry_id = paid
    reversal_id = reverse(client, shop, entry_id).json()["id"]
    hold_id = post(client, "/holds", shop["headers"],
                   {"account_id": shop["customer"], "amount": 10, "currency": "EGP"}).json()["id"]
    capture_id = post(client, f"/holds/{hold_id}/capture", shop["headers"],
                      {"to_account_id": shop["shop"]}).json()["capture_entry_id"]

    assert error(reverse(client, shop, reversal_id)) == (422, "not_reversible")
    assert error(reverse(client, shop, capture_id)) == (422, "not_reversible")  # refund it instead


def test_a_reversal_needs_the_money_to_still_be_there(client, paid):
    shop, entry_id = paid
    post(client, "/transfers", shop["headers"],  # the shop passes 1 of the 300 on
         {"from_account_id": shop["shop"], "to_account_id": shop["customer"], "amount": 1, "currency": "EGP"})

    assert error(reverse(client, shop, entry_id)) == (422, "insufficient_funds")


def test_another_merchants_entry_is_404(client, paid, other_merchant):
    _, entry_id = paid
    _, other = other_merchant

    assert error(post(client, f"/entries/{entry_id}/reverse", other)) == (404, "entry_not_found")


def test_20_reversals_of_one_entry_at_once_reverse_it_once(client, paid):
    shop, entry_id = paid

    responses = at_once(20, lambda local: reverse(local, shop, entry_id))

    assert sorted(r.status_code for r in responses) == [201] + [409] * 19
    assert balances(client, shop["headers"], shop["customer"]) == (1000, 1000)


# The rules below are enforced by PostgreSQL itself: each test breaks one in raw SQL.

def insert_refund(conn, hold_id, amount):
    entry = conn.execute(text("INSERT INTO journal_entries (merchant_id, kind) "
                              "VALUES ((SELECT min(id) FROM merchants), 'refund') RETURNING id")).scalar_one()
    return conn.execute(text("INSERT INTO refunds (hold_id, amount, entry_id) VALUES (:h, :a, :e) RETURNING id"),
                        {"h": hold_id, "a": amount, "e": entry}).scalar_one()


def test_sql_refunds_cannot_exceed_the_capture(db, captured):
    _, hold_id = captured
    insert_refund(db, hold_id, 400)

    with pytest.raises(IntegrityError, match="would total 451, more than the 450 captured"):
        insert_refund(db, hold_id, 51)


def test_sql_a_hold_that_is_not_captured_cannot_be_refunded(client, db, shop):
    hold_id = post(client, "/holds", shop["headers"],
                   {"account_id": shop["customer"], "amount": 600, "currency": "EGP"}).json()["id"]

    with pytest.raises(IntegrityError, match="is not captured"):
        insert_refund(db, hold_id, 1)


def test_sql_two_refunds_at_once_are_checked_one_after_the_other(db, captured):
    """The trigger locks the hold, so the second refund waits and then sees the first one."""
    _, hold_id = captured
    pool = create_engine(engine.url)
    with pool.connect() as first, pool.connect() as second:
        insert_refund(first, hold_id, 300)  # not committed: holds the hold's lock
        outcome = []

        def other_refund():
            try:
                insert_refund(second, hold_id, 300)
                outcome.append("inserted")
            except IntegrityError as exc:
                outcome.append(str(exc.orig))

        thread = threading.Thread(target=other_refund)
        thread.start()
        thread.join(timeout=1)
        assert thread.is_alive()  # waiting on the lock, not reading a total that is about to change
        first.commit()
        thread.join()
    pool.dispose()
    assert "would total 600, more than the 450 captured" in outcome[0]


@pytest.mark.parametrize("statement", ["UPDATE refunds SET amount = 1", "DELETE FROM refunds"])
def test_sql_refunds_are_append_only(db, captured, statement):
    _, hold_id = captured
    insert_refund(db, hold_id, 100)
    db.commit()

    with pytest.raises(IntegrityError, match="refunds are append-only"):
        db.execute(text(statement))


def test_sql_an_entry_cannot_be_reversed_twice(db, paid):
    _, entry_id = paid
    insert = text("INSERT INTO journal_entries (merchant_id, kind, reverses_entry_id) "
                  "VALUES ((SELECT min(id) FROM merchants), 'reversal', :e)")
    db.execute(insert, {"e": entry_id})

    with pytest.raises(IntegrityError, match="uq_journal_entries_reverses_entry_id"):
        db.execute(insert, {"e": entry_id})


@pytest.mark.parametrize("kind, reverses", [("reversal", None), ("transfer", "existing")])
def test_sql_only_a_reversal_names_an_entry_and_it_always_does(db, paid, kind, reverses):
    _, entry_id = paid

    with pytest.raises(IntegrityError, match="ck_journal_entries_reversal_names_entry"):
        db.execute(text("INSERT INTO journal_entries (merchant_id, kind, reverses_entry_id) "
                        "VALUES ((SELECT min(id) FROM merchants), :k, :e)"),
                   {"k": kind, "e": entry_id if reverses else None})

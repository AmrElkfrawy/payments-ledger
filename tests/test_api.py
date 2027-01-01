"""The HTTP API end to end: real requests, real API keys, real PostgreSQL."""

import pytest
from sqlalchemy import text

from app.money import BIGINT_MAX
from tests.helpers import post


def error(response):
    return response.status_code, response.json()["error"]["code"]


def open_account(client, headers, **body):
    response = post(client, "/accounts", headers=headers, json={"currency": "EGP", "kind": "merchant", **body})
    assert response.status_code == 201, response.text
    return response.json()["id"]


# --- API keys ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("authorization", [None, "", "Bearer", "Token abc", "Bearer abc", "Bearer ldg_only-two"])
def test_missing_or_malformed_key_is_401(client, merchant, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = client.get("/accounts/1", headers=headers)
    assert error(response) == (401, "unauthorized")
    assert response.json()["error"]["field"] is None


def test_openapi_declares_the_api_key(client):
    """/docs only shows an Authorize button, and only sends the key, if the spec declares Bearer auth."""
    spec = client.get("/openapi.json").json()
    schemes = spec["components"].get("securitySchemes", {})
    bearer = [name for name, scheme in schemes.items() if (scheme["type"], scheme["scheme"]) == ("http", "bearer")]
    assert len(bearer) == 1
    for path, methods in spec["paths"].items():
        for method, operation in methods.items():
            expected = None if path == "/health" else [{bearer[0]: []}]
            assert operation.get("security") == expected, f"{method} {path}"


def test_wrong_secret_with_a_real_prefix_is_401(client, merchant):
    _, headers = merchant
    real = headers["Authorization"]
    forged = real[:-4] + ("AAAA" if not real.endswith("AAAA") else "BBBB")
    assert error(client.get("/accounts/1", headers={"Authorization": forged})) == (401, "unauthorized")


def test_unknown_prefix_is_401(client, merchant):
    assert error(client.get("/accounts/1", headers={"Authorization": "Bearer ldg_000000000000_secret"})) == \
        (401, "unauthorized")


def test_the_key_itself_is_never_stored(db, merchant):
    _, headers = merchant
    key = headers["Authorization"].removeprefix("Bearer ")
    row = db.execute(text("SELECT * FROM merchants")).mappings().one()
    assert key not in [str(value) for value in row.values()]
    assert key.split("_")[1] == row["api_key_prefix"]  # only the public prefix is kept as-is


# --- Accounts ---------------------------------------------------------------------------------------------

def test_create_and_read_an_account(client, merchant):
    _, headers = merchant
    created = post(client, "/accounts", headers=headers, json={"currency": "USD", "kind": "customer"})
    assert created.status_code == 201
    # balance, available and created_at come from database defaults: they must be in the response too
    assert created.json()["created_at"]
    assert client.get(f"/accounts/{created.json()['id']}", headers=headers).json() == created.json()
    assert {k: created.json()[k] for k in ("currency", "kind", "allow_negative", "balance", "available")} == \
        {"currency": "USD", "kind": "customer", "allow_negative": False, "balance": 0, "available": 0}


@pytest.mark.parametrize("body, field", [
    ({"currency": "egp", "kind": "merchant"}, "currency"),
    ({"currency": "EGP", "kind": "bank"}, "kind"),
    ({"currency": "EGP", "kind": "merchant", "allow_negative": "yes"}, "allow_negative"),
    ({"currency": "EGP", "kind": "merchant", "balance": 1_000_000}, "balance"),  # can't set your own balance
])
def test_invalid_account_requests_are_422_with_the_field(client, merchant, body, field):
    _, headers = merchant
    response = post(client, "/accounts", headers=headers, json=body)
    assert error(response) == (422, "validation_error")
    assert response.json()["error"]["field"] == field


def test_another_merchants_account_is_404_not_403(client, merchant, other_merchant):
    _, mine = merchant
    _, theirs = other_merchant
    their_account = open_account(client, theirs)
    assert error(client.get(f"/accounts/{their_account}", headers=mine)) == (404, "account_not_found")
    assert error(client.get("/accounts/999999", headers=mine)) == (404, "account_not_found")  # same answer


def test_an_id_too_large_for_the_database_is_422_not_500(client, merchant):
    _, headers = merchant
    assert error(client.get(f"/accounts/{BIGINT_MAX + 1}", headers=headers)) == (422, "validation_error")


# --- Transfers --------------------------------------------------------------------------------------------

def test_transfer_moves_money(client, merchant):
    _, headers = merchant
    bank = open_account(client, headers, kind="external", allow_negative=True)
    shop = open_account(client, headers)

    response = post(client, "/transfers", headers=headers, json={
        "from_account_id": bank, "to_account_id": shop, "amount": 1050, "currency": "EGP", "description": "top-up"})
    assert response.status_code == 201, response.text
    assert response.json()["amount"] == 1050
    assert client.get(f"/accounts/{shop}", headers=headers).json()["balance"] == 1050
    assert client.get(f"/accounts/{bank}", headers=headers).json()["balance"] == -1050


def test_insufficient_funds_is_422_on_the_amount_field(client, merchant):
    _, headers = merchant
    shop, other = open_account(client, headers), open_account(client, headers)
    response = post(client, "/transfers", headers=headers, json={
        "from_account_id": shop, "to_account_id": other, "amount": 1, "currency": "EGP"})
    assert response.json() == {"error": {"code": "insufficient_funds", "message": "Not enough available balance",
                                         "field": "amount"}}
    assert response.status_code == 422


@pytest.mark.parametrize("amount", [10.5, 10.0, "1050", 0, -1])
def test_amount_must_be_a_whole_positive_number_of_minor_units(client, merchant, amount):
    _, headers = merchant
    shop, other = open_account(client, headers), open_account(client, headers)
    response = post(client, "/transfers", headers=headers, json={
        "from_account_id": shop, "to_account_id": other, "amount": amount, "currency": "EGP"})
    assert error(response) == (422, "validation_error")
    assert response.json()["error"]["field"] == "amount"


def test_cannot_move_money_out_of_another_merchants_account(client, merchant, other_merchant):
    _, mine = merchant
    _, theirs = other_merchant
    their_bank = open_account(client, theirs, kind="external", allow_negative=True)
    my_shop = open_account(client, mine)

    response = post(client, "/transfers", headers=mine, json={
        "from_account_id": their_bank, "to_account_id": my_shop, "amount": 1_000_000, "currency": "EGP"})
    assert error(response) == (404, "account_not_found")
    assert client.get(f"/accounts/{my_shop}", headers=mine).json()["balance"] == 0


def test_transfer_without_a_key_is_401(client, merchant):
    response = post(client, "/transfers", json={
        "from_account_id": 1, "to_account_id": 2, "amount": 1, "currency": "EGP"})
    assert error(response) == (401, "unauthorized")

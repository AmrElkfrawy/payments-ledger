"""GET /accounts/{id}/entries: an account's history, the postings its balance is the sum of."""

from tests.helpers import balances, post


def history(client, headers, account_id, limit=50):
    """Every page, followed through next_after. Returns (items, number of pages)."""
    items, after, pages = [], 0, 0
    while after is not None:
        page = client.get(f"/accounts/{account_id}/entries?after={after}&limit={limit}", headers=headers).json()
        items += page["data"]
        after, pages = page["next_after"], pages + 1
    return items, pages


def pay(client, shop, amount):
    return post(client, "/transfers", shop["headers"], {"from_account_id": shop["customer"],
                "to_account_id": shop["shop"], "amount": amount, "currency": "EGP", "description": f"order {amount}"})


def test_the_history_explains_the_balance(client, shop):
    first = pay(client, shop, 100).json()["id"]
    pay(client, shop, 50)
    reversal = post(client, f"/entries/{first}/reverse", shop["headers"]).json()["id"]

    items, _ = history(client, shop["headers"], shop["shop"])

    assert [(i["kind"], i["amount"], i["reverses_entry_id"]) for i in items] == [
        ("transfer", 100, None), ("transfer", 50, None), ("reversal", -100, first)]
    assert items[0]["description"] == "order 100"
    assert items[2]["entry_id"] == reversal
    assert sum(i["amount"] for i in items) == balances(client, shop["headers"], shop["shop"])[0]


def test_pages_cover_everything_once_even_while_new_entries_arrive(client, shop):
    for amount in range(1, 6):
        pay(client, shop, amount)
    page = client.get(f"/accounts/{shop['shop']}/entries?limit=2", headers=shop["headers"]).json()
    pay(client, shop, 6)  # written while the client is between pages

    rest, pages = history(client, shop["headers"], shop["shop"], limit=2)
    rest = [i for i in rest if i["id"] > page["data"][-1]["id"]]

    assert [i["amount"] for i in page["data"] + rest] == [1, 2, 3, 4, 5, 6]
    assert pages == 3  # 6 items, 2 per page; the last page says next_after = null


def test_another_merchants_account_history_is_404(client, shop, other_merchant):
    response = client.get(f"/accounts/{shop['shop']}/entries", headers=other_merchant[1])

    assert (response.status_code, response.json()["error"]["code"]) == (404, "account_not_found")


def test_limit_must_be_between_1_and_100(client, shop):
    for limit in (0, 101):
        response = client.get(f"/accounts/{shop['shop']}/entries?limit={limit}", headers=shop["headers"])
        assert (response.status_code, response.json()["error"]["field"]) == (422, "limit")

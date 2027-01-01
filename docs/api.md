# API reference

Interactive OpenAPI docs are served at `/docs` when the API is running: click **Authorize** and paste an API key
(without `Bearer`) to try requests. Postman can import the same spec from `/openapi.json`.

All requests use `Authorization: Bearer <api key>`. All `POST` requests require an
`Idempotency-Key` header (see [Idempotency](#idempotency)). Every error has the same shape:

```json
{"error": {"code": "insufficient_funds", "message": "...", "field": "amount"}}
```

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Checks the database connection (no API key) |
| POST | `/accounts` | Open an account (currency, kind) |
| GET | `/accounts/{id}` | Balance and available amount |
| POST | `/transfers` | Move money between two accounts |
| GET | `/accounts/{id}/entries` | Entry history, cursor-paginated |
| POST | `/holds` | Reserve money (authorize) |
| POST | `/holds/{id}/capture` | Move held money, fully or partially |
| POST | `/holds/{id}/void` | Release a hold |
| POST | `/refunds` | Refund all or part of a captured payment |
| POST | `/entries/{id}/reverse` | Undo a transfer with an opposite entry |
| POST | `/webhook-endpoints` | Register a URL for events |
| GET | `/events` | This merchant's events and their deliveries, cursor-paginated |
| POST | `/webhook-deliveries/{id}/replay` | Re-send a delivery |
| GET | `/metrics` | Prometheus metrics (no API key: counts and timings only) |

Amounts are integers in minor units (`1050` = 10.50 EGP). Fractional amounts such as `10.5`, and even
`10.0`, are rejected rather than rounded.

API keys look like `ldg_<prefix>_<secret>`. Only the prefix and a SHA-256 hash are stored; the key is
shown once, when the merchant is created.

Merchants can only see their own data: a request for another merchant's resource returns 404.

Lists are paged with a cursor: `?after=<id>&limit=<1-100>` returns items with a larger id, oldest first, and
`next_after` to pass for the next page (`null` on the last one). New items arriving between pages can't make
a client skip or repeat one.

## Holds

A hold reserves money without moving it, like a card authorization: `available` drops,
`balance` stays. Later the hold is either **captured** (all or part of it moves to another
account in one journal entry, and the rest is released) or **voided** (all of it is released).

```
POST /holds              {"account_id": 2, "amount": 600, "currency": "EGP"}   balance 1000, available 400
POST /holds/1/capture    {"to_account_id": 3, "amount": 450}                  balance  550, available 550
POST /holds/1/capture    ...                                                  409 hold_not_active
```

A finished hold can't be captured or voided again: `409 hold_not_active`. The hold row is locked
before its accounts, and its status is checked after the lock, so two captures racing for the same
hold can't both win.

## Refunds and reversals

History is never edited. Money is given back with new entries:

- A **refund** returns all or part of a captured hold, from the account the capture paid into back
  to the held account. Without an `amount`, everything not yet refunded is returned. Refunds of one
  hold never total more than was captured (`422 refund_exceeds_capture`, `409 fully_refunded`).
- A **reversal** undoes a transfer with a new entry whose postings are the originals negated. An
  entry can be reversed once (`409 already_reversed`). Captures are refunded, not reversed, and a
  reversal can't be reversed (`422 not_reversible`).

Both need the money to still be there: if the receiving account already spent it, the answer is
`422 insufficient_funds`.

## Idempotency

Send a unique `Idempotency-Key` (1 to 255 characters, for example a UUID) with every `POST`, and
reuse it when you retry the same request. Keys are scoped to the merchant and kept for 24 hours.

| Situation | Response |
|---|---|
| New key | The request runs; its response is stored with the key, in the same transaction |
| Same key, same request | The stored response, byte for byte, with `Idempotent-Replayed: true`. Nothing runs again |
| Same key, same request, first one still running | `409 request_in_progress`: retry shortly |
| Same key, different request (body or path) | `422 idempotency_key_reused` |

"The same request" ignores JSON whitespace and field order. Business errors such as
`insufficient_funds` are stored and replayed too, so a key always gets one answer; validation
errors (`422 validation_error`) are not stored, so the key can be reused once the request is fixed.

## Webhooks

Register a URL with `POST /webhook-endpoints {"url": "https://...", "events": ["transfer.created"]}`
(no `events` = all of them). The response includes the endpoint's signing **secret, shown only once**.

Events: `transfer.created`, `hold.created`, `hold.captured`, `hold.voided`, `refund.created`,
`entry.reversed`. Each is written in the same transaction as the money it describes, then sent by the
worker as a `POST`:

```
Ledger-Event-Id: 42
Ledger-Signature: t=1797820362,v1=5f2b...   (hex HMAC-SHA256 of "<t>.<body>" with the endpoint's secret)

{"created_at": "...", "data": {"entry_id": 7, "amount": 1050, ...}, "id": 42, "type": "transfer.created"}
```

Receivers should:

1. **Check the signature**: compute `HMAC-SHA256(secret, t + "." + raw_body)`, compare it with `v1` in
   constant time, and reject `t` older than 5 minutes (stops replays of a captured request).
2. **De-duplicate on the event id.** Delivery is **at least once**: if the worker can't confirm a delivery
   (timeout, crash), it sends it again.
3. **Answer 2xx quickly.** Anything else, a redirect, or no answer within 5 seconds counts as a failure and
   is retried after a random delay of up to 1 s, 2 s, 4 s ... (capped at 1 hour). After 10 failed
   attempts the delivery is marked `failed`.

`GET /events` shows each event with every delivery's status, attempts and last error;
`POST /webhook-deliveries/{id}/replay` queues a finished delivery to be sent again.

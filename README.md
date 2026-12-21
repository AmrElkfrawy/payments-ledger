# Payments Ledger

A payments core: merchants hold accounts, money moves between them with double-entry
bookkeeping, every write is safe to retry, merchants hear about events through signed
webhooks, and a reconciliation job proves the books balance.

The goal is money software that stays correct under **concurrency, retries and failure**,
with the guarantees enforced by PostgreSQL itself, not only by application code.

> **Status: early development.** The skeleton (API, database, migrations, CI) runs. The
> ledger features below are being built; see the [roadmap](#roadmap).

## The problem

The obvious way to move money is wrong:

```sql
UPDATE accounts SET balance = balance - 100 WHERE id = 'A';
UPDATE accounts SET balance = balance + 100 WHERE id = 'B';
```

It works with one user. In production it fails in predictable ways:

| Failure | Example | How this project prevents it |
|---|---|---|
| Concurrent requests | A holds 100; two transfers of 80 both read 100, both pass, A ends at -60 | Row locks (`SELECT ... FOR UPDATE`) taken in ascending id order, so opposite transfers can't deadlock |
| Client retries | A request times out, the client sends it again, the customer pays twice | `Idempotency-Key` on every write: a retry returns the stored response instead of running again |
| Crash mid-operation | Money leaves A but never reaches B | One transaction per operation, and a database trigger that rejects any entry that doesn't sum to zero |
| Event out of sync with money | A webhook is sent for a transaction that later rolls back, or never sent for one that commits | Transactional outbox: the event row is written in the same transaction as the money |
| Edited history | A row is "fixed" in place and the audit trail is gone | Postings are append-only; corrections are reversal entries |
| Floating-point money | `0.1 + 0.2 != 0.3` | Amounts are integers in minor units (`BIGINT`) |
| Silent drift | A cached balance stops matching the postings and nobody notices | Nightly reconciliation compares every balance with the sum of its postings |

## How it works

Every money movement is a **journal entry** made of **postings** (one per account touched).
The postings of an entry always sum to zero: money is moved, never created or destroyed.

A payment of 500 with a 10 fee:

| Account | Out | In |
|---|---:|---:|
| Customer | 500 | |
| Merchant | | 490 |
| Fees | | 10 |

### Invariants (enforced in the database)

1. Money is an integer of minor units. One currency per account.
2. Every journal entry sums to zero per currency (deferred constraint trigger, checked at commit).
3. Postings are append-only: `UPDATE` and `DELETE` are rejected by a trigger.
4. Accounts that may not go negative can't: `CHECK (available >= 0)`, and holds only ever lower
   what is available: `CHECK (available <= balance)`.
5. A hold changes state once (active to captured or voided), never again; it can't be deleted
   and its amount can't change (trigger).
6. Refunds of a hold never add up to more than was captured (trigger, run under the hold's row lock),
   and an entry can be reversed only once (unique index).
7. Each account's cached balance equals the sum of its postings (verified by reconciliation).
8. Every money movement writes its outbox event in the same transaction.

Each invariant has a test that tries to violate it directly in SQL.

## Architecture

```mermaid
flowchart LR
    M[Merchant server] -- "REST + API key + Idempotency-Key" --> API[API<br/>FastAPI]
    API -- "one transaction:<br/>money + outbox event" --> DB[(PostgreSQL<br/>accounts, entries, postings,<br/>holds, outbox)]
    W[Webhook worker] -- "FOR UPDATE SKIP LOCKED" --> DB
    W -- "HMAC-signed POST,<br/>retries with backoff" --> R[Merchant webhook URL]
    REC[Reconciliation job] -- "balance = sum of postings?" --> DB
```

| Component | Role |
|---|---|
| API | Authenticates the merchant, validates input, runs each money operation in one transaction |
| PostgreSQL | Stores everything and enforces the invariants with constraints and triggers |
| Webhook worker | Reads undelivered outbox events, sends signed webhooks, retries with exponential backoff and jitter |
| Reconciliation job | Checks every account's balance against the sum of its postings, and that all postings sum to zero |

There is no message broker: PostgreSQL is the queue (`FOR UPDATE SKIP LOCKED`), so an event
can never get out of sync with the money it describes.

## API

All requests use `Authorization: Bearer <api key>`. All `POST` requests require an
`Idempotency-Key` header (see [Idempotency](#idempotency)). Every error has the same shape:

```json
{"error": {"code": "insufficient_funds", "message": "...", "field": "amount"}}
```

| Method | Path | Purpose | Status |
|---|---|---|---|
| POST | `/accounts` | Open an account (currency, kind) | Available |
| GET | `/accounts/{id}` | Balance and available amount | Available |
| POST | `/transfers` | Move money between two accounts | Available |
| GET | `/accounts/{id}/entries` | Entry history, cursor-paginated | Planned |
| POST | `/holds` | Reserve money (authorize) | Available |
| POST | `/holds/{id}/capture` | Move held money, fully or partially | Available |
| POST | `/holds/{id}/void` | Release a hold | Available |
| POST | `/refunds` | Refund all or part of a captured payment | Available |
| POST | `/entries/{id}/reverse` | Undo a transfer with an opposite entry | Available |
| POST | `/webhook-endpoints` | Register a URL for events | Planned |
| GET | `/events` | Events sent to this merchant | Planned |
| POST | `/webhook-deliveries/{id}/replay` | Re-send a failed delivery | Planned |

Amounts are integers in minor units (`1050` = 10.50 EGP). Fractional amounts such as `10.5`, and even
`10.0`, are rejected rather than rounded.

API keys look like `ldg_<prefix>_<secret>`. Only the prefix and a SHA-256 hash are stored; the key is
shown once, when the merchant is created.

Merchants can only see their own data: a request for another merchant's resource returns 404.

### Holds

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

### Refunds and reversals

History is never edited. Money is given back with new entries:

- A **refund** returns all or part of a captured hold, from the account the capture paid into back
  to the held account. Without an `amount`, everything not yet refunded is returned. Refunds of one
  hold never total more than was captured (`422 refund_exceeds_capture`, `409 fully_refunded`).
- A **reversal** undoes a transfer with a new entry whose postings are the originals negated. An
  entry can be reversed once (`409 already_reversed`). Captures are refunded, not reversed, and a
  reversal can't be reversed (`422 not_reversible`).

Both need the money to still be there: if the receiving account already spent it, the answer is
`422 insufficient_funds`.

### Idempotency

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

Webhooks are delivered **at least once**. Each carries an event id for de-duplication and a
`Ledger-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, t + "." + body)>` header; receivers
should reject timestamps older than 5 minutes.

## Tech stack

Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2 (sync), Alembic, PostgreSQL 16, pytest,
Hypothesis, Docker Compose, GitHub Actions. Planned: Prometheus, k6.

SQLAlchemy is used synchronously on purpose: row locks and transactions are easier to reason
about, and FastAPI runs sync endpoints in a thread pool.

## Getting started

Requirements: Docker with Compose.

```bash
docker compose up --build                          # API on http://localhost:8000
docker compose run --rm api alembic upgrade head   # apply migrations
docker compose run --rm api pytest                 # run the tests
```

Try it:

```bash
docker compose run --rm api python -m app.create_merchant "My shop"   # prints an API key once
export KEY=ldg_...

H=(-H "Authorization: Bearer $KEY" -H "Content-Type: application/json")

curl -X POST localhost:8000/accounts "${H[@]}" -H "Idempotency-Key: acc-1" \
     -d '{"currency": "EGP", "kind": "external", "allow_negative": true}'      # id 1: money from outside
curl -X POST localhost:8000/accounts "${H[@]}" -H "Idempotency-Key: acc-2" \
     -d '{"currency": "EGP", "kind": "merchant"}'                             # id 2
curl -X POST localhost:8000/transfers "${H[@]}" -H "Idempotency-Key: pay-1" \
     -d '{"from_account_id": 1, "to_account_id": 2, "amount": 1050, "currency": "EGP"}'
# run the transfer again with the same key: same response, money moves once
curl localhost:8000/accounts/2 -H "Authorization: Bearer $KEY"                  # balance: 1050
```

- API docs: http://localhost:8000/docs
- Health check: http://localhost:8000/health
- PostgreSQL from the host: `localhost:5433`, user, password and database `ledger`
  (local development credentials only). Tests use a separate `ledger_test` database.

## Testing

Tests run against a real PostgreSQL in Docker, never SQLite or a mocked session, because
locks, constraints and triggers are what is being tested.

- **Database rule tests**: unbalanced entries, edited or deleted postings, wrong-currency
  postings and overdrafts written directly in SQL are all rejected.
- **Property tests** (Hypothesis): random journal entries, half deliberately unbalanced;
  only balanced ones commit, and the books always sum to zero. CI runs the thorough profile.
- **Concurrency tests**: 50 threads with their own connections make 1,000 random transfers
  between 5 accounts; no errors, no deadlocks, every balance equals the sum of its postings.
  40 threads mix 1,000 holds, captures, voids, refunds, transfers and reversals on the same
  accounts; no deadlocks, every account's available amount equals its balance minus its active
  holds, and no hold is refunded beyond its capture.
- **API tests**: API keys, merchant isolation (404 for other merchants' data), validation.
- **Idempotency race**: 20 identical requests with the same key sent at the same moment create
  exactly one transfer; one gets `201`, the others `409` or the replayed `201`.
- **Hold race**: 20 captures and voids of the same hold at the same moment; exactly one wins,
  the others get `409 hold_not_active`.
- **Refund and reversal races**: 20 refunds of 100 on a 450 capture at once: exactly 4 succeed.
  20 reversals of one transfer at once: exactly 1 succeeds.

Planned:

- **Webhook chaos**: a receiver that fails and times out at random still gets every event,
  and nothing is sent for rolled-back work.

## Project layout

```
app/                 FastAPI application
migrations/          Alembic migrations (hand-written: triggers and constraints)
tests/               pytest suite, runs against real PostgreSQL
docker/              Database init script (creates the test database)
.github/workflows/   CI
```

## Roadmap

- [x] Project skeleton: Docker Compose, FastAPI, Alembic, CI, shared error format
- [x] Accounts, journal entries, postings, zero-sum trigger
- [x] Transfers with ordered locks, overdraft protection, append-only postings
- [x] Merchants, API keys, merchant scoping
- [x] Idempotency keys
- [x] Holds, captures, voids
- [x] Refunds, reversals
- [ ] Transactional outbox, webhook worker, signing, retries, replay
- [ ] Reconciliation job
- [ ] Structured logs, Prometheus metrics, load tests

Not in scope: real card processing, bank connections, currency conversion, a user interface.

## Design decisions

Decisions and their trade-offs are recorded in [`docs/decisions/`](docs/decisions/).

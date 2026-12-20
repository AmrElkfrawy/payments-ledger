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
4. Accounts that may not go negative can't: `CHECK (available >= 0)`.
5. Each account's cached balance equals the sum of its postings (verified by reconciliation).
6. Every money movement writes its outbox event in the same transaction.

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

## API (planned)

All requests use `Authorization: Bearer <api key>`. All `POST` requests require an
`Idempotency-Key` header. Every error has the same shape:

```json
{"error": {"code": "insufficient_funds", "message": "...", "field": "amount"}}
```

| Method | Path | Purpose |
|---|---|---|
| POST | `/accounts` | Open an account (currency, kind) |
| GET | `/accounts/{id}` | Balance and available amount |
| GET | `/accounts/{id}/entries` | Entry history, cursor-paginated |
| POST | `/transfers` | Move money between two accounts |
| POST | `/holds` | Reserve money (authorize) |
| POST | `/holds/{id}/capture` | Move held money, fully or partially |
| POST | `/holds/{id}/void` | Release a hold |
| POST | `/refunds` | Refund all or part of a captured payment |
| POST | `/webhook-endpoints` | Register a URL for events |
| GET | `/events` | Events sent to this merchant |
| POST | `/webhook-deliveries/{id}/replay` | Re-send a failed delivery |

Merchants can only see their own data: a request for another merchant's resource returns 404.

Webhooks are delivered **at least once**. Each carries an event id for de-duplication and a
`Ledger-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, t + "." + body)>` header; receivers
should reject timestamps older than 5 minutes.

## Tech stack

Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2 (sync), Alembic, PostgreSQL 16, pytest,
Docker Compose, GitHub Actions. Planned: Hypothesis, Prometheus, k6.

SQLAlchemy is used synchronously on purpose: row locks and transactions are easier to reason
about, and FastAPI runs sync endpoints in a thread pool.

## Getting started

Requirements: Docker with Compose.

```bash
docker compose up --build                          # API on http://localhost:8000
docker compose run --rm api alembic upgrade head   # apply migrations
docker compose run --rm api pytest                 # run the tests
```

- API docs: http://localhost:8000/docs
- Health check: http://localhost:8000/health
- PostgreSQL from the host: `localhost:5433`, user, password and database `ledger`
  (local development credentials only). Tests use a separate `ledger_test` database.

## Testing

Tests run against a real PostgreSQL in Docker, never SQLite or a mocked session, because
locks, constraints and triggers are what is being tested. Planned on top of unit tests:

- **Property tests** (Hypothesis): random sequences of transfers, holds, captures and
  refunds; after every step the books balance and no account is overdrawn.
- **Concurrency tests**: many threads with their own connections on a few accounts; final
  balances are exact, with no lost updates and no deadlocks.
- **Idempotency race**: identical requests sent at the same moment create exactly one entry.
- **Webhook chaos**: a receiver that fails and times out at random still gets every event,
  and nothing is sent for rolled-back work.
- **Database rule tests**: unbalanced entries, edited postings and overdrafts written
  directly in SQL are all rejected.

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
- [ ] Accounts, journal entries, postings, zero-sum trigger
- [ ] Transfers with ordered locks and overdraft protection
- [ ] Merchants, API keys, merchant scoping, idempotency keys
- [ ] Holds, captures, voids, refunds, reversals
- [ ] Transactional outbox, webhook worker, signing, retries, replay
- [ ] Reconciliation job
- [ ] Structured logs, Prometheus metrics, load tests

Not in scope: real card processing, bank connections, currency conversion, a user interface.

## Design decisions

Decisions and their trade-offs are recorded in [`docs/decisions/`](docs/decisions/).

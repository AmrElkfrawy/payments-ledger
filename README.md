<div align="center">

# Payments Ledger

[![CI](https://github.com/AmrElkfrawy/payments-ledger/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/AmrElkfrawy/payments-ledger/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)

</div>

A double-entry payments API that stays correct under **concurrency, retries and failure**.
Merchants hold accounts, move money between them, and hear about it through signed webhooks.
The core accounting rules are enforced by PostgreSQL itself, not only by application code.

- **Double-entry ledger**: transfers, holds, partial captures, voids, refunds and reversals, with append-only history
- **Safe retries**: an `Idempotency-Key` on every write, so a repeated request never moves money twice
- **Reliable webhooks**: transactional outbox, HMAC signatures, retries with backoff, replay
- **Proof that the books balance**: a reconciliation job recomputes every balance from its postings
- **Observability**: JSON logs with request ids, Prometheus metrics

**Measured on a laptop** (4 API processes, k6 on the same machine):

| Test | Result |
|---|---|
| Steady load, 100 transfers/s, two runs | p95 of 85 ms and 129 ms, 0 failed requests |
| API killed with SIGKILL under that load | 10.66% of requests failed while it was down; 3,380 transfers committed, 3,380 events written, 0 reconciliation mismatches |

Method, limits and the deadlock that load testing uncovered: [docs/benchmarks.md](docs/benchmarks.md).

## Contents

[The problem](#the-problem) ·
[How it works](#how-it-works) ·
[Architecture](#architecture) ·
[Getting started](#getting-started) ·
[API](#api) ·
[Operations](#operations) ·
[Testing](#testing) ·
[Tech stack](#tech-stack) ·
[Project layout](#project-layout)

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
| Silent drift | A cached balance stops matching the postings and nobody notices | A reconciliation job compares every balance with the sum of its postings |

## How it works

Every money movement is a **journal entry** made of **postings** (one per account touched).
The postings of an entry always sum to zero: money is moved, never created or destroyed.

A payment of 500 with a 10 fee:

| Account | Out | In |
|---|---:|---:|
| Customer | 500 | |
| Merchant | | 490 |
| Fees | | 10 |

### Invariants

Enforced by PostgreSQL itself, so even a bug or a manual SQL fix can't break them:

1. Money is an integer of minor units. One currency per account.
2. Every journal entry sums to zero per currency (deferred constraint trigger, checked at commit).
3. Postings are append-only: `UPDATE` and `DELETE` are rejected by a trigger.
4. Accounts that may not go negative can't: `CHECK (available >= 0)`, and holds only ever lower
   what is available: `CHECK (available <= balance)`.
5. A hold changes state once (active to captured or voided), never again; it can't be deleted
   and its amount can't change (trigger).
6. Refunds of a hold never add up to more than was captured (trigger, run under the hold's row lock),
   and an entry can be reversed only once (unique index).

Guaranteed by doing everything in one transaction, and checked independently:

7. Each account's cached balance equals the sum of its postings, and its available amount equals its
   balance minus its active holds (checked by the [reconciliation job](#reconciliation)).
8. Every money movement writes its outbox event in the same transaction, so there is never money without
   its event or an event without its money (checked by the crash and chaos tests).

Each of rules 1 to 6 has a test that breaks it directly in SQL and expects PostgreSQL to refuse.

## Architecture

```mermaid
flowchart LR
    M[Merchant server] -- "REST + API key + Idempotency-Key" --> API[API<br/>FastAPI]
    API -- "one transaction:<br/>money + outbox event" --> DB[(PostgreSQL<br/>accounts, entries, postings,<br/>holds, outbox)]
    W[Webhook worker] -- "FOR UPDATE SKIP LOCKED" --> DB
    W -- "HMAC-signed POST,<br/>retries with backoff" --> R[Merchant webhook URL]
    REC[Reconciliation job] -- "balance = sum of postings?" --> DB
    P[Prometheus] -- "scrape /metrics" --> API
    P -- "scrape :9100" --> W
```

| Component | Role |
|---|---|
| API | Authenticates the merchant, validates input, runs each money operation in one transaction |
| PostgreSQL | Stores everything and enforces the invariants with constraints and triggers |
| Webhook worker | Reads undelivered outbox events, sends signed webhooks, retries with exponential backoff and jitter |
| Reconciliation job | Checks every account's balance against the sum of its postings, and that all postings sum to zero |
| Prometheus (optional) | Scrapes request rates and latency, outbox lag, webhook results and reconciliation mismatches |

There is no message broker: PostgreSQL is the queue (`FOR UPDATE SKIP LOCKED`), so an event
can never get out of sync with the money it describes.

## Getting started

Requirements: Docker with Compose.

```bash
git clone https://github.com/AmrElkfrawy/payments-ledger.git
cd payments-ledger
docker compose up --build -d                       # API on :8000, webhook worker, PostgreSQL
docker compose run --rm api alembic upgrade head   # apply migrations
```

Make a first transfer (bash):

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

| Service | Address |
|---|---|
| Interactive API docs | http://localhost:8000/docs |
| Health check | http://localhost:8000/health |
| PostgreSQL | `localhost:5433`; user, password and database are all `ledger` (local development only) |

## API

Requests are authenticated with `Authorization: Bearer <api key>`, and every `POST` needs an
`Idempotency-Key` header. Amounts are integers in minor units (`1050` = 10.50 EGP). Merchants only see
their own data: another merchant's resource returns 404.

| Area | Endpoints |
|---|---|
| Accounts | `POST /accounts`, `GET /accounts/{id}`, `GET /accounts/{id}/entries` |
| Transfers | `POST /transfers`, `POST /entries/{id}/reverse` |
| Holds | `POST /holds`, `POST /holds/{id}/capture`, `POST /holds/{id}/void` |
| Refunds | `POST /refunds` |
| Webhooks | `POST /webhook-endpoints`, `GET /events`, `POST /webhook-deliveries/{id}/replay` |

The [API reference](docs/api.md) covers errors, pagination, hold and refund rules, idempotency behaviour
and how to verify webhook signatures.

## Operations

### Reconciliation

```bash
docker compose run --rm api python -m app.reconcile     # run it nightly, e.g. from cron
```

Recomputes from the postings and compares with the cached numbers: every account's balance and available
amount, every currency's total (must be zero), and every hold's refunds (never above its capture). Each run
is stored in `reconciliation_reports`; every mismatch is logged, and the command exits with status 1, so a
scheduler can alert on it. It reads one consistent snapshot, so it can run while money is moving.

### Logs and metrics

- **Logs** are JSON, one object per line, with a request id on every line (taken from a safe
  `X-Request-Id`, or generated, and sent back in the response). Each request logs its route template,
  status, duration and merchant. Headers and bodies are never logged, so keys and secrets can't leak.
- **Metrics** (`GET /metrics`, and the worker on `:9100`): requests and latency by route and status,
  webhook attempts by result, outbox lag, the most overdue delivery, deliveries by status, and the last
  reconciliation's mismatches. `docker compose --profile monitoring up` starts a Prometheus that scrapes both.

### Load testing

```bash
docker compose --profile prod up -d api-prod       # production-like API: 4 processes, on :8001
BASE_URL=http://api-prod:8000 loadtest/run.sh      # k6 load test, then reconciliation
loadtest/crash.sh                                  # kill the API mid-load, then reconciliation
```

## Testing

```bash
docker compose run --rm api pytest                                  # all tests (about 2 minutes)
docker compose run --rm -e HYPOTHESIS_PROFILE=thorough api pytest   # what CI runs: more random cases
```

Tests run against a real PostgreSQL in Docker (a separate `ledger_test` database), never SQLite or a
mocked session, because locks, constraints and triggers are what is being tested.

| Kind | What it proves |
|---|---|
| Database rules | Unbalanced entries, edited postings, overdrafts, reopened holds and over-refunds written directly in SQL are all rejected |
| Property-based (Hypothesis) | Only balanced random entries commit. A state machine runs random operations against a separate model; the database must match it after every step |
| Concurrency | 50 threads make 1,000 random transfers between 5 accounts, and 40 threads mix 1,000 holds, captures, voids, refunds, transfers and reversals: no deadlocks, every balance correct |
| Races | 20 identical requests with one key create 1 transfer. 20 captures and voids of one hold: 1 wins. 20 refunds of 100 on a 450 capture: 4 succeed. 20 reversals of one transfer: 1 succeeds |
| Webhook chaos | The receiver fails 30% of requests and times out on 10%, with three workers running: every committed event still arrives, signed, at least once |
| Crash | Database connections are killed mid-transaction while 20 threads move money: nothing half-done survives, and every movement has its event |
| Reconciliation | Planted mismatches (a drifted balance, created money, an over-refund) are all reported |
| API | Authentication, validation and merchant isolation |

## Tech stack

Python 3.13, FastAPI, Pydantic v2, SQLAlchemy 2 (sync), Alembic, PostgreSQL 16, pytest,
Hypothesis, Docker Compose, GitHub Actions, Prometheus, k6.

SQLAlchemy is used synchronously on purpose: row locks and transactions are easier to reason
about, and FastAPI runs sync endpoints in a thread pool. That pool and the connection pool could
deadlock under load; [admission control](docs/benchmarks.md#the-deadlock-the-load-test-found)
prevents it.

## Project layout

```
app/                 FastAPI application, webhook worker (worker.py), reconciliation (reconcile.py)
migrations/          Alembic migrations (hand-written: triggers and constraints)
tests/               pytest suite, runs against real PostgreSQL
loadtest/            k6 scenarios, load and crash scripts
docs/                API reference and benchmarks
docker/              Test database init script, Prometheus config
.github/workflows/   CI
```

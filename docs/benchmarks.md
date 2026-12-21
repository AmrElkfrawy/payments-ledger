# Benchmarks

Every number here was measured on the machine below, with the commands below. Nothing is estimated.

## Machine and setup

| | |
|---|---|
| CPU | Intel Core i7-7820HQ, 4 cores / 8 threads, 2.9 GHz (a laptop) |
| Memory | 16 GB; Docker Desktop on Windows (WSL2) sees 8 CPUs and 7.7 GB |
| Database | PostgreSQL 16 in Docker, default settings except `max_connections=200` |
| API | `api-prod`: uvicorn with 4 worker processes, no reload, 10 database connections per process |
| Load generator | k6 in Docker **on the same machine**, so it competes with the API and Postgres for CPU |

Run it yourself:

```bash
docker compose up -d && docker compose --profile prod up -d api-prod
docker compose run --rm api alembic upgrade head
BASE_URL=http://api-prod:8000 loadtest/run.sh 100     # four scenarios, ~2.5 minutes, then reconciles
loadtest/crash.sh 100                                 # kills the API mid-load, then reconciles
```

Each transfer is a real `POST /transfers` with an API key and an `Idempotency-Key`: authentication, the
idempotency lock and record, row locks on both accounts, a journal entry with two postings, both balances,
and an outbox event, all in one transaction.

## Results: production-like API (4 processes)

Each scenario runs for 30 seconds. Two separate runs:

| Scenario | Load | Requests/s | p50 | p95 | p99 |
|---|---|---|---|---|---|
| steady | fixed 100 transfers/s across 20 accounts | 100.0 / 100.0 | 20 / 23 ms | 85 / 129 ms | 234 / 236 ms |
| throughput | 50 clients, no pauses | 125.8 / 150.7 | 399 / 218 ms | 815 / 1,294 ms | 1,118 / 2,194 ms |
| hot | 20 clients, all on the **same 2 accounts** | 93.0 / 90.3 | 55 / 56 ms | 836 / 878 ms | 1,076 / 1,154 ms |
| retries | 10 clients, each transfer sent twice with one key | 173.2 / 179.5 requests | 43 / 44 ms | 153 / 116 ms | 191 / 148 ms |

- Failed requests: **0.00%** in both runs.
- Every retry got the stored response back, byte for byte, with `Idempotent-Replayed: true` (k6 checks: 100%).
- Reconciliation after each run: **0 mismatches** (96 and 142 accounts).
- **Hot accounts** cost throughput: every transfer on the same two rows waits for the row lock, so the rate stays
  near 90/s and the tail grows. That's the price of strict, lock-based correctness on a single hot account.

## Results: development API (1 process)

The default `api` service (one process, with `--reload`), one run:

| Scenario | Requests/s | p50 | p95 | p99 |
|---|---|---|---|---|
| steady (asked for 100/s) | 55.8: **could not keep up**, so requests queued | 3,783 ms | 4,472 ms | 4,811 ms |
| throughput | 52.6 | 909 ms | 1,422 ms | 1,792 ms |
| hot | 65.3 | 102 ms | 845 ms | 975 ms |
| retries | 68.5 requests | 125 ms | 285 ms | 362 ms |

Failed requests: 0.00%.

### Where the time goes

Measured on one transfer at a time, inside the API container:

- **12 SQL statements** per transfer. One round trip to Postgres takes **0.35 ms**, so the database work is about 4 ms.
- About **19.5 ms of CPU** per transfer (API and test client together).
- Under load the API container used **142% CPU** while Postgres used **27%**.

So a single process is **CPU-bound in Python**, not waiting on the database, and the GIL caps it around 55–65
transfers/s. In a profile, the biggest share is SQLAlchemy's ORM unit of work (about 10 flushes per transfer).
Running 4 processes roughly doubled to tripled throughput on this machine (k6 itself takes CPU too). Writing the
hot path with SQLAlchemy Core instead of ORM objects is the next optimization; it has not been done or measured.

## The deadlock the load test found

The first load test, before any fix, on the development API:

| | steady | throughput, hot, retries |
|---|---|---|
| Requests completed | 153 | **0** |
| p95 | 30,773 ms | |
| Failed | 6.57% | |

The API logs showed 167 `QueuePool limit of size 5 overflow 10 reached, connection timed out, timeout 30.00`.

FastAPI runs a request's sync steps (authentication, the endpoint, cleanup) as separate hops on a thread pool of
40, and a request keeps its database connection between hops. Under load, all 40 threads were waiting for a
connection, while all 15 connections were held by requests waiting for a thread. Nothing moved until the 30-second
pool timeout fired, and new requests filled both pools again.

**Fix: admission control** (`app/admission.py`). At most `DB_POOL_SIZE` requests are inside the app at once; the
rest wait in the event loop, where waiting costs almost nothing. The pool is fixed at that size, with no overflow.
An admitted request always gets a connection and never needs more threads than exist. The same test afterwards:
0 failed requests (development API table above).

## Crash test

`loadtest/crash.sh`: steady load at 100 transfers/s on `api-prod` for 40 seconds. After 20 seconds the API is
killed with SIGKILL (no graceful shutdown), then started again 3 seconds later.

| | |
|---|---|
| Requests | 3,763 |
| Failed (while the API was down or restarting) | 10.66% |
| Reconciliation afterwards | **0 mismatches** (119 accounts) |
| Transfers committed / `transfer.created` events / idempotency keys | 3,380 / 3,380 / 3,380 |

A transfer that was cut off left nothing behind: no half entry, no balance without its postings, no event without
its money. The client saw an error for it, and retrying with the same `Idempotency-Key` is safe whether or not it
had committed.

The test suite has an automated version (`tests/test_reconciliation.py`): 20 threads make 600 transfers and
hold-plus-capture operations while another thread kills their database connections at random. A typical run had
about 410 committed and 190 killed; reconciliation found 0 mismatches every time.

## Not measured

- Throughput beyond this laptop, on separate machines, or with a tuned Postgres.
- Webhook delivery throughput (the worker was running, but no webhook endpoints were registered during these runs).
- Long runs (hours) and memory growth.

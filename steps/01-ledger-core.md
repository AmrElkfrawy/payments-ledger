# Step 1: Ledger core

Pull request: `feat/ledger-core` → `main`

The skeleton already on `main` (Docker Compose, FastAPI, Alembic, CI, shared error format) gets the
first real feature: the tables that record money, and a database rule that makes an unbalanced
entry impossible to commit.

## What was added

| Area | Files |
|---|---|
| Tables | [`app/models.py`](../app/models.py): `merchants`, `accounts`, `journal_entries`, `postings` |
| Migration | [`migrations/versions/d191b473a6ae_ledger_core_tables.py`](../migrations/versions/d191b473a6ae_ledger_core_tables.py): tables from Alembic autogenerate, zero-sum trigger written by hand |
| Alembic | [`migrations/env.py`](../migrations/env.py) now points at the models, so `alembic revision --autogenerate` works |
| Money types | [`app/money.py`](../app/money.py): `Amount` and `Currency` for the API |
| Tests | [`tests/`](../tests/): rule tests, a property test, money type tests, a model/migration drift test |
| Docs | [`README.md`](../README.md) |

## New logic

### 1. Sign convention: positive means money into the account

Each posting is one signed integer. `+490` on the merchant account means 490 came in; `-500` on the
external account means 500 left it. So every account's balance is simply `SUM(amount)` of its
postings, with no per-account-type sign flipping.

A payment of 500 with a fee of 10:

| Account | amount |
|---|---:|
| external | -500 |
| merchant | +490 |
| fees | +10 |
| **sum** | **0** |

The `external` account stands for the world outside the ledger (banks, card networks). It is the
one account allowed to go negative: its balance is the money that came in from outside.

### 2. Every entry sums to zero, checked by PostgreSQL at commit

[Migration, lines 66–96](../migrations/versions/d191b473a6ae_ledger_core_tables.py#L66-L96)

- A **constraint trigger** on `postings` runs `check_entry_balanced()`, which looks for any currency
  in the entry whose postings don't sum to zero, and raises `check_violation` if it finds one.
- It is `DEFERRABLE INITIALLY DEFERRED` ([line 94](../migrations/versions/d191b473a6ae_ledger_core_tables.py#L94)):
  it runs at `COMMIT`, after all postings of the entry exist. Checked on each insert, it would fail
  on the first posting of every entry, because a single line can never sum to zero.
- It checks `IN (OLD.entry_id, NEW.entry_id)` ([line 78](../migrations/versions/d191b473a6ae_ledger_core_tables.py#L78)),
  so it covers `INSERT` (only `NEW`), `DELETE` (only `OLD`) and `UPDATE` (both: moving a posting from
  one entry to another unbalances both).
- Balance is checked **per currency**: `+100 EGP` and `-100 USD` sum to zero in total but are rejected.

Autogenerate cannot see triggers, which is why this part of the migration is hand-written.

### 3. A posting cannot use a different currency than its account

[`app/models.py`, lines 35 and 71](../app/models.py#L71)

`accounts` has a unique key on `(id, currency)`, and `postings` has a foreign key on
`(account_id, currency)` pointing to it. A USD posting on an EGP account refers to a row that does not
exist, so PostgreSQL rejects it immediately, at the `INSERT`.

`CHECK (amount <> 0)` ([line 72](../app/models.py#L72)) rejects postings that move nothing.

### 4. Amounts are strict integers at the API boundary

[`app/money.py`, line 11](../app/money.py#L11)

`Amount` is a `StrictInt` between 1 and the `BIGINT` maximum. Without `strict`, Pydantic turns `10.0`
or `"10"` into `10`. And PostgreSQL silently **rounds** `10.5` to `11` when it is written to a `BIGINT`
column, so the API type is the only place a fractional amount can be stopped.

### 5. Constraint names are predictable

[`app/models.py`, line 14](../app/models.py#L14)

A naming convention gives every constraint a stable name (`fk_postings_account_id_accounts`,
`ck_postings_amount_not_zero`), so migrations, tests and error messages can refer to them.

## Tests

Every test runs against real PostgreSQL in Docker, and commits for real, so the deferred trigger runs.

| Test | What it tries |
|---|---|
| [`test_ledger_rules.py`](../tests/test_ledger_rules.py) | 9 raw-SQL attacks: unbalanced entry, balanced across currencies only, adding a posting to a committed entry, changing an amount, moving a posting to another entry, deleting a posting, wrong currency, zero amount, plus one balanced entry that must commit |
| [`test_ledger_properties.py`](../tests/test_ledger_properties.py) | Hypothesis generates random entries, half of them deliberately unbalanced. Each balanced one must commit, each unbalanced one must be rejected, and afterwards every entry and every currency sums to zero |
| [`test_money.py`](../tests/test_money.py) | `Amount` rejects `10.5`, `10.0`, `"10"`, `0`, negatives, `true` and values above `BIGINT` |
| [`test_migrations.py`](../tests/test_migrations.py) | Fails if a model changes without a matching migration |

Two Hypothesis profiles ([`tests/conftest.py`, line 18](../tests/conftest.py#L18)):

```bash
docker compose run --rm api pytest                                  # quick, for daily work
docker compose run --rm -e HYPOTHESIS_PROFILE=thorough api pytest   # what CI runs
```

Measured locally (Docker Desktop on Windows): the thorough profile generated 10,397 random entries in
one run, in 132 s. The quick profile takes about 10 s. Hypothesis picks sizes at random, so the count
varies slightly between runs.

## Known gaps (on purpose, for the next steps)

- Postings can still be edited, as long as the entry stays balanced (for example, swapping two
  amounts). Append-only postings come with transfers.
- Nothing updates `accounts.balance` and `accounts.available` yet, and there is no overdraft rule.
- No API endpoints for the ledger yet.

## What's next

**Step 2: transfers** (`feat/transfers`)

- `POST /transfers`: move money between two accounts in one transaction.
- Lock both accounts with `SELECT ... FOR UPDATE` in ascending id order, so two opposite transfers
  can't deadlock; check the available amount only after the lock is held.
- Overdraft rule in the database: `CHECK (allow_negative OR available >= 0)`.
- Append-only postings: a trigger rejects `UPDATE` and `DELETE`; corrections become reversal entries.
- Concurrency test: 50 threads on 5 accounts, final balances exact, no deadlocks.
- Decision record [0001](../docs/decisions/) for the sign convention.

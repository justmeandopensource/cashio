# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Cashio is a full-stack personal finance management application. It is a monorepo with a Python/FastAPI backend, a React/TypeScript frontend, and PostgreSQL as the database.

## Development Commands

### Primary CLI: `cashio-stack`

All service management goes through the `./cashio-stack` script at the repo root.

```bash
# Local development (hot-reload, recommended)
./cashio-stack start-local             # Start backend + frontend with HMR
./cashio-stack start-local-backend    # FastAPI dev server only (localhost:8000)
./cashio-stack start-local-frontend   # Vite dev server only (localhost:5173)

# Dockerized services
./cashio-stack build [db|backend|frontend|all]
./cashio-stack start [service]
./cashio-stack stop [service]
./cashio-stack restart [service]
./cashio-stack down [service]
./cashio-stack logs [service]
./cashio-stack status

# Database migrations (Alembic, with the repo's .env loaded)
./cashio-stack alembic current
./cashio-stack alembic revision --autogenerate --rev-id NNNN -m "add recurring payments"
```

### Frontend (`frontend/`)

```bash
npm run dev       # Vite dev server
npm run build     # Production bundle
npm run lint      # ESLint
npm run preview   # Preview production build
```

### Backend (`backend/`)

```bash
python -m app.main                      # Upgrade the database schema, then start FastAPI with auto-reload
python -m app.database.migrate          # Only upgrade the schema (what app.main does first)
python -m app.database.migrate --check  # Say what an upgrade would do; read-only; exit 1 if it would be refused
```

These need the database settings in the environment or in `backend/.env`; the repo's `.env` is at the root, which is why Alembic itself is run through `./cashio-stack alembic`. See "Migrations" below.

### Tests

```bash
./run-tests                                        # whole backend suite (about 30 s)
./run-tests tests/test_transfers.py                # one file
./run-tests -k "fee and put"                       # by name
./run-tests tests/test_known_bugs.py --runxfail    # show what each known bug does today
./run-tests --cov=app                              # with coverage
CASHIO_TEST_KEEP_PG=1 ./run-tests -x               # leave the test database up; prints the psql command
```

`./run-tests` runs pytest from `backend/` with `backend/.venv` and starts its own throwaway Postgres 18. It needs `initdb` and `pg_ctl`, which the Nix dev shell provides. `nix develop --command ./run-tests` does not work (the shell hook ends in `exec zsh`); outside the dev shell use:

```bash
CASHIO_TEST_PG_BIN="$(nix build --no-link --print-out-paths 'nixpkgs#postgresql_18^out')/bin" \
LD_LIBRARY_PATH="$(nix build --no-link --print-out-paths nixpkgs#stdenv.cc.cc.lib)/lib" \
./run-tests
```

See "Testing" below for the rules.

### Versioning

```bash
./release 1.2.3   # Updates VERSION, package.json, version.ts, version.py; creates git tag
```

## Architecture

### Backend (FastAPI, layered)

```
backend/app/
├── main.py          # App init, CORS, router registration
├── routers/         # HTTP handlers (thin layer, delegate to services)
├── services/        # Business logic
├── repositories/    # Data access (CRUD via SQLAlchemy)
├── models/          # SQLAlchemy ORM entities
├── schemas/         # Pydantic request/response models
├── security/        # JWT authentication
├── database/        # DB connection, session via get_db() dependency; unit_of_work.py, idempotency.py, dry_run.py, audit.py; migrate.py runs the migrations
└── utils/
backend/migrations/  # Alembic: env.py, versions/NNNN_*.py, the two legacy schema signatures
backend/alembic.ini
```

**One transaction per request** (`database/unit_of_work.py`, `repositories/locks.py`):
- `unit_of_work` is an app-wide dependency (`main.py`). After the endpoint has returned and its response has been built, but before the response is sent, it commits a write and rolls back a read or a dry run; any exception rolls everything back. So an error answer means nothing was changed. It must keep `scope="function"`: with the default scope the commit would run after the response was sent (`test_a_failed_commit_is_never_reported_as_success` pins this).
- Repositories and routers do not commit or roll back. Use `flush_and_expire(db)` where you need ids or fresh rows, or `db.flush()`. The session has `autoflush=False`, so flush before querying for something you just wrote. To turn an `IntegrityError` into a 400, flush inside the `try`.
- Exceptions that keep their own commit or rollback: `verify_api_token` (saves `last_used_at` before the request runs, so the token row is not locked for its duration), the integrity report's snapshot, restore and migrations. The nightly NAV job is not a request, so it commits itself in `_persist`; so must any new job. `test_only_the_listed_code_ends_a_transaction` fails on any other `commit` or `rollback` in `repositories`, `routers` or `security`.
- A write that changes a balance, units or a quantity first locks every row it will change with `lock_counters` (and `lock_transactions`, `lock_transfer_legs`, `lock_mf_transactions` or `lock_asset_transactions` for a record it edits or deletes), before its first write and before reading any value it depends on. The helpers reload the rows. Order: mf_transactions, asset_transactions, transactions, accounts, mutual_funds, physical_assets; ascending id within a table. Going back in that order, or locking after a change, raises `RuntimeError`.
- `book_on_account`, `update_account_balance`, `apply_fund_change` and `update_asset_quantities_and_costs` call `require_locked`, so a write path that forgets a lock fails the first test that uses it. Do the same in new code that changes a counter.
- A record missing from the lock result was deleted by another request meanwhile: answer 404. Waiting longer than `DB_LOCK_TIMEOUT_MS` (default 5000) or a deadlock gives 503 with `Retry-After: 1` and "Nothing was changed; try again."
- Do not wrap an endpoint in `except Exception`: it hides those answers behind a 500.

**Idempotency keys** (`database/idempotency.py`, table `idempotency_keys`): a client that puts `Idempotency-Key: <random text>` on a POST, PUT, PATCH or DELETE can send the same request again without writing twice.
- The first request stores its status, body and content type in the same transaction as its change. A repeat within 24 hours (`KEY_LIFETIME`) gets that answer with `Idempotency-Replayed: true` and writes nothing. That includes a delete: 200 again, not 404.
- A key belongs to one user and one request: method, path, query and body bytes are hashed. Another request with the same key gets 422; a key that is empty, has spaces or is over 255 characters gets 400.
- Two at once with one key: the second waits for the first, then replays, or runs if the first failed. Waiting longer than `DB_LOCK_TIMEOUT_MS` gives the usual 503.
- Error answers are not stored, because an error means nothing was changed; the same key can be sent again.
- Build a router that has writes with `idempotent_router(...)`, which sets both halves: the `claim` dependency (after the login check, before any row lock) and `IdempotentRoute` (hashes the body, stores the answer). `test_which_writes_take_a_key` fails on a write that is on neither such a router nor the exceptions list.
- Not covered, the key is ignored: `user_router`, `system_router` (login, tokens, backup, restore) and `bulk_fetch_nav` (`NOT_KEYED`; it saves nothing).
- Expired keys are deleted by the next keyed write; there is no job. The web UI sends no keys.

**Dry runs** (`database/dry_run.py`): `/dry-run` in front of a write's path, for example `POST /dry-run/ledger/1/transaction/expense`, runs the same endpoint with the same checks and then rolls it back.
- A refusal has the real write's status and message. Otherwise the answer is always 200: `{dry_run: true, result: <the write's own answer>, accounts, mutual_funds, physical_assets}`. The three lists hold only rows with a changed figure: the id, `name`, `ledger_id`, `currency_symbol` and `{before, after}` for each figure (`_REPORTED`; `null` where the row does not exist), read from the request's own `audit_log` rows. NAV and price changes are not reported.
- The ids of new rows in `result` are not reserved; the real write gets others.
- It is a path and not a `?dry_run=true` parameter because a server without the feature ignores an unknown parameter and would save the write. An unknown path gives 404.
- It works on every route that takes an idempotency key (`IdempotentRoute.saves`). Reads and the routes listed there as not covered get 400 "This request has no dry run. Nothing was changed.". A key sent with a dry run is ignored and stays unused.
- `DryRunMiddleware` takes the prefix off and marks the request, `IdempotentRoute` replaces the answer with `outcome`, `unit_of_work` rolls back. Late constraints are checked before the answer. Anything a write does outside the database would still happen in a dry run, so do not add such effects to a write.

**List options** (`tests/test_list_options.py`), for API clients; the web UI sends none of them and its answers must not change:

- `GET /ledger/{id}/transactions?include=splits` adds `splits` to each split row (a transfer's fee too), the same lines as `.../transaction/{id}/splits`. The field is on `LedgerTransaction` only: on `Transaction`, every endpoint that returns the ORM row would load its splits.
- `GET /ledger/{id}/mutual-funds?with_xirr=false` leaves `xirr_percentage` and `holding_period_days` null and reads no fund transactions.
- `GET /ledger/{id}/mutual-fund/{fund_id}/transactions?limit=&offset=`: newest first, then by id; everything without a limit. The answer has no total: ask for one more than you show to know if there are more.
- `GET /ledger/{id}/mf-transaction/{id}` is one fund transaction.

**Name lookup** (`GET /resolve?kind=&q=&ledger_id=`, `repositories/resolve_crud.py`): the record a person means by a name, for API clients. The web UI does not use it.
- Kinds: `account`, `fund`, `store`, `location` (these need `ledger_id`), `category`, `tag`.
- The first rule that finds anything decides: the id if the text is only digits (never a part of a name, so a wrong id cannot become another record); the whole name, ignoring case, spacing and punctuation; a part of the name; every word starting a word of the name or its context (owner and plan, or a category's group and type), with at least one in the name.
- `match` is set only when exactly one record is found. Otherwise `candidates` lists them (at most 20, `total` has the number), or with `found_by: "similar"` the closest names. Never use a similar name without asking. For a store or location that has several spellings, the match is the exact one, else the most used.
- Always 200, also when nothing is found. A new kind of record that people name needs an entry in `_entries`.

**Audit log** (table `audit_log`, trigger function `cashio_audit` in revision `0006`, `database/audit.py`, `routers/audit_router.py`): one row for every row inserted, updated or deleted, written by the database in the same transaction as the change. So a refused or failed request leaves no entry, and nothing changes without one: bulk deletes, cascades, migrations and SQL typed by hand included. Application code never writes to it.
- An insert keeps the whole new row in `after`, a delete the whole old row in `before`, an update only the changed columns on both sides.
- `request_id`, `actor` (`web`, `api_token`, or `anonymous` for a sign-up), `user_id`, `api_token_id`, `ledger_id` (from the path) and `operation` (method and route) describe the request. `unit_of_work` and the login check hand them to the trigger as transaction-local settings (`cashio.request_id` and so on), for writes only. They are NULL for a change made outside the API.
- Not audited: `refresh_tokens`, `idempotency_keys`. `users.hashed_password` and `api_tokens.token_hash` are stored as `[redacted]`. An update of only `last_used_at` on a token, or only `latest_nav`, `last_nav_update`, `current_value` and `updated_at` on a fund, leaves no entry, so NAV updates (nightly or manual) are not in the log.
- `GET /audit` lists the caller's own requests, newest first, one entry per request with the ids it changed; filters `ledger_id`, `table`, `row_id`, `before_id`, `limit`. `GET /audit/{request_id}` gives every row with its values before and after. Login or API token. Changes made outside the API are only visible in the table itself.
- There is no undo endpoint: putting old values back would wipe later changes to the same balance. Undo with the normal delete or edit, using the ids and values from the log.
- Nothing is deleted from it. It grows by about 2 to 3 MB a year at five writes a day.
- A new table needs its trigger in the revision that adds it, and a new column that holds a secret must be in the trigger's second argument (drop and create the trigger). `test_every_table_is_audited_or_listed_here` fails otherwise. A revision that changes the function carries its own full copy.

The feature domains are: `user`, `ledger`, `account`, `transaction`, `category`, `tag`, `physical_assets`, `mutual_funds`, `budget`, `insights`, `net_worth`, `fund_flow`, `search`, `report`, `resolve`, `integrity`, `audit`, `system`. Each domain has a router and a schema module; its logic lives in a repository module, a service module, or both.

**Transfers with a fee** (`repositories/transaction_crud.py`):
- Storage: the source leg has `debit = amount + fee` and `is_split = true`, with two splits: "Transfer amount" (no category) and "Transfer fee" (the fee's expense category). The destination leg is credited the amount (same ledger) or `destination_amount` (cross-ledger).
- The transfer POST returns `transfer_id`, `source_transaction_id` and `destination_transaction_id` next to its message.
- `get_transfer_fee_parts` is the one reader of that shape. The transfer GET returns its result as `transfer_amount`, `fee_amount`, `fee_category_id` and `fee_category_name`.
- `TransferUpdate.source_amount` excludes the fee. If the transfer has a fee and the PUT leaves `fee_amount` out, it is refused with 400 before anything is written. Older API clients sent the fee-inclusive debit as `source_amount` with no fee, which dropped the fee and over-credited the destination. An explicit `null` or `0` removes the fee.
- Transfer amounts are quantised to 2 decimals with `_money` before any arithmetic, so the debit always equals the sum of its splits.

**Income and expense** (`repositories/entries.py`): the one definition for anything that adds up money. An entry is a transaction, or each split row of a split one. The category's type decides the side and refunds are netted: expense is debit minus credit over expense categories, income is credit minus debit over income categories. Entries without a category count as neither, which is what leaves out transfers, fund trades and asset trades while keeping their fees and charges. `date` is the user's local wall-clock time, so group by it as stored, without a timezone conversion.
- `GET /ledger/{id}/report` (`report_crud.py`; login or API token) filters and groups entries by up to two of year, month, category, parent category, store, location, tag, account and owner. Store and location match exactly unless `match=contains`, never case-sensitive. `totals` count each entry once, also when grouping by tag puts it in two rows. `uncategorised_entries` says how many ordinary rows were left out for lack of a category. An unknown parameter is a 422, so a misspelt filter cannot return a total of everything.
- Budgets, the account insights and every income or expense chart are built on it too, so they agree with the report (`test_one_spend.py`). New code uses `entries()`, never its own sum over `transactions` and `transaction_splits`.
- Net amounts can be zero or negative. Lists that feed a chart (stores, locations, categories) leave those rows out but keep them in the total; the calendar lists negative days, and a budget's `actual_spend` can be negative. Store and location insights list the ten largest, with the total and percentages of all of them. A transaction with two selected tags is in both tag rows, but once in the total.
- Named periods come from `insights/periods.py` and start at midnight.

**Split transactions** (`repositories/transaction_crud.py`): account balances come from the parent's `credit`/`debit`, but insights and reports read the split rows when `is_split` is true. So a split's credits and debits must each add up to the parent's.
- Income/expense create (`create_income_or_expense`) calls `_check_create_final_state` before writing anything: the same rule as update below (exactly one side > 0, a split row needs splits that add up on both sides, splits on a non-split row get 400; `splits: []` or null with `is_split: false` is fine), all compared after `_money`. The shared pieces are `_refuse_bad_amounts` and `_refuse_bad_split_sums`.
- Low-level `create_transaction` (also used by transfers and asset trades) rounds credit, debit and split amounts with `_money` before booking the balance, and checks both split sums when splits are passed. It does not require splits on a split row, because a transfer with a fee adds its split rows itself.
- `update_transaction` calls `_check_update_final_state` before writing anything, including the balance reversal. It checks the row as it will be after the update: incoming fields over the stored ones, incoming splits or else the stored ones.
  - Exactly one of `credit`/`debit` must be > 0.
  - A split row needs at least one split, and the split credit and debit sums must equal the parent's on both sides, compared after `_money`. Otherwise it returns 400.
  - Splits sent for a row that stays non-split get a 400. Sending `is_split: false` deletes the stored split rows.
  - Requests that touch none of `credit`, `debit`, `is_split` or `splits` skip the split check, so notes, tag and account edits keep working.
  - `TransactionUpdate` and `TransactionSplitUpdate` reject negative amounts, and credit and debit both set, with 422. An explicit `null` on a NOT NULL field means leave it unchanged.

**Generic transaction endpoints are for income and expense rows only** (`PUT`/`DELETE`/`GET /ledger/{ledger_id}/transaction/{id}` and `GET .../splits`):
- The transaction must belong to an account in the path ledger, and the ledger to the caller. Otherwise 404 `Transaction not found in this ledger`, whether the row is missing, in another ledger or another user's (`get_transaction_in_ledger`).
- `update_transaction` refuses transfer, mutual-fund and physical-asset legs with 400, whatever the body: editing one leg alone would leave the other leg, the fee splits or the fund/asset record out of step. The message names the endpoint to use (`PUT /ledger/{ledger_id}/transfer/{transfer_id}`, `PATCH`/`DELETE .../mf-transaction/{id}` or `.../asset-transaction/{id}`).
- `delete_transaction` refuses mutual-fund and physical-asset legs with 400; transfer legs are deleted together.
- A new `account_id` must be an account in the same ledger (400 otherwise; move money between ledgers with a transfer). `is_asset_transaction` cannot be changed (400); sending the stored value is ignored.
- `POST /ledger/{ledger_id}/transaction/income` and `/expense` go through `create_income_or_expense`: the ledger must be the caller's (404 `Ledger not found`), the `account_id` must be an account in that ledger (400, one message for missing, other-ledger and other-user accounts), and `is_transfer`, `transfer_id`, `transfer_type` and `is_asset_transaction` must be false/null (400; omitting them is fine). Only the transfer and asset code may set those flags, through the low-level `create_transaction`, which no endpoint calls directly.
- Categories (`_refuse_bad_categories`): on income/expense create and update, every non-null `category_id`, on the row or a split, must be one of the ledger owner's categories and not a group (400; one message for missing and other-user ids, so ownership doesn't leak). There is deliberately no income/expense type rule: refunds are booked as income against the expense category, and the insights net them against that category's spend. Null is not checked. On update only ids not already on the row or its stored splits are checked, because the web edit form resends the category and every split on each save. Transfer fees (`_validate_fee_category`), MF charges and budgets have their own checks; each also requires the user's own, non-group expense category.
- `GET /ledger/{ledger_id}/account/{account_id}/transactions` returns 404 `Account not found` unless the account is in the path ledger (`account_crud.get_account_in_ledger`); an in-ledger account with no rows is 200 with an empty page.
- Mutual funds: a fund's `amc_id` must be an AMC in the fund's ledger on create and on update when it changes (`_refuse_foreign_amc`, 400). MF buy/sell refuse `linked_transaction_id` and `target_fund_id` (400): only `POST .../mf-transaction/switch` sets them, after checking both funds. `delete_mf_transaction` follows a link only within the same ledger.
- MF and asset trades move an account's balance through `book_on_account(account, credit, debit, reverse)` in `transaction_crud.py`, which applies the sign for the account's type (asset: a credit raises it; liability: a debit raises what is owed). Never write `account.balance +=` in new code. MF buy and sell round the amount and the charges with `_money` first, so the cash leg, splits, balance, record and fund counters agree; an amount that rounds to 0 is refused (400).
- Fund counters change only through `apply_fund_change(fund, units_change, cost_change)` in `mutual_fund_crud.py`. The average cost is always `total_invested_cash / total_units` (0 with no units), never worked out from the stored, rounded average. `round_trade` rounds units to 3 decimals and the amount to 2 before anything is booked, and refuses either rounding to 0 (400); `create_mf_switch` runs it on both sides, then locks both funds and writes and links both rows. The cost of units sold or switched out is their share of `total_invested_cash`, rounded to the 2 decimals the record stores, and the fund moves by that same figure, so deleting the record restores the fund exactly. Taking every unit out leaves 0 invested. Switched-in units arrive at the switch amount, not at the source's cost.
- A refused delete of an MF record (a switch whose incoming units were since sold) changes neither fund. Deleting a switch puts each fund's NAV back to its latest remaining record, but only when the current `latest_nav` and `last_nav_update` came from that switch; a price set later is kept. Known gap: `external_cash_invested` is not restored exactly by sell-then-delete after a switch-out (`tests/test_known_bugs.py`).
- Deleting a buy or switch-in whose cost a later sale or switch-out used is refused (400, `_check_cost_after_taking_units_back`): it would leave a negative cost, or a cost with no units. The later records go first. Up to 0.05 of rounding from older records is cleared instead.
- An MF sell's charges must be less than its amount (400), so its cash leg is always a credit. A fund with any record cannot be deleted, even at 0 units (400 with the count).
- Asset trades round once in `_round_trade` (quantity to 6 decimals, total to 2) and refuse 0 (400). `delete_asset_transaction` recounts the asset from its remaining trades in date order, or in entry order when a sale is dated before its buy; it refuses (400) when more would be sold than was held.
- `PUT .../mutual-funds/bulk-update-nav` is all or none: a bad date, a NAV that rounds to 0, a repeated or unknown fund gives 400 naming the fund. The nightly job checks each price first and counts an unusable one as failed, so it does not stop the others.
- Tags are written only through `_set_tags` in `transaction_crud.py`. Names are trimmed, 1 to 50 characters (422 otherwise); two requests adding the same new tag share one row.
- All checks run before any write. The `Transaction` response schema turns the UUID `transfer_id` into a string.

**Integrity report** (`GET /ledger/{ledger_id}/integrity`, `services/integrity_service.py`, `schemas/integrity_schema.py`): recomputes the stored counters from the rows they summarise and checks the structural invariants above. Browser login or API token; scoped with `get_validated_ledger`.
- Read-only: `begin_snapshot` ends the request session's transaction and starts a `REPEATABLE READ READ ONLY` one, and the report rolls back at the end. All queries see one snapshot, so the report is consistent with itself, and nothing can be written. Never commit inside the report. Every money write is one transaction, so a report never sees one half-done.
- Account balances: asset accounts `balance = Σ credit − Σ debit`, liability accounts `Σ debit − Σ credit`; `net_balance = opening_balance + balance`. Before v26.5.2 MF trades booked every account with asset-account signs, so on a liability account each such leg left the balance off by 2 × (credit − debit). When that explains the whole difference the code is `account_balance_liability_sign`; otherwise `account_balance_mismatch` with `liability_sign_effect` and `unexplained` in `details`. (v26.5.2 also dropped the `leg_on_liability_account` warning: such legs are now booked and deleted correctly.)
- Fund counters are checked against order-independent sums over the fund's rows, not a replay (writes apply in insertion order, and trades from before v26.5.3 moved the counters by 4-decimal figures while rows keep 2): `total_units` = units bought and switched in − units sold and switched out (exact); `total_invested_cash` = buys + switch-in cost basis − cost basis sold; `total_realized_gain` = Σ row `realized_gain` (both with a tolerance of 0.05 + 0.01 per sell/switch row). Average cost, current value and per-row amounts are warnings.
- Physical assets: `total_quantity` = bought − sold (exact); average cost (a replay in date order; see `delete_asset_transaction`) and current value are warnings.
- Structural: transfer pairs (two legs, one source debit and one destination credit, same owner, same-ledger destination = source debit − fee), split sums (both sides; MF legs compare the net, because an MF sell with charges stores a net credit with a gross credit split and a charge debit split), MF/asset flags with no record, cash legs vs their record (including the legacy separate charge leg), switch links, links into other ledgers, and categories or tags of another user.
- Severity: an error is wrong money or counters, a row the API can no longer edit or delete, or a link to another user's or ledger's data. A warning is a derived or path-dependent difference or a legacy quirk (for example transfer legs with different notes or a record dated away from its cash leg). `ok` is true when there are no errors. Findings are sorted errors first and capped at 500 (`summary.truncated`); `summary.by_code` always has the full counts.
- Shapes the schema refuses since revision `0004` are not checked again: a row with no amount, both amounts or a negative one, disagreeing transfer, MF and asset flags, two legs of the same type on one transfer, negative or two-sided splits, zero units or quantity, negative fund units or asset quantity. `test_constraints.py` covers those.
- Any new write path or stored counter needs a matching check here, and any new tolerated shape needs its exception documented here.

### Migrations (Alembic)

The schema is built and changed only by Alembic revisions in `backend/migrations/versions/`. Nothing calls `create_all` any more. `backend/app/database/migrate.py` is the one entry point:

- **`upgrade_database()`** brings a database to this code's head revision. It runs:
  - in `python -m app.main`, before uvicorn starts. On failure the process logs `database_upgrade_refused` or `database_upgrade_failed` and exits 1, so the container restart-loops visibly and never serves a schema it does not match;
  - in the UI restore, on the scratch copy, before the swap;
  - in the tests (`tests/support/db.py:create_schema`).
- **`check_at_head()`** runs in the app's lifespan. It only checks and raises if the database is not at head. It does not upgrade, because uvicorn runs with `reload=True` and an upgrade there would apply a half-written revision on every save. Starting the app with a bare `uvicorn app.main:app` therefore needs an already upgraded database.
- **What `upgrade_database()` does** (under a session advisory lock, so two backends starting together are serialised):
  - database at a known revision: `alembic upgrade head`;
  - at a revision this code does not have: refused ("made by a newer Cashio"). An older image cannot run on a newer schema;
  - no tables: the migrations build everything;
  - tables but no `alembic_version` (any database from before 26.5.0): its schema is compared with two frozen signatures in `backend/migrations/`. An exact match is adopted, anything else is refused with the list of differences and nothing is changed.
    - `legacy_baseline.json`: the production schema at 26.4.0. Revision `0001` builds exactly this, so the database is stamped `0001` without running anything.
    - `legacy_create_all_26.4.0.json`: a database built by 26.4.0's `create_all` (other installs of the public repo, dev databases). It is first converged to the `0001` shape by `_CONVERGE_CREATE_ALL` in `migrate.py` (defaults, nullability, comments, two CHECKs, `amcs.updated_at` to timestamptz, `ledgers.nav_service_type` from enum to varchar, one index dropped; no value is changed or lost), then stamped. Only the column order inside six tables stays different; nothing depends on it.
  - Adoption, stamp and every pending revision run in one transaction: all or nothing.
- **`schema_facts(conn)`** reads the public schema from the PostgreSQL catalogs (tables, columns, defaults, comments, constraints, indexes, enums, sequences, functions, triggers); `diff_facts` compares two results. The signatures above are its output, and the tests use it to compare schemas.
- **Revision `0001` reproduces production as it was**, not a clean design: 16 nullable timestamp columns the models declare NOT NULL, no index on `asset_transactions.financial_transaction_id`, and an unused enum type `nav_service_type`. The models were corrected wherever production was right (server defaults, the two CHECKs, comments, `amcs.updated_at` timestamptz, `nav_service_type` as `String(10)`).
- **Revision `0002` (Cashio 26.5.1) removes those three differences**, so the models and the schema now match exactly: the 16 columns are NOT NULL, the index exists, the enum type is gone. A NULL timestamp in an older database or backup is filled from the row's own date (its transaction date, or its other timestamp), otherwise with the time of the upgrade. Only `amcs.updated_at` has a server default: a hand-written INSERT must name the others.
- **Revision `0003` (Cashio 26.5.3) changes data only**: it sets `average_cost_per_unit` to `total_invested_cash / total_units` on funds that hold units and have invested cash, because older versions let it drift. No other column changes, and the schema is the same as at `0002`.
- **Revision `0004` (Cashio 26.7.0) makes the database refuse malformed money rows**, and changes no row. Eight CHECKs: `transactions_one_side_check`, `transactions_transfer_fields_check`, `transactions_one_kind_check`, `transaction_splits_amounts_check`, `mf_transactions_units_check`, `asset_transactions_quantity_check`, `mutual_funds_total_units_check`, `physical_assets_total_quantity_check`; and the unique index `uq_transactions_transfer_leg` (one source and one destination leg per transfer).
  - It first looks for rows that break a rule and stops with their ids (`SETUP.md`, "Rows the upgrade refuses").
  - These are a safety net: a write must still refuse bad input itself with a clear 400, because a violation that reaches the database is only a generic 409.
  - Two shapes are allowed on purpose: a split of 0/0 (0.004 is accepted and rounds to nothing), and a negative `total_invested_cash` (an integrity error, not a constraint).
- **Revision `0005` (Cashio 26.8.0) adds one table**, `idempotency_keys`.
- **Revision `0006` (Cashio 26.9.0) adds the audit log**: the table `audit_log`, the function `cashio_audit` and a trigger of that name on 16 tables. The function and triggers exist only in the migrations, not in the models.
- **Naming convention** (`database/connection.py`): primary keys, foreign keys and unnamed unique constraints get PostgreSQL's own default names (`<table>_pkey`, `<table>_<column>_fkey`, `<table>_<column>_key`), which is what every existing database has. CHECK constraints have no convention: name each one explicitly.

**Rules for schema changes**
- Every change to `models/model.py` ships with a revision in the same commit. `./run-tests tests/test_migrations.py` fails otherwise (`test_models_match_the_migrations`, `test_a_database_built_from_the_models_has_the_head_schema`).
- Create it with `./cashio-stack alembic revision --autogenerate --rev-id NNNN -m "..."` against an upgraded database, then review it. Revision ids are sequential (`0001`, `0002`, ...), one linear history. Autogenerate does not see CHECK constraints, enum labels, unused types or renames; write those by hand.
- A CHECK in the models must be written the way PostgreSQL stores it (see `ledgers_nav_service_type_check`), or the models-versus-migrations test reports a difference. `IN (...)` on a varchar column also changes its stored text after a dump and reload; use a `Text` column for it.
- Revisions do not import from `app`, and a released revision is never edited.
- No downgrades: `downgrade()` raises. Roll back with a backup restore, or fix forward.
- Keep revisions additive where possible, so the previous release still runs on the new schema. After a release that adds a revision, rolling back the image alone is refused by the old code; restore the pre-deploy backup instead.
- `env.py` does not call `fileConfig` (it would switch off the structlog loggers) and takes the database URL from the app settings, never from `alembic.ini`.
- Upgrade a database with `python -m app.database.migrate` (or by starting the backend), not with a bare `alembic upgrade head`: only the former adopts a database from before 26.5.0. `./cashio-stack alembic` is for `current`, `history` and writing revisions.
- `ledgers.nav_service_type` is varchar plus CHECK: an unknown value is a constraint violation, which the app answers with 409.

### Frontend (React + TypeScript, feature-based)

```
frontend/src/
├── App.tsx          # Router setup with lazy-loaded feature pages
├── config.ts        # API base URL config
├── lib/             # Axios instance with JWT injection
├── components/      # Shared UI components
└── features/        # auth, home, ledger, account, transactions,
                     #   categories, physical-assets, mutual-funds,
                     #   insights, profile
```

**Data flow:** Axios (`lib/`) → React Query (server state, 5min stale/10min GC) → Zustand (local client state) → Chakra UI components.

Protected routes require JWT; the axios instance injects the bearer token from Zustand store automatically.

**Auth dependencies** (`security/user_security.py`): `get_current_user` accepts a bearer JWT or an `X-API-Key` API token and guards the data endpoints. `get_current_user_jwt` accepts a browser login only and guards API-token management and every backup/restore endpoint in `system_router.py` (nav-update stays on `get_current_user`). `POST /user/create` returns 403 unless `REGISTRATION_ENABLED=true` or no user exists yet; `GET /user/registration-status` tells the login page whether to show the sign-up link.

**Restore** (`system_router.run_restore`, worker thread): read and check the dump, load it into `<db>_restore_<ts>` with `ON_ERROR_STOP` and `--single-transaction`, check it is a Cashio database with a user, upgrade that scratch copy to the current schema with `upgrade_database()` (`_migrate_scratch`: a backup from before 26.5.0 is adopted as described under "Migrations"; one from a newer Cashio, or with a schema that matches neither signature, is refused), check every table and column of `Base.metadata` is there, dump the live database to `*_pre-restore.sql.gz`, then swap by rename (live becomes `<db>_old_<ts>`, one kept). Everything up to the swap leaves the live database untouched. `app/maintenance.py` gates every request with 503 during a restore (the status endpoint excepted) and the scheduler skips the NAV job. A module-level lock allows one backup or restore at a time. All of this is in-process, so the backend must stay a single process. Restore code must not hold a `get_db` session across the swap: the restore endpoint closes its session before starting the worker, because FastAPI would otherwise close it only after the response.

### Infrastructure

- Docker Compose runs three services: `db` (PostgreSQL, 127.0.0.1:5432), `backend` (port 8000), `frontend` (Nginx, port 80). Ports 8000 and 80 are published on `CASHIO_BIND_ADDR` (default `127.0.0.1`); production sets it to the host's Tailscale IP and enables `net.ipv4.ip_nonlocal_bind` so the bind does not depend on Tailscale being up first.
- In local dev mode, only `db` runs in Docker; backend and frontend run as native processes.
- Off-host backups live in `ops/offsite-backup/`, outside Docker Compose:
  - host systemd timers, a stdlib-only Python script and age encryption;
  - copies go to Backblaze B2 with Object Lock;
  - a weekly restore check;
  - Telegram alerts.

  Installed by hand per host; see that README. On the production host the script lives in `/opt/cashio-offsite/` and its config in `/etc/cashio-offsite/`.
- Frontend is built with Vite and served via Nginx in production. `nginx.conf.template` is rendered at container startup via `entrypoint.sh` to inject runtime env vars.

## Testing

The backend has a pytest suite in `backend/tests/`, run with `./run-tests` (see Development Commands). It runs the real app in-process (`TestClient`) against a real Postgres 18. Test dependencies are pinned in `backend/requirements-dev.txt`; pytest settings are in `backend/pyproject.toml`. There are no frontend tests.

**The database.** By default the suite runs `initdb` into a temp dir (`/tmp/cashio-pgtest-*`), starts Postgres on `127.0.0.1:<free port>` with durability off, and removes it at the end (`tests/support/pg.py`). A run killed with SIGKILL leaves the cluster behind; the next run stops and removes it.
- Binaries are looked up in `CASHIO_TEST_PG_BIN`, then `PATH`, then `pg_config --bindir`, then `/usr/lib/postgresql/*/bin`.
- `TEST_DATABASE_URL=postgresql://user:pw@127.0.0.1:port/cashio_test...` uses an existing database instead (CI service container, or a disposable container on another port; never the compose `db`). Its `public` schema is dropped and recreated at the start.
- The suite refuses to start unless the database name starts with `cashio_test` and the host is loopback (`CASHIO_TEST_ALLOW_REMOTE_DB=1` lifts the host rule). `tests/support/env.py` puts the test settings into the environment before `app` is imported, and environment variables win over `.env`, so the real database cannot be reached.
- The schema is built in one place, `tests/support/db.py:create_schema`, by `upgrade_database()`: the same code path the app runs before it serves. So the tests run on the migrated schema (production's shape), not on what the models alone would create.
- `tests/test_migrations.py` works on scratch databases next to the suite's own (`tests.support.db.scratch_database`, names starting with `cashio_test_scratch_`), so the test user must be allowed to create databases (true for the suite's own cluster and for a `postgres` container's default user). It must also be a superuser, or be granted `SET ON PARAMETER session_replication_role`.

**Switched off in tests** (`tests/conftest.py`, the `client` fixture): the scheduler (`SCHEDULER_ENABLED=false`), the NAV fetchers (they raise, so no test can reach the network), the login rate limit (one test in `test_auth.py` turns it on), and bcrypt cost (4 rounds). `BACKUP_DIR` is a temp dir.

**Isolation.** Before every test `Db.reset()` empties every model table and restarts the id sequences, in one statement, with triggers off (`session_replication_role = replica`) so that the audit log stays empty. Rolling a test back is not possible because every request commits its own transaction. A module marked `@pytest.mark.shared_db` (only `test_golden_scenario.py`) builds its data once and only reads. The `world` fixtures (`world`, `world2`, `mf_world`, `asset_world`, `bob_world`, `full_world`) are built through the API the first time and replayed from a copy of those rows afterwards (`tests/support/replay.py`); `CASHIO_TEST_NO_REPLAY=1` turns the replay off and must give the same results.

**Rules for tests**
- Change data only through the HTTP API, using `tests/support/factories.py`. SQL (the `db` fixture) is for reading results back and for planting legacy or faulty rows the API no longer lets anyone create.
- Compare money as `Decimal`, never as float (`tests.support.api.D` converts JSON numbers).
- Wrap every refused request in `with db.unchanged():`. It fingerprints every table, which is how "all checks run before any write" is tested.
- The integrity guard runs after every test that passed: every ledger's integrity report must have no error and no warning. A test that leaves a warning on purpose declares it with `@pytest.mark.expect_warnings(code=count)`; a test that plants faults is marked `@pytest.mark.no_integrity_guard`. Mid-test, use `assert_integrity_clean(api, ledger_id)`.
- Known bugs live in `tests/test_known_bugs.py` as `xfail(strict=True, raises=AssertionError)` tests that assert the correct values. Fixing a bug turns its test into an unexpected pass, which fails the run: remove the marker and move the test to the module for its area. Never weaken an expectation to make a test pass; a wrong result that is not being fixed now becomes a known-bug test.
- `tests/support/golden.py` is one 20-step history with every resulting balance and counter worked out by hand. A change to its expected values needs a reason in the commit message.
- Every integrity finding code needs a planted case in `tests/test_integrity_faults.py` (`FAULTS`); a meta-test compares that table with the codes in `integrity_service.py`.
- A change to a write path starts with a failing test.
- No test may use the network or the scheduler, or depend on name ordering (the test cluster uses the `C` locale).
- Schema tests live in `tests/test_migrations.py`: one linear history and the revision-file rules; models versus migrations (autogenerate diff and schema facts, both must be empty); revision `0001` rebuilding `tests/data/prod_schema_26.4.0.sql` exactly (`pg_dump -s` and schema facts); adoption of both legacy shapes with rows intact; revision `0002` (which schema facts it changes, rows untouched, NULL timestamps filled, nothing kept when it fails midway); revision `0003` (drifted averages corrected, nothing else touched); revision `0004` (adds exactly its constraints and index, refuses each kind of bad row by id); revision `0005` (one table, nothing else); revision `0006` (the audit table, function and triggers, no row changed; a dump and reload brings the log back without adding to it); refusal of other schemas and of newer revisions with nothing changed; two processes upgrading at once; no downgrade; the restore's migrate step. The two files in `tests/data/` and the two signatures in `backend/migrations/` are frozen: never regenerate them.

- `test_idempotency.py` repeats every entry of `WRITES` with a key, so a new entry there is covered.
- `test_resolve.py` checks the matching rules on lists of names; add a case there for a name that is found wrongly.
- `test_dry_run.py` runs every entry of `WRITES` as a dry run: nothing may be saved, and the figures must be those the real write then gives.
- `test_audit.py` runs every entry of `WRITES` and `_simple_writes` and applies the log to the rows as they were before: the result must be the rows as they are after.
- Atomicity and concurrency: `tests/support/faults.py` plants a trigger that makes one write fail (`failing`) or wait (`gate`, which makes two requests overlap for certain), and counts commits (`commits`). A new money write needs a case in `test_atomicity.py`, an entry in `WRITES` in `test_one_commit.py`, and a double-submit test in `test_concurrency.py`. Any other new write needs an entry in `_simple_writes`.

**Not covered yet:** fund flow, search and net-worth numbers, the whole backup to restore round trip through the API (pg_dump, worker thread and database swap; only its validate and migrate steps are tested).

## Environment

Required `.env` at repo root (used by both Docker Compose and local dev):

```
POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB, POSTGRES_HOST, POSTGRES_PORT
ALLOWED_ORIGINS   # JSON array of allowed CORS origins
SECRET_KEY, ALGORITHM, ACCESS_TOKEN_EXPIRE_MINUTES   # SECRET_KEY required; placeholders refused at startup
VITE_CASHIO_API_BASE_URL  # e.g. http://localhost:8000
CASHIO_BIND_ADDR          # optional, compose port bind address (default 127.0.0.1)
REGISTRATION_ENABLED      # optional, default false (first user can always register)
DB_LOCK_TIMEOUT_MS        # optional, default 5000; how long a write waits for a locked row before 503
```

Set `POSTGRES_HOST=db` for Docker, `localhost` for local dev.

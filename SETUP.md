# Cashio Setup Guide

A step-by-step guide to get Cashio running on your Mac from scratch.

---

## Table of Contents

1. [Prerequisites](#prerequisites)
2. [Clone the Repository](#clone-the-repository)
3. [Configure a Local Hostname](#configure-a-local-hostname)
4. [Create the Environment File](#create-the-environment-file)
5. [Run Cashio](#run-cashio)
6. [The Database Schema](#the-database-schema)
7. [Running the Tests](#running-the-tests)
8. [Command Reference](#command-reference)

---

## Prerequisites

Install the following before you begin.

| Tool                                                              | Purpose                                                | Install                  |
| ----------------------------------------------------------------- | ------------------------------------------------------ | ------------------------ |
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) | Runs the database (and all services in container mode) | Download from docker.com |
| [Node.js](https://nodejs.org/) (v24+)                             | Required for local frontend dev mode                   | `brew install node`      |
| [Python](https://www.python.org/) (3.13+)                         | Required for local backend dev mode                    | `brew install python`    |

Node.js and Python are only needed if you plan to use `start-local` mode. Container mode only requires Docker.

---

## Clone the Repository

```bash
git clone <repo-url> cashio
cd cashio
```

---

## Configure a Local Hostname

Cashio uses `cashio.test` as its local domain. Add it to your Mac's hosts file so your browser can resolve it.

```bash
sudo nano /etc/hosts
```

Add this line at the bottom:

```
127.0.0.1   cashio.test
```

Save with `Ctrl+O`, then `Ctrl+X`. Verify with:

```bash
ping -c 1 cashio.test
```

---

## Create the Environment File

Create a `.env` file at the root of the repository. This file is gitignored and must be created manually on each machine.

```bash
cp /dev/null .env   # creates an empty file
nano .env
```

Paste and customise the following:

```dotenv
# Hostname used by the frontend container and nginx
DOMAIN=cashio.test

# PostgreSQL — used by the database container and backend
# POSTGRES_HOST must be "localhost" for local dev mode
# (Docker Compose overrides this to "db" automatically for container mode)
POSTGRES_USER=admin
POSTGRES_PASSWORD=change-me
POSTGRES_DB=cashio
POSTGRES_HOST=localhost
POSTGRES_PORT=5432

# CORS — origins the backend will accept requests from
ALLOWED_ORIGINS=["http://cashio.test"]

# JWT — generate a secure key with: openssl rand -hex 32
# Required. The backend refuses to start if it is empty or a known placeholder.
SECRET_KEY=replace-with-a-long-random-string
ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=300

# API base URL baked into the frontend at build time
VITE_CASHIO_API_BASE_URL=http://cashio.test:8000

# Optional. Address Docker Compose publishes ports 80 and 8000 on (default 127.0.0.1)
# CASHIO_BIND_ADDR=127.0.0.1

# Optional. Allow POST /user/create once a user exists (default false).
# The first user can always register while the users table is empty.
# REGISTRATION_ENABLED=false

# Optional. How long a write waits, in milliseconds, for a row another request is
# changing before it is refused with 503 and nothing is saved (default 5000).
# DB_LOCK_TIMEOUT_MS=5000
```

**Generating a secure SECRET_KEY:**

```bash
openssl rand -hex 32
```

Copy the output and replace `replace-with-a-long-random-string` in `.env`. The backend will not start until you do.

**Binding to a private address:** Compose publishes the backend (8000) and frontend (80) on `CASHIO_BIND_ADDR`, which defaults to `127.0.0.1`. To reach Cashio from other devices over a private network such as Tailscale, set it to that interface's address (for example the host's Tailscale IP). If the address may not exist yet when Docker starts (Tailscale comes up after Docker at boot), allow binding to it in advance:

```bash
echo 'net.ipv4.ip_nonlocal_bind = 1' | sudo tee /etc/sysctl.d/90-nonlocal-bind.conf
sudo sysctl --system
```

---

## Run Cashio

There are two ways to run Cashio. Choose the one that fits your workflow.

### Option A — Container mode (recommended for most users)

All three services (database, backend, frontend) run in Docker containers. Hot-reload is not available.

```bash
# First time (or after code changes)
./cashio-stack build all
./cashio-stack start all

# Open in browser
open http://cashio.test
```

### Option B — Local dev mode (recommended for development)

Only the database runs in Docker. The backend (FastAPI + uvicorn) and frontend (Vite) run as native processes with hot-reload enabled.

Then start everything:

```bash
./cashio-stack start-local
```

Open `http://cashio.test:3000` in your browser. Both backend and frontend support hot-reload — changes are reflected immediately without restarting.

---

## The Database Schema

You never create tables by hand. Every time the backend starts (in a container or with `start-local`), it first brings the database to the schema its code needs, using the migrations in `backend/migrations/` (Alembic), and only then starts serving:

- **A new, empty database** gets the whole schema.
- **A database from an older Cashio** is upgraded in place. Take a backup before upgrading Cashio (`BACKUP_RESTORE.md`).
- **If the upgrade cannot be done, the backend does not start.** It logs the reason (`database_upgrade_refused` or `database_upgrade_failed`) and exits; in container mode it keeps restarting, so `./cashio-stack logs backend` shows the message. Nothing in the database is changed by a failed upgrade.
- **A database written by a newer Cashio is refused.** Run the newer Cashio, or restore a backup taken with this version or an older one.

To see what an upgrade would do without changing anything:

```bash
docker compose run --rm --no-deps backend python -m app.database.migrate --check   # container mode
```

### Databases from before 26.5.0

Cashio 26.5.0 introduced the migrations. Older databases carry no schema revision, so the first start on 26.5.0 or later compares the schema with what Cashio 26.4.0 had:

- **It matches** (a database that 26.4.0 created itself, or an older one whose schema is the same as production's was at 26.4.0): it is adopted automatically. A database created by 26.4.0 gets a few small corrections on the way (column defaults and comments, two CHECK constraints, one column type); no data is changed. The later migrations then run as on any other database; the one in 26.5.1 fills creation or update timestamps that are missing, which only very old or hand-edited rows can have, and the one in 26.5.3 recalculates each held fund's average cost from its invested cash and units.
- **It does not match:** the backend refuses to start and lists the differences, for example a missing column. Then either:
  - bring the old database to the 26.4.0 schema by hand, using the listed differences, and start again; or
  - for a development database you do not need, start from an empty one: `./cashio-stack down all`, remove the `postgres_data` volume, and start again.

### Rows the upgrade refuses

Since 26.7.0 the database itself enforces the basic rules for money rows. An older database is checked first. If a row breaks a rule, the backend does not start, nothing is changed, and the log (`database_upgrade_failed`) names the table, the rule and the row ids, for example:

```
Rows in transactions break a rule this version enforces: exactly one of credit and debit must be above 0. Ids: 812. Correct them first; nothing was changed.
```

The rules:

| Table | Rule |
|---|---|
| `transactions` | Exactly one of `credit` and `debit` is above 0 |
| `transactions` | `is_transfer`, `transfer_id` and `transfer_type` are set together or not at all |
| `transactions` | A row is only one of transfer, mutual fund and physical asset |
| `transactions` | A transfer has at most one source and one destination leg |
| `transaction_splits` | No negative amounts, and not both a credit and a debit |
| `mf_transactions`, `asset_transactions` | `units` and `quantity` are above 0 |
| `mutual_funds`, `physical_assets` | `total_units` and `total_quantity` are not negative |

Cashio 26.6.2 and later cannot write such rows, so they come from an older version or from hand-written SQL. To correct them:

1. Go back to the version you ran before; the database is unchanged, so it still starts.
2. Take a backup (`BACKUP_RESTORE.md`).
3. Correct or remove the listed rows, in the app where it allows it, otherwise with SQL. Account balances and fund or asset totals are stored separately, so a change made with SQL does not update them: check `GET /ledger/{id}/integrity` afterwards.
4. Upgrade again. One rule is reported at a time, so another may follow.

---

## Running the Tests

The backend has an automated test suite. It starts its own throwaway PostgreSQL 18 server in a temporary directory, so it needs the PostgreSQL server programs (`initdb`, `pg_ctl`) but not Docker, and it never reads or writes the database configured in `.env`.

```bash
./run-tests                           # everything, about half a minute
./run-tests tests/test_transfers.py   # one file
./run-tests -k "fee and put"          # tests whose name matches
```

The script uses `backend/.venv` (it creates it if missing) and installs the test dependencies from `backend/requirements-dev.txt` on first use. Arguments are passed on to pytest.

**Where PostgreSQL comes from**

- **Nix dev shell** (`nix develop`): nothing to do, PostgreSQL 18 is on the `PATH`.
- **macOS with Homebrew:** `brew install postgresql@18`, then

  ```bash
  CASHIO_TEST_PG_BIN="$(brew --prefix postgresql@18)/bin" ./run-tests
  ```

  The server does not need to be started as a service; the tests start their own copy.
- **A container instead:** start a disposable PostgreSQL on a port other than Cashio's and point the tests at it. The database name must start with `cashio_test`, and everything in it is deleted.

  ```bash
  docker run --rm -d --name cashio-test-db -p 127.0.0.1:55432:5432 \
    -e POSTGRES_USER=cashio_test -e POSTGRES_PASSWORD=pw -e POSTGRES_DB=cashio_test postgres:18-alpine
  TEST_DATABASE_URL=postgresql://cashio_test:pw@127.0.0.1:55432/cashio_test ./run-tests
  docker stop cashio-test-db
  ```

The tests refuse to run against a database whose name does not start with `cashio_test` or that is not on this machine.

Some tests are reported as `xfailed`. These describe known bugs: each asserts the correct behaviour and is expected to fail until the bug is fixed. A run is healthy when it ends with only `passed` and `xfailed`.

---

## Command Reference

### Service management

| Command                         | What it does                               |
| ------------------------------- | ------------------------------------------ |
| `./cashio-stack build all`      | Build all Docker images                    |
| `./cashio-stack build backend`  | Build only the backend image               |
| `./cashio-stack build frontend` | Build only the frontend image              |
| `./cashio-stack start all`      | Start all containers in the background     |
| `./cashio-stack stop all`       | Stop all containers                        |
| `./cashio-stack restart all`    | Restart all containers                     |
| `./cashio-stack down all`       | Stop and remove all containers             |
| `./cashio-stack status`         | Show container and local dev server status |
| `./cashio-stack logs backend`   | Follow logs for the backend container      |
| `./cashio-stack logs frontend`  | Follow logs for the frontend container     |

### Tests

| Command                              | What it does                                              |
| ------------------------------------ | --------------------------------------------------------- |
| `./run-tests`                        | Run the backend test suite on a throwaway PostgreSQL 18   |
| `./run-tests tests/test_transfers.py` | Run one test file (any pytest arguments are passed on)    |

### Local dev mode

| Command                               | What it does                                                |
| ------------------------------------- | ----------------------------------------------------------- |
| `./cashio-stack start-local`          | Start backend + frontend locally (database stays in Docker) |
| `./cashio-stack start-local-backend`  | Start only the backend locally                              |
| `./cashio-stack start-local-frontend` | Start only the frontend locally                             |

### Database migrations

The backend applies migrations by itself at startup. These commands are for looking, and for developers writing a migration.

| Command                                                                   | What it does                                                         |
| ------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `./cashio-stack alembic current`                                          | Show the schema revision of the database in `.env`                   |
| `./cashio-stack alembic history`                                          | List the migrations                                                  |
| `./cashio-stack alembic revision --autogenerate --rev-id NNNN -m "..."` | Draft a migration from a model change (review it before committing) |
| `python -m app.database.migrate --check` (in the backend container)       | Say what an upgrade would do, without changing anything              |

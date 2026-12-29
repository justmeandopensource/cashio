"""Database access for tests: schema, isolation, assertions.

Tests change data only through the HTTP API. SQL is for reading results back
and for planting legacy or faulty rows the API no longer lets anyone create.

Every statement runs on one autocommit connection, so the test side never
holds a transaction open (and so never blocks TRUNCATE or the app).
"""

from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

import psycopg2
import psycopg2.extras

from tests.support.env import ENV, check_safe

BACKEND_DIR = Path(__file__).resolve().parents[2]


def create_schema() -> None:
    """The single place the test schema is built: by the migrations, through
    the same ``upgrade_database()`` the app runs before it serves."""
    from app.database.connection import engine
    from app.database.migrate import upgrade_database

    if ENV.mode == "external":
        with engine.begin() as conn:
            conn.exec_driver_sql("DROP SCHEMA IF EXISTS public CASCADE")
            conn.exec_driver_sql("CREATE SCHEMA public")
    upgrade_database()


SCRATCH_PREFIX = "cashio_test_scratch_"


_scratch_conns: dict[str, "psycopg2.extensions.connection"] = {}


def close_scratch(database: str) -> None:
    """Close the test side's connection to a scratch database (needed before
    the database is used as a template or dropped)."""
    conn = _scratch_conns.pop(database, None)
    if conn is not None:
        conn.close()


@contextmanager
def scratch_database(name: str, template: str | None = None):
    """A throwaway database next to the suite's own, dropped afterwards.

    Yields its name. For tests that need a database in a state the suite's
    own must never be in (a pre-Alembic schema, a foreign revision). The
    name always starts with ``cashio_test``, like the suite's database.
    """
    database = SCRATCH_PREFIX + name
    check_safe(database, ENV.host)
    admin = shared_db()
    close_scratch(database)
    if template:
        close_scratch(template)
    admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
    admin.execute(f'CREATE DATABASE "{database}" TEMPLATE "{template or "template0"}"')
    try:
        yield database
    finally:
        close_scratch(database)
        admin.execute(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')


def scratch_url(database: str):
    """SQLAlchemy URL of a scratch database (same server and login as the app)."""
    from sqlalchemy.engine import make_url

    from app.repositories.settings import settings

    return make_url(settings.SQLALCHEMY_DATABASE_URL).set(database=database)


def scratch_sql(database: str, sql: str, **params):
    """Run SQL in a scratch database (autocommit); returns the rows, if any."""
    conn = _scratch_conns.get(database)
    if conn is None:
        conn = _scratch_conns[database] = psycopg2.connect(**ENV.dsn(database))
        conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(sql, params or None)
        return cur.fetchall() if cur.description else []


def untriggered(sql: str) -> str:
    """The statement with triggers off, so that emptying or refilling the
    tables does not write to the audit log. Foreign keys are triggers too, so
    the statement must leave them valid. Needs a superuser, or a role with
    ``GRANT SET ON PARAMETER session_replication_role``."""
    return f"BEGIN; SET LOCAL session_replication_role = replica; {sql}; COMMIT"


def table_names() -> list[str]:
    from app.database.connection import Base

    return sorted(Base.metadata.tables)


class Db:
    """Small SQL helper. Named parameters use psycopg2's ``%(name)s`` style."""

    def __init__(self) -> None:
        self._conn = psycopg2.connect(**ENV.dsn())
        self._conn.autocommit = True
        self._checked = False
        self._seqs: list[str] | None = None

    def close(self) -> None:
        self._conn.close()

    def execute(self, sql: str, **params) -> int:
        """Run a statement; returns the affected row count."""
        with self._conn.cursor() as cur:
            cur.execute(sql, params or None)
            return cur.rowcount

    def all(self, sql: str, **params) -> list[dict]:
        with self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params or None)
            return [dict(row) for row in cur.fetchall()]

    def one(self, sql: str, **params) -> dict:
        rows = self.all(sql, **params)
        assert len(rows) == 1, f"expected exactly one row, got {len(rows)}: {sql}"
        return rows[0]

    def scalar(self, sql: str, **params):
        with self._conn.cursor() as cur:
            cur.execute(sql, params or None)
            row = cur.fetchone()
            return None if row is None else row[0]

    def count(self, table: str, where: str = "true", **params) -> int:
        return self.scalar(f"SELECT count(*) FROM {table} WHERE {where}", **params)

    # -- isolation -------------------------------------------------------

    def _sequences(self) -> list[str]:
        if self._seqs is None:
            rows = self.all(
                "SELECT sequencename FROM pg_sequences WHERE schemaname = 'public' "
                "ORDER BY sequencename"
            )
            self._seqs = [row["sequencename"] for row in rows]
        return self._seqs

    def reset(self) -> None:
        """Empty every model table and restart its ids, in one statement.

        All the DELETEs run as CTEs of a single statement. Foreign keys are
        checked when the statement ends, by which time every table is empty,
        so table order and the users <-> ledgers cycle do not matter. This
        does what ``TRUNCATE ... RESTART IDENTITY CASCADE`` does, in under a
        millisecond instead of about 13 (TRUNCATE gives each of the 17 tables
        and their indexes a new file every time). Only tables from the models
        are named, so ``alembic_version`` is left alone.
        """
        if not self._checked:
            # Second line of defence: ask the server which database this is.
            check_safe(self.scalar("SELECT current_database()"), ENV.host)
            self._checked = True
        deletes = ", ".join(
            f'd{i} AS (DELETE FROM "{name}")' for i, name in enumerate(table_names())
        )
        restarts = ", ".join(
            f"setval('public.\"{name}\"', 1, false)" for name in self._sequences()
        )
        self.execute(untriggered(f"WITH {deletes} SELECT {restarts}"))

    def sequence_state(self) -> dict[str, int | None]:
        """Last value handed out by each id sequence (None: not used yet)."""
        rows = self.all(
            "SELECT sequencename, last_value FROM pg_sequences WHERE schemaname = 'public'"
        )
        return {row["sequencename"]: row["last_value"] for row in rows}

    # -- assertions ------------------------------------------------------

    def fingerprint(self, ignore: tuple[str, ...] = ()) -> dict[str, str]:
        """md5 of every row of every table, keyed by table name."""
        out = {}
        for name in table_names():
            if name in ignore:
                continue
            out[name] = self.scalar(
                f"SELECT md5(COALESCE(string_agg(t::text, '|' ORDER BY t::text), '')) "
                f'FROM "{name}" t'
            )
        return out

    @contextmanager
    def unchanged(self, ignore: tuple[str, ...] = ()):
        """Assert the block writes nothing: used around every refused request,
        which checks the "all checks run before any write" rule."""
        before = self.fingerprint(ignore)
        yield
        after = self.fingerprint(ignore)
        changed = sorted(name for name in before if before[name] != after[name])
        assert not changed, f"tables changed by a call that should write nothing: {changed}"

    # -- planting ----------------------------------------------------------

    def plant_transaction(self, account_id: int, credit=0, debit=0, count: int = 1, **columns) -> int:
        """Insert transaction rows directly, bypassing every API check and
        leaving the account balance alone. Returns the (last) new id."""
        values = {
            "account_id": account_id, "credit": credit, "debit": debit,
            "date": "2026-01-01T00:00:00", "is_split": False, "is_transfer": False,
            "is_asset_transaction": False, "is_mf_transaction": False,
            **columns,
        }
        names = ", ".join(values)
        slots = ", ".join(f"%({name})s" for name in values)
        return self.scalar(
            f"WITH new AS (INSERT INTO transactions ({names}, created_at) "
            f"SELECT {slots}, now() FROM generate_series(1, {int(count)}) "
            "RETURNING transaction_id) SELECT max(transaction_id) FROM new",
            **values,
        )

    # -- common reads ----------------------------------------------------

    def account(self, account_id: int) -> dict:
        return self.one(
            "SELECT balance, net_balance, opening_balance, type FROM accounts "
            "WHERE account_id = %(id)s",
            id=account_id,
        )

    def balance(self, account_id: int) -> Decimal:
        return self.account(account_id)["balance"]

    def balances(self, account_id: int) -> tuple[Decimal, Decimal]:
        row = self.account(account_id)
        return row["balance"], row["net_balance"]

    def transaction(self, transaction_id: int) -> dict:
        return self.one(
            "SELECT * FROM transactions WHERE transaction_id = %(id)s", id=transaction_id
        )

    def splits(self, transaction_id: int) -> list[dict]:
        return self.all(
            "SELECT category_id, credit, debit, notes FROM transaction_splits "
            "WHERE transaction_id = %(id)s ORDER BY split_id",
            id=transaction_id,
        )

    def tag_names(self, transaction_id: int) -> list[str]:
        rows = self.all(
            "SELECT g.name FROM transaction_tags tt JOIN tags g ON g.tag_id = tt.tag_id "
            "WHERE tt.transaction_id = %(id)s ORDER BY g.name",
            id=transaction_id,
        )
        return [row["name"] for row in rows]

    def transfer_legs(self, transfer_id: str) -> tuple[dict, dict]:
        """(source leg, destination leg) of a transfer."""
        rows = self.all(
            "SELECT * FROM transactions WHERE transfer_id = %(id)s::uuid "
            "ORDER BY (transfer_type = 'destination'), transaction_id",
            id=transfer_id,
        )
        assert [r["transfer_type"] for r in rows] == ["source", "destination"], rows
        return rows[0], rows[1]

    def fund(self, mutual_fund_id: int) -> dict:
        return self.one(
            "SELECT * FROM mutual_funds WHERE mutual_fund_id = %(id)s", id=mutual_fund_id
        )

    def mf_row(self, mf_transaction_id: int) -> dict:
        return self.one(
            "SELECT * FROM mf_transactions WHERE mf_transaction_id = %(id)s",
            id=mf_transaction_id,
        )

    def asset(self, physical_asset_id: int) -> dict:
        return self.one(
            "SELECT * FROM physical_assets WHERE physical_asset_id = %(id)s",
            id=physical_asset_id,
        )


_shared: Db | None = None


def shared_db() -> Db:
    """The session's one test-side connection (also used by the factories)."""
    global _shared
    if _shared is None:
        _shared = Db()
    return _shared


def close_shared_db() -> None:
    global _shared
    if _shared is not None:
        _shared.close()
        _shared = None

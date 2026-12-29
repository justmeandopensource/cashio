"""Schema migrations (Alembic): run before the app serves, and on a restore.

``upgrade_database()`` is the one way a database reaches the current schema:

- ``python -m app.main`` calls it before uvicorn starts and exits 1 if it
  fails, so the container never serves a half-migrated schema;
- the UI restore calls it on the scratch copy, before the swap;
- the test suite builds its schema with it.

It takes a session advisory lock, then looks at the database:

- at a revision this code knows: ``alembic upgrade head``;
- at a revision this code does not know: refused (the database was written by
  a newer Cashio);
- no tables: the migrations build everything;
- tables but no ``alembic_version`` (a database from before Cashio 26.5.0):
  its schema is compared with two frozen signatures. An exact match is
  adopted: stamped as revision 0001 and upgraded. Anything else is refused
  with the differences, and nothing is changed.

The two signatures (``schema_facts`` output, in ``backend/migrations/``):

- ``legacy_baseline.json``: the production database of 26.4.0, which
  revision 0001 reproduces exactly;
- ``legacy_create_all_26.4.0.json``: a database built by 26.4.0's
  ``create_all`` (other installs, dev databases). It is first converged to
  the 0001 shape by ``_CONVERGE_CREATE_ALL``; only the column order inside
  six tables stays different, which nothing depends on.

Adoption, stamp and upgrade run in one transaction: all of it or none.

``python -m app.database.migrate`` upgrades; ``--check`` only reports what an
upgrade would do (read-only). ``check_at_head()`` is the cheap startup check
used by the app's lifespan.
"""

import argparse
import contextlib
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import structlog
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, Connection, Engine
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.pool import NullPool

logger = structlog.get_logger()

BACKEND_DIR = Path(__file__).resolve().parents[2]
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"
MIGRATIONS_DIR = BACKEND_DIR / "migrations"

# The revision a pre-Alembic database is stamped with once its schema is
# known to equal what that revision builds.
BASELINE_REVISION = "0001"
VERSION_TABLE = "alembic_version"

# One key for every Cashio migration run on a database ("CASHIO" in ASCII).
# upgrade_database holds it for the session, migrations/env.py for the
# transaction, so a bare `alembic upgrade` is serialised with it too.
MIGRATION_LOCK_ID = 0x43415348494F

CONNECT_RETRY_SECONDS = 30
MAX_DIFFERENCES_SHOWN = 12


class MigrationError(RuntimeError):
    """The database cannot be brought to this Cashio's schema.

    The message is written for the person running Cashio: it is logged at
    startup and shown in the UI when a restore is refused.
    """


class DatabaseNewerError(MigrationError):
    """The database is at a revision this code does not have."""


class SchemaMismatchError(MigrationError):
    """A pre-Alembic database whose schema matches no known signature."""

    def __init__(self, message: str, differences: list[str]):
        super().__init__(message)
        self.differences = differences


# -- schema facts ------------------------------------------------------------
#
# A plain, JSON-serialisable description of everything in the public schema
# that decides whether two databases have the same shape. Read from the
# PostgreSQL catalogs with search_path pinned to public, so the text of
# defaults, constraints and indexes does not depend on the session.
# alembic_version is left out: the facts describe the application schema.

_FACTS_SQL = {
    "enums": """
        SELECT t.typname, array_agg(e.enumlabel::text ORDER BY e.enumsortorder)
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        JOIN pg_enum e ON e.enumtypid = t.oid
        WHERE n.nspname = 'public'
        GROUP BY t.typname
    """,
    "columns": """
        SELECT c.relname, a.attname,
               format_type(a.atttypid, a.atttypmod),
               NOT a.attnotnull,
               pg_get_expr(d.adbin, d.adrelid),
               col_description(c.oid, a.attnum),
               a.attidentity::text, a.attgenerated::text
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        LEFT JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')
        ORDER BY c.relname, a.attnum
    """,
    # NOT NULL constraints (contype 'n', PostgreSQL 18) are left out: the
    # column's nullability already says it, and their names are incidental.
    "constraints": """
        SELECT c.relname, con.conname, pg_get_constraintdef(con.oid)
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND con.contype IN ('p', 'u', 'f', 'c', 'x')
    """,
    # Indexes that back a primary key or unique constraint are covered above.
    "indexes": """
        SELECT t.relname, i.relname, pg_get_indexdef(ix.indexrelid)
        FROM pg_index ix
        JOIN pg_class i ON i.oid = ix.indexrelid
        JOIN pg_class t ON t.oid = ix.indrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND NOT EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = ix.indexrelid)
    """,
    "sequences": """
        SELECT s.relname,
               format_type(q.seqtypid, NULL), q.seqstart, q.seqincrement,
               q.seqmin, q.seqmax, q.seqcache, q.seqcycle,
               (SELECT t.relname || '.' || a.attname
                FROM pg_depend dep
                JOIN pg_class t ON t.oid = dep.refobjid
                JOIN pg_attribute a ON a.attrelid = dep.refobjid AND a.attnum = dep.refobjsubid
                WHERE dep.classid = 'pg_class'::regclass AND dep.objid = s.oid
                  AND dep.refclassid = 'pg_class'::regclass AND dep.deptype IN ('a', 'i')
                LIMIT 1)
        FROM pg_sequence q
        JOIN pg_class s ON s.oid = q.seqrelid
        JOIN pg_namespace n ON n.oid = s.relnamespace
        WHERE n.nspname = 'public'
    """,
    # Anything else that lives in public and that Cashio never creates.
    "other": """
        SELECT 'view ' || c.relname
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('v', 'm', 'f')
        UNION ALL
        SELECT 'function ' || p.proname || ' ' || md5(p.prosrc)
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public'
        UNION ALL
        SELECT 'trigger ' || c.relname || ': ' || pg_get_triggerdef(t.oid)
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND NOT t.tgisinternal
        UNION ALL
        SELECT 'type ' || t.typname
        FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = 'public' AND t.typtype IN ('d', 'r', 'm')
    """,
}


def schema_facts(conn: Connection) -> dict:
    """Describe the public schema of the database ``conn`` is connected to.

    Read-only. Pins ``search_path`` for the current transaction only.
    """
    conn.exec_driver_sql("SELECT set_config('search_path', 'public', true)")

    def rows(name: str) -> list[tuple]:
        return [tuple(row) for row in conn.exec_driver_sql(_FACTS_SQL[name])]

    tables: dict[str, dict] = {}

    def table(name: str) -> dict:
        return tables.setdefault(
            name, {"column_order": [], "columns": {}, "constraints": {}, "indexes": {}}
        )

    for relname, column, type_, nullable, default, comment, identity, generated in rows("columns"):
        if relname == VERSION_TABLE:
            continue
        entry = table(relname)
        entry["column_order"].append(column)
        facts = {"type": type_, "nullable": nullable, "default": default, "comment": comment}
        if identity:
            facts["identity"] = identity
        if generated:
            facts["generated"] = generated
        entry["columns"][column] = facts
    for relname, name, definition in rows("constraints"):
        if relname != VERSION_TABLE:
            table(relname)["constraints"][name] = definition
    for relname, name, definition in rows("indexes"):
        if relname != VERSION_TABLE:
            table(relname)["indexes"][name] = definition

    sequences = {}
    for name, type_, start, increment, minimum, maximum, cache, cycle, owned_by in rows("sequences"):
        sequences[name] = {
            "type": type_, "start": start, "increment": increment, "min": minimum,
            "max": maximum, "cache": cache, "cycle": cycle, "owned_by": owned_by,
        }

    return {
        "enums": {name: list(labels) for name, labels in rows("enums")},
        "sequences": sequences,
        "tables": tables,
        "other": sorted(row[0] for row in rows("other")),
    }


def diff_facts(actual: dict, expected: dict, ignore_column_order: bool = False) -> list[str]:
    """Human-readable differences between two ``schema_facts`` results.

    An empty list means the two schemas are the same. A whole table, column,
    constraint, index, enum or sequence present on one side only is one line.
    """
    out: list[str] = []

    def walk(path: str, a, e) -> None:
        if isinstance(a, dict) and isinstance(e, dict):
            for key in sorted(a.keys() | e.keys()):
                where = f"{path}.{key}" if path else key
                if key == "column_order" and key in a and key in e:
                    # Added or missing columns are reported under "columns".
                    if not ignore_column_order and a[key] != e[key] and set(a[key]) == set(e[key]):
                        out.append(f"{where}: found {', '.join(a[key])}; expected {', '.join(e[key])}")
                    continue
                if key not in e:
                    out.append(f"{where}: not expected")
                elif key not in a:
                    out.append(f"{where}: missing")
                else:
                    walk(where, a[key], e[key])
        elif a != e:
            out.append(f"{path}: found {json.dumps(a)}, expected {json.dumps(e)}")

    walk("", actual, expected)
    return out


def _load_signature(name: str) -> dict:
    return json.loads((MIGRATIONS_DIR / name).read_text())


# -- converging a 26.4.0 create_all database to the baseline ------------------
#
# 26.4.0's create_all built a slightly different schema from the one the
# production database has (and revision 0001 builds). These statements close
# every gap except column order. None of them changes or loses a value:
# - nullability, defaults, comments and the index are catalog-only changes;
# - amcs.updated_at becomes timestamptz. The naive values were written from
#   timestamptz values (now(), or an aware datetime) converted in the session
#   time zone, and the plain cast converts them back the same way;
# - ledgers.nav_service_type goes from the enum to varchar(10) keeping each
#   value as its label; the enum type itself stays, unused, as in production;
# - the budgets CHECK matches what the API has always enforced (amount > 0).
#   If a row violates it the adoption fails and nothing is changed.

_NULLABLE_TIMESTAMPS = {
    "accounts": ("created_at", "updated_at"),
    "amcs": ("created_at", "updated_at"),
    "ledgers": ("created_at", "updated_at"),
    "mutual_funds": ("created_at", "updated_at"),
    "physical_assets": ("created_at", "updated_at"),
    "users": ("created_at", "updated_at"),
    "asset_transactions": ("created_at",),
    "asset_types": ("created_at",),
    "mf_transactions": ("created_at",),
    "transactions": ("created_at",),
}

_CONVERGE_CREATE_ALL: tuple[str, ...] = (
    *(
        f"ALTER TABLE public.{table} ALTER COLUMN {column} DROP NOT NULL"
        for table, columns in _NULLABLE_TIMESTAMPS.items()
        for column in columns
    ),
    "ALTER TABLE public.accounts ALTER COLUMN subtype SET DEFAULT 'other'",
    "ALTER TABLE public.transactions ALTER COLUMN is_asset_transaction SET DEFAULT false",
    "ALTER TABLE public.transactions ALTER COLUMN is_mf_transaction SET DEFAULT false",
    "ALTER TABLE public.mf_transactions ALTER COLUMN other_charges SET DEFAULT 0",
    "ALTER TABLE public.budgets ALTER COLUMN created_at SET DEFAULT now()",
    "ALTER TABLE public.budgets ALTER COLUMN updated_at SET DEFAULT now()",
    "ALTER TABLE public.amcs ALTER COLUMN updated_at TYPE timestamp with time zone",
    "ALTER TABLE public.amcs ALTER COLUMN updated_at SET DEFAULT CURRENT_TIMESTAMP",
    "ALTER TABLE public.ledgers ALTER COLUMN nav_service_type TYPE character varying(10) "
    "USING nav_service_type::text",
    "ALTER TABLE public.ledgers ALTER COLUMN nav_service_type SET DEFAULT 'india'",
    "ALTER TABLE public.ledgers ADD CONSTRAINT ledgers_nav_service_type_check CHECK "
    "(((nav_service_type)::text = ANY (ARRAY[('india'::character varying)::text, "
    "('uk'::character varying)::text])))",
    "ALTER TABLE public.budgets ADD CONSTRAINT budgets_amount_check CHECK ((amount > (0)::numeric))",
    "DROP INDEX public.idx_asset_transactions_financial_transaction_id",
    "COMMENT ON COLUMN public.amcs.updated_at IS 'Timestamp when the AMC was last updated'",
    "COMMENT ON COLUMN public.mutual_funds.plan IS "
    "'Plan type (e.g., Direct Growth, Regular Reinvestment)'",
    "COMMENT ON COLUMN public.mutual_funds.code IS 'Unique code for the mutual fund'",
    "COMMENT ON COLUMN public.mutual_funds.owner IS "
    "'Owner name (optional) - allows same fund names for different owners'",
    "COMMENT ON COLUMN public.mutual_funds.asset_class IS "
    "'Asset class (Equity, Debt, Hybrid, Others)'",
    "COMMENT ON COLUMN public.mutual_funds.asset_sub_class IS "
    "'Asset sub-class (e.g., large cap, mid cap for equity)'",
    "COMMENT ON COLUMN public.transaction_splits.category_id IS "
    "'Category for this split; NULL for the transfer portion of a transfer-with-fee'",
    "COMMENT ON COLUMN public.transactions.store IS "
    "'Optional store name where the transaction occurred'",
    "COMMENT ON COLUMN public.transactions.location IS "
    "'Optional location where the transaction occurred'",
)


def _converge_create_all(conn: Connection, baseline: dict) -> None:
    for statement in _CONVERGE_CREATE_ALL:
        try:
            conn.exec_driver_sql(statement)
        except DBAPIError as exc:
            raise MigrationError(
                "The database has the 26.4.0 create_all schema, but it could not be converged "
                f"to the baseline. `{statement}` failed: {str(exc.orig).strip()}"
            ) from exc
    left = diff_facts(schema_facts(conn), baseline, ignore_column_order=True)
    if left:  # a bug in the list above; the transaction is rolled back
        raise SchemaMismatchError(
            "Converging the 26.4.0 create_all schema did not reach the baseline: "
            + _summarise(left),
            left,
        )


# -- classification -----------------------------------------------------------


@dataclass
class _State:
    kind: str  # "revision" | "empty" | "legacy" | "legacy_create_all"
    revision: str | None = None
    head: str = ""
    pending: list[str] = field(default_factory=list)

    def describe(self) -> str:
        pending = f"pending: {', '.join(self.pending)}" if self.pending else "nothing pending"
        if self.kind == "revision":
            if not self.pending:
                return f"at revision {self.revision} (head); nothing pending"
            return f"at revision {self.revision}; would upgrade to {self.head}; {pending}"
        if self.kind == "empty":
            return f"empty database; would build the schema at revision {self.head}"
        if self.kind == "legacy":
            return f"legacy schema matches baseline; would stamp {BASELINE_REVISION}; {pending}"
        return (
            "legacy schema matches a 26.4.0 create_all database; would converge it to the "
            f"baseline and stamp {BASELINE_REVISION}; {pending}"
        )


def _config(connection: Connection | None = None) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    if connection is not None:
        cfg.attributes["connection"] = connection
    return cfg


def _summarise(differences: list[str]) -> str:
    shown = "; ".join(differences[:MAX_DIFFERENCES_SHOWN])
    more = len(differences) - MAX_DIFFERENCES_SHOWN
    return shown + (f"; and {more} more" if more > 0 else "")


def _current_revisions(conn: Connection) -> list[str]:
    exists = conn.exec_driver_sql(
        f"SELECT to_regclass('public.{VERSION_TABLE}') IS NOT NULL"
    ).scalar()
    if not exists:
        return []
    rows = conn.exec_driver_sql(f"SELECT version_num FROM public.{VERSION_TABLE}")
    return sorted(row[0] for row in rows)


def _pending(script: ScriptDirectory, revision: str | None) -> list[str]:
    """Revisions an upgrade would apply, oldest first."""
    lower = revision or "base"
    return [rev.revision for rev in reversed(list(script.iterate_revisions("head", lower)))]


def _classify(conn: Connection, script: ScriptDirectory) -> _State:
    head = script.get_current_head()
    if head is None:
        raise MigrationError("This Cashio has no migrations (backend/migrations/versions is empty).")
    current = _current_revisions(conn)
    if len(current) > 1:
        raise MigrationError(
            f"The database is at several revisions at once ({', '.join(current)}); "
            "Cashio keeps one linear history."
        )
    if current:
        revision = current[0]
        try:
            known = script.get_revision(revision)
        except CommandError:
            known = None
        if known is None:
            raise DatabaseNewerError(
                f"The database is at schema revision {revision}, which this Cashio does not "
                f"know (it knows up to {head}). It was made by a newer Cashio; "
                "upgrade Cashio instead of downgrading the database."
            )
        return _State("revision", revision, head, _pending(script, revision))

    facts = schema_facts(conn)
    pending = _pending(script, BASELINE_REVISION)
    if not facts["tables"]:
        leftovers = sorted(facts["enums"]) + sorted(facts["sequences"]) + facts["other"]
        if leftovers:
            raise SchemaMismatchError(
                "The database has no tables but is not empty: " + _summarise(leftovers), leftovers
            )
        return _State("empty", None, head, _pending(script, None))

    by_signature = {
        "legacy": diff_facts(facts, _load_signature("legacy_baseline.json")),
        "legacy_create_all": diff_facts(facts, _load_signature("legacy_create_all_26.4.0.json")),
    }
    for kind, differences in by_signature.items():
        if not differences:
            return _State(kind, None, head, pending)
    kind, differences = min(by_signature.items(), key=lambda item: len(item[1]))
    closest = "the 26.4.0 schema" if kind == "legacy" else "a 26.4.0 create_all schema"
    raise SchemaMismatchError(
        "The database has tables but no schema revision, and its schema is not one this "
        f"Cashio can adopt. Compared with {closest}: {_summarise(differences)}. "
        "Only databases with the 26.4.0 schema are upgraded automatically (SETUP.md, "
        "\"Databases from before 26.5.0\").",
        differences,
    )


# -- running ------------------------------------------------------------------


def _engine(url: URL | str | None) -> Engine:
    if url is None:
        from app.repositories.settings import settings

        url = settings.SQLALCHEMY_DATABASE_URL
    # NullPool: nothing stays connected once the upgrade is done. A URL object
    # is passed as is (str() of one masks the password).
    return create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 10})


def _connect(engine: Engine, wait_seconds: float) -> Connection:
    """Connect, waiting for a database that is still starting (compose has no healthcheck)."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return engine.connect()
        except OperationalError as exc:
            if time.monotonic() >= deadline:
                raise MigrationError(f"Could not connect to the database: {exc.orig}") from exc
            logger.warning("migrate_waiting_for_database", error=str(exc.orig).strip())
            time.sleep(1)


def upgrade_database(
    url: URL | str | None = None,
    *,
    check_only: bool = False,
    wait_seconds: float = CONNECT_RETRY_SECONDS,
) -> str:
    """Bring the database to this code's head revision. Returns what was (or,
    with ``check_only``, would be) done. Raises ``MigrationError`` when the
    database cannot be upgraded; nothing is changed in that case.

    ``url`` defaults to the app's database; the restore passes its scratch copy.
    """
    script = ScriptDirectory.from_config(_config())
    engine = _engine(url)
    try:
        conn = _connect(engine, wait_seconds)
        try:
            if check_only:
                conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                try:
                    return _classify(conn, script).describe()
                finally:
                    conn.rollback()
            conn.exec_driver_sql("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
            conn.commit()
            try:
                return _upgrade(conn, script)
            finally:
                # Best effort: closing the connection releases the lock anyway,
                # and a failure here must not hide the upgrade's own error.
                with contextlib.suppress(Exception):
                    conn.rollback()
                    conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
                    conn.commit()
        finally:
            conn.close()
    finally:
        engine.dispose()


def _upgrade(conn: Connection, script: ScriptDirectory) -> str:
    database = conn.engine.url.database
    state = _classify(conn, script)
    conn.rollback()  # classification only read
    if state.kind == "revision" and not state.pending:
        logger.info("migrate_at_head", database=database, revision=state.revision)
        return f"at revision {state.revision} (head); nothing to do"

    # One transaction for adoption, stamp and every pending revision. Alembic
    # sees a connection that is already in a transaction and leaves the
    # commit to us (migrations/env.py).
    with conn.begin():
        cfg = _config(conn)
        if state.kind == "legacy_create_all":
            _converge_create_all(conn, _load_signature("legacy_baseline.json"))
        if state.kind in ("legacy", "legacy_create_all"):
            command.stamp(cfg, BASELINE_REVISION)
            logger.info(
                "migrate_adopted_legacy_schema",
                database=database,
                matched="26.4.0 baseline" if state.kind == "legacy" else "26.4.0 create_all (converged)",
                stamped=BASELINE_REVISION,
            )
        command.upgrade(cfg, "head")

    done = {
        "revision": f"upgraded from revision {state.revision} to {state.head}",
        "empty": f"built the schema at revision {state.head}",
        "legacy": f"adopted the legacy schema as {BASELINE_REVISION}; now at {state.head}",
        "legacy_create_all": (
            f"converged the 26.4.0 create_all schema and adopted it as {BASELINE_REVISION}; "
            f"now at {state.head}"
        ),
    }[state.kind]
    logger.info(
        "migrate_upgraded", database=database, was=state.kind, applied=state.pending, head=state.head
    )
    return done


def check_at_head(bind: Engine | None = None) -> str:
    """Raise ``MigrationError`` unless the database is at this code's head.

    Used by the app's lifespan: it checks, it never upgrades. (uvicorn runs
    with reload, and an upgrade there would apply a half-written revision on
    every save.) ``python -m app.main`` upgrades before it starts uvicorn.
    """
    head = ScriptDirectory.from_config(_config()).get_current_head()
    if bind is None:
        from app.database.connection import engine as bind
    with bind.connect() as conn:
        current = _current_revisions(conn)
        conn.rollback()
    if current != [head]:
        found = ", ".join(current) if current else "no revision"
        raise MigrationError(
            f"The database schema is at {found}; this Cashio needs revision {head}. "
            "Start the backend with `python -m app.main` (it upgrades the database before "
            "serving), or run `python -m app.database.migrate`."
        )
    return head


def main(argv: list[str] | None = None) -> int:
    from app.logging_config import configure_logging
    from app.repositories.settings import settings

    parser = argparse.ArgumentParser(
        prog="python -m app.database.migrate",
        description="Upgrade the Cashio database to this code's schema.",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="report what an upgrade would do and change nothing (exit 1 if it would be refused)",
    )
    args = parser.parse_args(argv)
    configure_logging(log_level=settings.LOG_LEVEL, json_logs=settings.LOG_FORMAT == "json")
    try:
        print(upgrade_database(check_only=args.check))
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

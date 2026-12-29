"""Schema migrations (item 2-alembic): the Alembic history, the adoption of
databases from before it, and the guards around both.

The suite's own database is built by ``upgrade_database()`` and is at head.
Everything that needs a database in another state (a pre-Alembic schema, a
foreign revision) works on a scratch database next to it
(``tests.support.db.scratch_database``), never on the suite's own.

Two frozen files stand for the databases that existed before Alembic:
- ``tests/data/prod_schema_26.4.0.sql``: ``pg_dump -s`` of production at
  26.4.0. Revision 0001 must rebuild it exactly.
- ``tests/data/create_all_schema_26.4.0.sql``: ``pg_dump -s`` of a database
  built by 26.4.0's ``create_all``.
"""

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.database import migrate
from app.database.migrate import (
    BASELINE_REVISION,
    DatabaseNewerError,
    MigrationError,
    SchemaMismatchError,
    check_at_head,
    diff_facts,
    schema_facts,
    upgrade_database,
)
from tests.support import pg
from tests.support.db import scratch_database, scratch_sql, scratch_url
from tests.support.env import ENV

BACKEND_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = Path(__file__).resolve().parent / "data"
PROD_SNAPSHOT = DATA_DIR / "prod_schema_26.4.0.sql"
CREATE_ALL_SNAPSHOT = DATA_DIR / "create_all_schema_26.4.0.sql"

# The timestamp columns revision 0002 makes NOT NULL.
NOT_NULL_FROM_0002 = [
    ("accounts", "created_at"), ("accounts", "updated_at"),
    ("amcs", "created_at"), ("amcs", "updated_at"),
    ("asset_transactions", "created_at"), ("asset_types", "created_at"),
    ("ledgers", "created_at"), ("ledgers", "updated_at"),
    ("mf_transactions", "created_at"),
    ("mutual_funds", "created_at"), ("mutual_funds", "updated_at"),
    ("physical_assets", "created_at"), ("physical_assets", "updated_at"),
    ("transactions", "created_at"),
    ("users", "created_at"), ("users", "updated_at"),
]

# Rows for a pre-Alembic database. Every column is named, so the same SQL
# loads into both legacy shapes; the values exercise what adoption touches
# (a 'uk' ledger, an AMC timestamp, a budget).
LEGACY_ROWS = """
INSERT INTO users (user_id, full_name, username, email, hashed_password, created_at, updated_at)
VALUES (1, 'Alice', 'alice', 'alice@example.org', 'x', '2026-01-01 10:00', '2026-01-01 10:00');
INSERT INTO ledgers (ledger_id, user_id, name, currency_symbol, nav_service_type, created_at, updated_at)
VALUES (1, 1, 'UK', '£', 'uk', '2026-01-01 10:00', '2026-01-01 10:00'),
       (2, 1, 'India', '₹', 'india', '2026-01-01 10:00', '2026-01-01 10:00');
UPDATE users SET default_ledger_id = 1;
INSERT INTO accounts (account_id, ledger_id, name, type, subtype, opening_balance, balance,
                      net_balance, created_at, updated_at)
VALUES (1, 1, 'Current', 'asset', 'current_account', 0, 12.34, 12.34,
        '2026-01-01 10:00', '2026-01-01 10:00');
INSERT INTO categories (category_id, user_id, name, type, is_group)
VALUES (1, 1, 'Food', 'expense', false);
INSERT INTO transactions (transaction_id, account_id, category_id, credit, debit, date, is_split,
                          is_transfer, is_asset_transaction, is_mf_transaction, created_at)
VALUES (1, 1, 1, 12.34, 0, '2026-01-01 10:00', false, false, false, false, '2026-01-01 10:00');
INSERT INTO amcs (amc_id, ledger_id, name, created_at, updated_at)
VALUES (1, 2, 'HDFC', '2026-01-02 03:04:05', '2026-07-02 03:04:05');
INSERT INTO budgets (budget_id, user_id, ledger_id, category_id, period, amount, created_at, updated_at)
VALUES (1, 1, 1, 1, 'monthly', 100, '2026-01-01 10:00', '2026-01-01 10:00');
"""
LEGACY_ROW_COUNTS = {
    "users": 1, "ledgers": 2, "accounts": 1, "categories": 1, "transactions": 1,
    "amcs": 1, "budgets": 1,
}
# amcs.updated_at changes type when a create_all database is adopted; read as
# a plain timestamp it must be the same value before and after.
ROW_SELECT = {
    "amcs": "SELECT amc_id, ledger_id, name, notes, created_at, "
            "updated_at::timestamp AS updated_at FROM amcs",
}


# -- helpers ---------------------------------------------------------------------


def facts_of(database: str) -> dict:
    engine = create_engine(scratch_url(database), poolclass=NullPool)
    with engine.connect() as conn:
        return schema_facts(conn)


def revision_of(database: str) -> str | None:
    """The stamped revision, or None when there is no alembic_version table."""
    if scratch_sql(database, "SELECT to_regclass('public.alembic_version')")[0][0] is None:
        return None
    rows = scratch_sql(database, "SELECT version_num FROM alembic_version")
    return rows[0][0] if rows else ""


def rows_of(database: str) -> dict[str, list]:
    selects = " UNION ALL ".join(
        f"SELECT '{table}', to_jsonb(t)::text "
        f"FROM ({ROW_SELECT.get(table, f'SELECT * FROM {table}')}) t"
        for table in LEGACY_ROW_COUNTS
    )
    out: dict[str, list] = {table: [] for table in LEGACY_ROW_COUNTS}
    for table, row in scratch_sql(database, f"{selects} ORDER BY 1, 2"):
        out[table].append(row)
    return out


def head_revision() -> str:
    return ScriptDirectory.from_config(migrate._config()).get_current_head()


def pg_dump_schema(database: str) -> list[str] | None:
    """``pg_dump -s`` without what differs from run to run; None if there is no pg_dump."""
    try:
        binary = str(pg.find_bin_dir() / "pg_dump")
    except pg.PostgresNotFound:
        binary = shutil.which("pg_dump") or ""
    if not binary or not os.path.exists(binary):
        return None
    env = {**os.environ, "PGPASSWORD": ENV.password}
    proc = subprocess.run(
        [binary, "-s", "--no-owner", "--no-privileges", "--exclude-table=alembic_version",
         "-h", ENV.host, "-p", str(ENV.port), "-U", ENV.user, "-d", database],
        capture_output=True, text=True, env=env, timeout=60,
    )
    if proc.returncode != 0:  # for example a pg_dump older than the server
        return None
    return [
        line for line in proc.stdout.splitlines()
        if line and not line.startswith(("\\restrict", "\\unrestrict", "-- Dumped"))
    ]


@pytest.fixture(scope="module")
def templates():
    """The two legacy schemas, loaded once; tests copy them (CREATE DATABASE ... TEMPLATE)."""
    with contextlib.ExitStack() as stack:
        prod = stack.enter_context(scratch_database("tpl_prod"))
        scratch_sql(prod, PROD_SNAPSHOT.read_text())
        create_all = stack.enter_context(scratch_database("tpl_create_all"))
        scratch_sql(create_all, CREATE_ALL_SNAPSHOT.read_text())
        yield {"prod": prod, "create_all": create_all}


@pytest.fixture
def legacy(templates):
    """``legacy("prod" | "create_all", rows=True)``: a fresh copy of a legacy database."""
    with contextlib.ExitStack() as stack:

        def make(shape: str, rows: bool = True) -> str:
            database = stack.enter_context(scratch_database(shape, template=templates[shape]))
            if rows:
                scratch_sql(database, LEGACY_ROWS)
            return database

        yield make


@pytest.fixture
def empty():
    with scratch_database("empty") as database:
        yield database


@pytest.fixture(scope="module")
def head_facts(client):
    """Schema facts of the suite's own database, which is at head."""
    return facts_of(ENV.database)


# -- T1: the history and the suite's database -------------------------------------


def test_one_head_and_the_suite_database_is_at_it(head_facts):
    script = ScriptDirectory.from_config(migrate._config())
    assert len(script.get_heads()) == 1
    assert script.get_revision(BASELINE_REVISION).down_revision is None
    head = script.get_current_head()
    assert revision_of(ENV.database) == head
    assert check_at_head() == head
    # A second upgrade does nothing.
    assert upgrade_database() == f"at revision {head} (head); nothing to do"
    assert facts_of(ENV.database) == head_facts
    assert upgrade_database(check_only=True) == f"at revision {head} (head); nothing pending"


def test_revision_files_follow_the_rules():
    """Sequential ids, one linear history, no app imports, no downgrades."""
    script = ScriptDirectory.from_config(migrate._config())
    revisions = list(reversed(list(script.walk_revisions())))
    assert [r.revision for r in revisions] == [f"{n:04d}" for n in range(1, len(revisions) + 1)]
    assert [r.down_revision for r in revisions] == [None] + [r.revision for r in revisions[:-1]]
    for rev in revisions:
        source = Path(rev.path).read_text()
        assert Path(rev.path).name.startswith(rev.revision + "_")
        assert "from app" not in source and "import app" not in source, rev.path
        assert "raise NotImplementedError" in source.split("def downgrade()")[1], rev.path


# -- T2 and T3: the models and the migrations describe the same schema --------------


def test_models_match_the_migrations(client):
    """What ``alembic revision --autogenerate`` would still find. A model change
    without its revision (or the reverse) shows up here."""
    from app.database.connection import Base, engine

    with engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"compare_type": True, "compare_server_default": True}
        )
        found = set()
        for entry in compare_metadata(context, Base.metadata):
            for diff in entry if isinstance(entry, list) else [entry]:
                kind = diff[0]
                if kind in ("add_index", "remove_index"):
                    found.add((kind, diff[1].name))
                elif kind in ("add_table", "remove_table"):
                    found.add((kind, diff[1].name))
                elif kind in ("add_column", "remove_column"):
                    found.add((kind, diff[2], diff[3].name))
                elif kind.startswith("modify_"):
                    found.add((kind, diff[2], diff[3]))
                else:
                    found.add((kind, str(diff[1:])))
    assert found == set()


def test_a_database_built_from_the_models_has_the_head_schema(empty, head_facts):
    """Autogenerate does not see CHECK constraints, enum labels or sequences.
    The schema facts do. Column order is not compared: six tables keep the
    order history gave them."""
    from app.database.connection import Base

    engine = create_engine(scratch_url(empty), poolclass=NullPool)
    Base.metadata.create_all(bind=engine)
    # The audit function and its triggers exist only in the migrations.
    assert facts_of(empty)["other"] == []
    expected = {**head_facts, "other": []}
    assert diff_facts(facts_of(empty), expected, ignore_column_order=True) == []


# -- T4: revision 0001 is the production schema ---------------------------------------


def test_baseline_reproduces_the_production_schema(templates, empty):
    engine = create_engine(scratch_url(empty), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), BASELINE_REVISION)
    assert revision_of(empty) == BASELINE_REVISION

    built, production = facts_of(empty), facts_of(templates["prod"])
    assert diff_facts(built, production) == []
    assert built == production
    # The frozen signature the adoption compares against is that same schema.
    assert json.loads((migrate.MIGRATIONS_DIR / "legacy_baseline.json").read_text()) == production

    dump_built, dump_production = pg_dump_schema(empty), pg_dump_schema(templates["prod"])
    if dump_built is None or dump_production is None:
        pytest.skip("no usable pg_dump: schema facts compared, pg_dump -s output not")
    assert dump_built == dump_production
    assert len(dump_built) > 1000


def test_create_all_signature_is_the_frozen_create_all_schema(templates):
    frozen = json.loads((migrate.MIGRATIONS_DIR / "legacy_create_all_26.4.0.json").read_text())
    assert facts_of(templates["create_all"]) == frozen
    # And it is a different schema from production's, in the ways the plan lists.
    production = facts_of(templates["prod"])
    assert len(diff_facts(frozen, production, ignore_column_order=True)) == 38
    assert len(diff_facts(frozen, production)) == 44


# -- T5: adoption ----------------------------------------------------------------------


def test_production_shaped_database_is_adopted(legacy, head_facts):
    database = legacy("prod")
    before_rows = rows_of(database)

    said = upgrade_database(scratch_url(database), check_only=True)
    assert said.startswith(f"legacy schema matches baseline; would stamp {BASELINE_REVISION}; ")
    assert revision_of(database) is None  # --check wrote nothing

    done = upgrade_database(scratch_url(database))
    assert done == f"adopted the legacy schema as {BASELINE_REVISION}; now at {head_revision()}"
    assert revision_of(database) == head_revision()
    assert rows_of(database) == before_rows
    assert {t: len(r) for t, r in before_rows.items()} == LEGACY_ROW_COUNTS
    # Same schema as a database the migrations built from nothing, column order included.
    assert diff_facts(facts_of(database), head_facts) == []
    assert upgrade_database(scratch_url(database)).endswith("nothing to do")


def test_create_all_database_is_converged_and_adopted(legacy, head_facts):
    database = legacy("create_all")
    before_rows = rows_of(database)
    assert {t: len(r) for t, r in before_rows.items()} == LEGACY_ROW_COUNTS

    said = upgrade_database(scratch_url(database), check_only=True)
    assert said.startswith("legacy schema matches a 26.4.0 create_all database; would converge")
    assert revision_of(database) is None

    done = upgrade_database(scratch_url(database))
    assert done.startswith("converged the 26.4.0 create_all schema and adopted it as 0001")
    assert revision_of(database) == head_revision()
    assert rows_of(database) == before_rows
    # One history: it ends at the same schema as every other database. Only
    # the order of columns inside a table is what create_all made it.
    assert diff_facts(facts_of(database), head_facts, ignore_column_order=True) == []
    assert [d.split(":")[0] for d in diff_facts(facts_of(database), head_facts)] == [
        f"tables.{t}.column_order"
        for t in ("accounts", "ledgers", "mf_transactions", "mutual_funds", "transactions", "users")
    ]
    # The values the type changes touched.
    assert scratch_sql(database, "SELECT name, nav_service_type FROM ledgers ORDER BY 1") == [
        ("India", "india"), ("UK", "uk")]
    assert scratch_sql(
        database,
        "SELECT pg_typeof(updated_at)::text, updated_at::timestamp::text FROM amcs",
    ) == [("timestamp with time zone", "2026-07-02 03:04:05")]
    # The new constraints are live, and the defaults fill in.
    with pytest.raises(Exception, match="ledgers_nav_service_type_check"):
        scratch_sql(database, "UPDATE ledgers SET nav_service_type = 'mars'")
    with pytest.raises(Exception, match="budgets_amount_check"):
        scratch_sql(database, "UPDATE budgets SET amount = 0")
    scratch_sql(
        database,
        "INSERT INTO ledgers (ledger_id, user_id, name, currency_symbol, created_at, updated_at) "
        "VALUES (3, 1, 'Third', '$', now(), now())",
    )
    assert scratch_sql(
        database, "SELECT nav_service_type FROM ledgers WHERE name = 'Third'"
    ) == [("india",)]
    assert upgrade_database(scratch_url(database)).endswith("nothing to do")


def test_empty_legacy_databases_are_adopted_too(legacy, head_facts):
    for shape in ("prod", "create_all"):
        database = legacy(shape, rows=False)
        upgrade_database(scratch_url(database))
        assert revision_of(database) == head_revision()
        assert diff_facts(facts_of(database), head_facts, ignore_column_order=True) == []


def test_adoption_is_all_or_nothing(legacy, monkeypatch):
    """Converge, stamp and upgrade share one transaction: a failure in the last
    step leaves a create_all database exactly as it was."""
    database = legacy("create_all")
    before_rows, before_facts = rows_of(database), facts_of(database)

    def boom(config, revision):
        raise RuntimeError("a revision failed")

    monkeypatch.setattr(migrate.command, "upgrade", boom)
    with pytest.raises(RuntimeError, match="a revision failed"):
        upgrade_database(scratch_url(database))
    assert revision_of(database) is None
    assert facts_of(database) == before_facts
    assert rows_of(database) == before_rows


def test_create_all_database_that_cannot_converge_is_left_alone(legacy):
    """A budget the API could never have written (amount 0) breaks the CHECK."""
    database = legacy("create_all")
    scratch_sql(database, "UPDATE budgets SET amount = 0")
    before_facts = facts_of(database)
    with pytest.raises(MigrationError, match="budgets_amount_check"):
        upgrade_database(scratch_url(database))
    assert revision_of(database) is None
    assert facts_of(database) == before_facts


# -- revision 0002 -----------------------------------------------------------------------


# One row in every table 0002 touches, on top of LEGACY_ROWS.
ROWS_FOR_0002 = """
INSERT INTO asset_types (asset_type_id, ledger_id, name, unit_name, unit_symbol, created_at)
VALUES (1, 1, 'Gold', 'gram', 'g', '2026-01-03 10:00');
INSERT INTO physical_assets (physical_asset_id, ledger_id, asset_type_id, name, total_quantity,
                             average_cost_per_unit, latest_price_per_unit, current_value,
                             created_at, updated_at)
VALUES (1, 1, 1, 'Coins', 1, 5, 5, 5, '2026-01-03 10:00', '2026-01-04 10:00');
INSERT INTO asset_transactions (asset_transaction_id, ledger_id, physical_asset_id, transaction_type,
                                quantity, price_per_unit, total_amount, account_id,
                                financial_transaction_id, transaction_date, created_at)
VALUES (1, 1, 1, 'buy', 1, 5, 5, 1, 1, '2025-06-01 00:00', '2026-01-03 10:00');
INSERT INTO mutual_funds (mutual_fund_id, ledger_id, name, amc_id, total_units, average_cost_per_unit,
                          latest_nav, current_value, total_realized_gain, total_invested_cash,
                          external_cash_invested, created_at, updated_at)
VALUES (1, 2, 'Flexi', 1, 1, 5, 5, 5, 0, 5, 5, '2026-01-03 10:00', '2026-01-04 10:00');
INSERT INTO mf_transactions (mf_transaction_id, ledger_id, mutual_fund_id, transaction_type, units,
                             nav_per_unit, total_amount, amount_excluding_charges,
                             transaction_date, created_at)
VALUES (1, 2, 1, 'buy', 1, 5, 5, 5, '2025-07-01 00:00', '2026-01-03 10:00');
"""
TABLES_IN_0002 = sorted({table for table, _ in NOT_NULL_FROM_0002})


def all_rows(database: str) -> dict[str, list]:
    return {
        table: scratch_sql(database, f"SELECT to_jsonb(t)::text FROM {table} t ORDER BY 1")
        for table in TABLES_IN_0002
    }


@pytest.fixture
def at_0001(empty):
    """A database at revision 0001 (what 26.5.0 left behind), with rows."""
    engine = create_engine(scratch_url(empty), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), BASELINE_REVISION)
    scratch_sql(empty, LEGACY_ROWS)
    scratch_sql(empty, ROWS_FOR_0002)
    assert all(len(rows) >= 1 for rows in all_rows(empty).values())
    return empty


def test_0002_changes_the_schema_and_no_row(at_0001):
    before_rows, before_facts = all_rows(at_0001), facts_of(at_0001)
    said = upgrade_database(scratch_url(at_0001), check_only=True)
    assert said.startswith("at revision 0001; would upgrade to ")
    assert "pending: 0002" in said
    assert facts_of(at_0001) == before_facts

    engine = create_engine(scratch_url(at_0001), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0002")
    assert all_rows(at_0001) == before_rows
    assert set(diff_facts(facts_of(at_0001), before_facts)) == {
        f"tables.{table}.columns.{column}.nullable: found false, expected true"
        for table, column in NOT_NULL_FROM_0002
    } | {
        "tables.asset_transactions.indexes.idx_asset_transactions_financial_transaction_id: "
        "not expected",
        "enums.nav_service_type: missing",
    }


def test_0002_fills_missing_timestamps(at_0001):
    """A NULL takes the row's own date where it has one; a value that is there stays."""
    scratch_sql(
        at_0001,
        """
        UPDATE accounts SET created_at = NULL;
        UPDATE amcs SET updated_at = NULL;
        UPDATE amcs SET created_at = '2026-01-02 03:04:05';
        UPDATE users SET created_at = NULL, updated_at = NULL;
        UPDATE physical_assets SET updated_at = NULL;
        UPDATE transactions SET created_at = NULL;
        UPDATE asset_transactions SET created_at = NULL;
        UPDATE mf_transactions SET created_at = NULL;
        UPDATE asset_types SET created_at = NULL;
        """,
    )
    upgrade_database(scratch_url(at_0001))
    assert revision_of(at_0001) == head_revision()

    def one(sql: str) -> tuple:
        return scratch_sql(at_0001, sql)[0]

    assert one("SELECT created_at::text, updated_at::text FROM accounts") == (
        "2026-01-01 10:00:00", "2026-01-01 10:00:00")
    assert one("SELECT created_at::text, updated_at::timestamp::text FROM amcs") == (
        "2026-01-02 03:04:05", "2026-01-02 03:04:05")
    assert one("SELECT created_at::text, updated_at::text FROM physical_assets") == (
        "2026-01-03 10:00:00", "2026-01-03 10:00:00")
    assert one("SELECT created_at = date FROM transactions") == (True,)
    assert one("SELECT created_at::text FROM asset_transactions") == ("2025-06-01 00:00:00",)
    assert one("SELECT created_at::text FROM mf_transactions") == ("2025-07-01 00:00:00",)
    # Nothing to go by: the time of the upgrade, the same for both columns.
    assert one(
        "SELECT created_at = updated_at, now()::timestamp - created_at < interval '5 minutes' FROM users"
    ) == (True, True)
    assert one("SELECT now()::timestamp - created_at < interval '5 minutes' FROM asset_types") == (True,)
    # Untouched rows keep their two different values.
    assert one("SELECT created_at::text, updated_at::text FROM mutual_funds") == (
        "2026-01-03 10:00:00", "2026-01-04 10:00:00")


@pytest.mark.parametrize("shape", ["prod", "create_all"])
def test_legacy_database_goes_through_0002(legacy, shape, head_facts):
    """A 26.4.0 database or backup ends NOT NULL too; one with NULLs is filled."""
    database = legacy(shape)
    if shape == "prod":  # create_all databases could never hold a NULL here
        scratch_sql(database, "UPDATE transactions SET created_at = NULL")
    upgrade_database(scratch_url(database))
    assert scratch_sql(database, "SELECT created_at = date FROM transactions") == [(True,)]
    assert diff_facts(facts_of(database), head_facts, ignore_column_order=True) == []
    with pytest.raises(Exception, match="null value in column"):
        scratch_sql(database, "UPDATE transactions SET created_at = NULL")


def test_0002_failing_midway_changes_nothing(at_0001):
    """The last statement fails (something uses the enum type): fills, NOT NULLs
    and the index are rolled back with it, and the database stays at 0001."""
    scratch_sql(at_0001, "UPDATE accounts SET created_at = NULL")
    scratch_sql(at_0001, "CREATE TABLE extra (kind nav_service_type)")
    before_rows, before_facts = all_rows(at_0001), facts_of(at_0001)
    with pytest.raises(Exception, match="cannot drop type nav_service_type"):
        upgrade_database(scratch_url(at_0001))
    assert revision_of(at_0001) == BASELINE_REVISION
    assert facts_of(at_0001) == before_facts
    assert all_rows(at_0001) == before_rows


# -- revision 0003 -----------------------------------------------------------------------


def test_0003_recalculates_drifted_averages_and_nothing_else(at_0001):
    """Drifted funds get invested / units; funds that are right, sold out or
    without recorded invested cash stay as they are."""
    engine = create_engine(scratch_url(at_0001), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0002")
    scratch_sql(at_0001, """
        INSERT INTO mutual_funds (mutual_fund_id, ledger_id, name, amc_id, total_units, average_cost_per_unit,
                                  latest_nav, current_value, total_realized_gain, total_invested_cash,
                                  external_cash_invested, created_at, updated_at)
        SELECT id, 2, 'Fund ' || id, 1, units, average, 20, 0, 1.2345, invested, 5,
               '2026-01-01 10:00', '2026-01-01 10:00'
        FROM (VALUES (101, 1897.275, 65.7610, 124794.60), (102, 3, 33.3333, 100),
                     (103, 0, 7, 0), (104, 10, 12.5, 0)) v (id, units, average, invested)
    """)
    select = "SELECT to_jsonb(f) - 'average_cost_per_unit', average_cost_per_unit::text FROM mutual_funds f " \
             "WHERE mutual_fund_id > 100 ORDER BY mutual_fund_id"
    before = scratch_sql(at_0001, select)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0003")
    after = scratch_sql(at_0001, select)
    assert [row[0] for row in after] == [row[0] for row in before]
    assert [row[1] for row in after] == ["65.7757", "33.3333", "7.0000", "12.5000"]


# -- revision 0004 -----------------------------------------------------------------------


@pytest.fixture
def at_0003(at_0001):
    engine = create_engine(scratch_url(at_0001), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0003")
    return at_0001


def test_0004_adds_the_rules_and_changes_no_row(at_0003):
    before_rows, before_facts = rows_of(at_0003), facts_of(at_0003)
    engine = create_engine(scratch_url(at_0003), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0004")
    assert rows_of(at_0003) == before_rows
    assert set(diff_facts(facts_of(at_0003), before_facts)) == {
        f"tables.{name}: not expected" for name in (
            "transactions.constraints.transactions_one_side_check",
            "transactions.constraints.transactions_transfer_fields_check",
            "transactions.constraints.transactions_one_kind_check",
            "transactions.indexes.uq_transactions_transfer_leg",
            "transaction_splits.constraints.transaction_splits_amounts_check",
            "mf_transactions.constraints.mf_transactions_units_check",
            "asset_transactions.constraints.asset_transactions_quantity_check",
            "mutual_funds.constraints.mutual_funds_total_units_check",
            "physical_assets.constraints.physical_assets_total_quantity_check",
        )
    }


TRANSFER_ROWS = """INSERT INTO transactions (transaction_id, account_id, credit, debit, date, is_split,
    is_transfer, transfer_id, transfer_type, created_at)
    SELECT id, 1, 5, 0, now(), false, true, '00000000-0000-0000-0000-000000000001', 'source', now()
    FROM generate_series(50, 51) id"""


@pytest.mark.parametrize("change, said", [
    ("UPDATE transactions SET credit = 0", "transactions .*credit and debit.* Ids: 1\\."),
    ("UPDATE transactions SET is_transfer = true", "set together.* Ids: 1\\."),
    ("UPDATE transactions SET is_mf_transaction = true, is_asset_transaction = true", "only one of.* Ids: 1\\."),
    ("INSERT INTO transaction_splits (split_id, transaction_id, credit, debit) VALUES (7, 1, 0, -1)",
     "a split must not be negative.* Ids: 7\\."),
    ("UPDATE mf_transactions SET units = 0", "units must be above 0.* Ids: 1\\."),
    ("UPDATE asset_transactions SET quantity = 0", "quantity must be above 0.* Ids: 1\\."),
    ("UPDATE mutual_funds SET total_units = -1", "total_units must not be negative.* Ids: 1\\."),
    ("UPDATE physical_assets SET total_quantity = -1", "total_quantity must not be negative.* Ids: 1\\."),
    (TRANSFER_ROWS, "one source and one destination leg.* Ids: 50, 51\\."),
])
def test_0004_refuses_a_breaking_row_by_id(at_0003, change, said):
    """Startup and restore both stop here; the restore shows the message."""
    from app.routers import system_router

    scratch_sql(at_0003, change)
    before_rows, before_facts = rows_of(at_0003), facts_of(at_0003)
    with pytest.raises(system_router.OperationError, match=said):
        system_router._migrate_scratch(at_0003)
    assert revision_of(at_0003) == "0003"
    assert (rows_of(at_0003), facts_of(at_0003)) == (before_rows, before_facts)


# -- revision 0005 -----------------------------------------------------------------------


def test_0005_adds_one_table_and_nothing_else(at_0003):
    engine = create_engine(scratch_url(at_0003), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0004")
    before = facts_of(at_0003)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0005")
    assert set(diff_facts(facts_of(at_0003), before)) == {
        "tables.idempotency_keys: not expected",
        "sequences.idempotency_keys_id_seq: not expected",
    }


# -- revision 0006 -----------------------------------------------------------------------


def test_0006_adds_the_audit_log_and_changes_no_row(at_0003):
    engine = create_engine(scratch_url(at_0003), poolclass=NullPool)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0005")
    before_rows, before = rows_of(at_0003), facts_of(at_0003)
    with engine.begin() as conn:
        command.upgrade(migrate._config(conn), "0006")
    assert rows_of(at_0003) == before_rows
    after = facts_of(at_0003)
    assert [d.split(": found")[0] for d in diff_facts(after, before)] == [
        "other", "sequences.audit_log_audit_id_seq: not expected", "tables.audit_log: not expected"]
    assert [o.split()[0] for o in after["other"]] == ["function"] + ["trigger"] * 16
    assert scratch_sql(at_0003, "SELECT count(*) FROM audit_log") == [(0,)]


def test_loading_a_dump_does_not_write_to_the_audit_log(at_0001):
    """pg_dump creates triggers after it has loaded the rows, so a restore
    brings the log back as it was."""
    upgrade_database(scratch_url(at_0001))
    scratch_sql(at_0001, "UPDATE accounts SET notes = 'x'")
    log = scratch_sql(at_0001, "SELECT to_jsonb(a)::text FROM audit_log a")
    assert len(log) == 1
    if pg_dump_schema(at_0001) is None:
        pytest.skip("no usable pg_dump")
    try:
        binaries = pg.find_bin_dir()
    except pg.PostgresNotFound:
        pytest.skip("no PostgreSQL programs")
    login = ["-h", ENV.host, "-p", str(ENV.port), "-U", ENV.user]
    env = {**os.environ, "PGPASSWORD": ENV.password}
    sql = subprocess.run([str(binaries / "pg_dump"), "--no-owner", *login, "-d", at_0001],
                         capture_output=True, env=env, check=True, timeout=60).stdout
    with scratch_database("reloaded") as copy:
        subprocess.run([str(binaries / "psql"), "-q", "-v", "ON_ERROR_STOP=1", *login, "-d", copy],
                       input=sql, capture_output=True, env=env, check=True, timeout=60)
        assert scratch_sql(copy, "SELECT to_jsonb(a)::text FROM audit_log a") == log
        assert diff_facts(facts_of(copy), facts_of(at_0001)) == []
        scratch_sql(copy, "UPDATE accounts SET notes = 'y'")  # and it goes on logging
        assert scratch_sql(copy, "SELECT count(*) FROM audit_log") == [(2,)]


# -- T6 and T7: refusals -------------------------------------------------------------------


@pytest.mark.parametrize(
    "shape, change, expected",
    [
        ("prod", "ALTER TABLE accounts DROP COLUMN owner", "tables.accounts.columns.owner: missing"),
        ("create_all", "ALTER TABLE accounts DROP COLUMN owner", "tables.accounts.columns.owner: missing"),
        ("prod", "CREATE TABLE extra (id integer)", "tables.extra: not expected"),
        ("prod", "DROP TABLE api_tokens", "tables.api_tokens: missing"),
        ("prod", "ALTER TABLE budgets DROP CONSTRAINT budgets_amount_check",
         "tables.budgets.constraints.budgets_amount_check: missing"),
        ("prod", "ALTER TYPE transfer_type ADD VALUE 'both'",
         'enums.transfer_type: found ["source", "destination", "both"]'),
        ("prod", "ALTER TABLE tags ALTER COLUMN name TYPE varchar(60)",
         'tables.tags.columns.name.type: found "character varying(60)"'),
    ],
)
def test_legacy_database_with_another_schema_is_refused(legacy, shape, change, expected):
    database = legacy(shape)
    scratch_sql(database, change)
    before_rows, before_facts = rows_of(database), facts_of(database)
    for check_only in (True, False):
        with pytest.raises(SchemaMismatchError) as refused:
            upgrade_database(scratch_url(database), check_only=check_only)
        assert any(d.startswith(expected) for d in refused.value.differences), refused.value.differences
        assert "not one this Cashio can adopt" in str(refused.value)
    assert revision_of(database) is None  # nothing stamped
    assert facts_of(database) == before_facts
    assert rows_of(database) == before_rows


def test_database_from_a_newer_cashio_is_refused(legacy):
    database = legacy("prod")
    upgrade_database(scratch_url(database))
    scratch_sql(database, "UPDATE alembic_version SET version_num = '9999'")
    before_facts = facts_of(database)
    for check_only in (True, False):
        with pytest.raises(DatabaseNewerError, match="revision 9999.*made by a newer Cashio"):
            upgrade_database(scratch_url(database), check_only=check_only)
    assert revision_of(database) == "9999"
    assert facts_of(database) == before_facts


def test_app_refuses_to_start_on_a_database_that_is_not_at_head(legacy):
    """The lifespan check: it does not upgrade, it refuses."""
    database = legacy("prod", rows=False)
    engine = create_engine(scratch_url(database), poolclass=NullPool)
    with pytest.raises(MigrationError, match="is at no revision; this Cashio needs revision"):
        check_at_head(engine)
    assert revision_of(database) is None
    upgrade_database(scratch_url(database))
    assert check_at_head(engine) == head_revision()
    scratch_sql(database, "UPDATE alembic_version SET version_num = '9999'")
    with pytest.raises(MigrationError, match="is at 9999; this Cashio needs revision"):
        check_at_head(engine)


# -- T8: two starts at once -------------------------------------------------------------------


def test_two_processes_upgrading_one_empty_database(empty, head_facts):
    """Two backends starting together: the advisory lock makes one wait, and
    it then finds nothing to do. Processes, not threads: Alembic's ``op`` and
    ``context`` are process-wide."""
    env = {**os.environ, "POSTGRES_DB": empty}
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "app.database.migrate"],
            cwd=BACKEND_DIR, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(2)
    ]
    results = [(p.communicate(timeout=120), p.returncode) for p in procs]
    assert [code for _, code in results] == [0, 0], results
    said = sorted(out.strip().splitlines()[-1] for (out, _), _ in results)
    head = head_revision()
    assert said == [f"at revision {head} (head); nothing to do", f"built the schema at revision {head}"]
    assert revision_of(empty) == head
    assert facts_of(empty) == head_facts


def test_check_command_reports_and_exits_nonzero_on_a_refusal(legacy):
    database = legacy("prod", rows=False)
    scratch_sql(database, "ALTER TABLE tags DROP COLUMN name")
    proc = subprocess.run(
        [sys.executable, "-m", "app.database.migrate", "--check"],
        cwd=BACKEND_DIR, env={**os.environ, "POSTGRES_DB": database},
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 1
    assert proc.stderr.startswith("ERROR: The database has tables but no schema revision")
    assert "tables.tags.columns.name: missing" in proc.stderr
    assert revision_of(database) is None


# -- T9: no downgrades ------------------------------------------------------------------------


def test_downgrade_is_refused_and_changes_nothing(empty):
    upgrade_database(scratch_url(empty))
    before = facts_of(empty)
    engine = create_engine(scratch_url(empty), poolclass=NullPool)
    with engine.connect() as conn:
        with pytest.raises(NotImplementedError, match="not reversible"):
            command.downgrade(migrate._config(conn), "base")
        conn.rollback()
    assert revision_of(empty) == head_revision()
    assert facts_of(empty) == before and len(before["tables"]) == 19


# -- T10: the restore's migrate step -------------------------------------------------------------


def test_restore_upgrades_the_scratch_copy_or_refuses_it(legacy):
    """``run_restore`` calls these on the scratch database, before the swap, so
    a refusal leaves the live database untouched. (The whole restore, with
    pg_dump and the database swap, is in the manual release matrix.)"""
    from app.routers import system_router
    from app.routers.system_router import OperationError

    settings = system_router._db_settings()
    head = head_revision()

    # A backup from before Alembic, in either shape: adopted.
    for shape in ("prod", "create_all"):
        database = legacy(shape)
        assert system_router._validate_scratch(settings, database)["users"] == 1
        assert f"now at {head}" in system_router._migrate_scratch(database)
        system_router._check_scratch_schema(settings, database)
        assert revision_of(database) == head

    # A backup that already carries its revision.
    assert system_router._migrate_scratch(database).endswith("nothing to do")

    # A backup from a newer Cashio.
    scratch_sql(database, "UPDATE alembic_version SET version_num = '9999'")
    with pytest.raises(OperationError, match="made by a newer Cashio than this one"):
        system_router._migrate_scratch(database)

    # A pre-Alembic backup with some other schema.
    database = legacy("prod")
    scratch_sql(database, "ALTER TABLE accounts DROP COLUMN owner")
    with pytest.raises(OperationError, match="schema cannot be upgraded.*accounts.columns.owner: missing"):
        system_router._migrate_scratch(database)
    assert revision_of(database) is None

    # Not a Cashio database at all: stopped before the migrate step.
    scratch_sql(database, "DROP TABLE transactions CASCADE")
    with pytest.raises(OperationError, match="not a Cashio database: missing tables transactions"):
        system_router._validate_scratch(settings, database)


def test_restore_schema_check_names_what_is_missing(legacy):
    from app.routers import system_router
    from app.routers.system_router import OperationError

    database = legacy("prod")
    upgrade_database(scratch_url(database))
    scratch_sql(database, "DROP TABLE api_tokens; ALTER TABLE tags DROP COLUMN name")
    with pytest.raises(OperationError, match="missing: api_tokens, tags.name"):
        system_router._check_scratch_schema(system_router._db_settings(), database)

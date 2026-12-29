"""Fixtures for the Cashio backend test suite.

Order matters at the top of this file: ``tests.support.env`` puts the test
database settings into ``os.environ`` before anything imports ``app``, which
builds its settings and its engine at import time.
"""

import sys

import pytest

from tests.support import env  # first: sets os.environ for the app
from tests.support import factories, pg, replay
from tests.support.db import close_shared_db, create_schema, shared_db
from tests.support.env import ENV
from tests.support.integrity import guard_problems

_cluster: pg.TempPostgres | None = None


def _needs_database(config) -> bool:
    option = config.option
    return not (
        getattr(option, "collectonly", False)
        or getattr(option, "showfixtures", False)
        or getattr(option, "show_fixtures_per_test", False)
        or getattr(option, "markers", False)
    )


def pytest_sessionstart(session):
    global _cluster
    if env.ERROR is not None:
        pytest.exit(f"cashio tests: {env.ERROR}", returncode=2)
    if ENV.mode != "temp" or not _needs_database(session.config):
        return
    try:
        cluster = pg.TempPostgres(ENV)
    except pg.PostgresNotFound as exc:
        pytest.exit(str(exc), returncode=2)
    pg.sweep_stale(cluster.bin_dir)
    if cluster.keep:
        env.keep_tmp_dir()
    _cluster = cluster
    try:
        cluster.start()
    except Exception as exc:
        cluster.stop()
        pytest.exit(f"cashio tests: could not start the test Postgres: {exc}", returncode=2)


def pytest_sessionfinish(session, exitstatus):
    global _cluster
    if ENV is not None and ENV.mode == "external" and "app.database.connection" in sys.modules:
        try:
            replay.drop_schemas(shared_db())  # a temp cluster is thrown away whole
        except Exception:
            pass  # the database went away; nothing left to tidy
    close_shared_db()
    if "app.database.connection" in sys.modules:
        sys.modules["app.database.connection"].engine.dispose()
    if _cluster is not None:
        _cluster.stop()
        _cluster = None
    env.remove_tmp_dir()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    setattr(item, f"rep_{report.when}", report)
    return report


# -- session ---------------------------------------------------------------


@pytest.fixture(scope="session")
def client():
    """The app under test, once per session, with its side effects switched off.

    - bcrypt at 4 rounds: creating a user costs about a millisecond, not 250;
    - the login rate limiter disabled (test_auth.py re-enables it for one test);
    - the NAV fetchers fail loudly: no test may reach the network;
    - the scheduler is off through SCHEDULER_ENABLED=false.
    ``raise_server_exceptions`` stays on, so an unhandled exception in a
    request fails the test instead of becoming a quiet 500.
    """
    import bcrypt
    from fastapi.testclient import TestClient

    from app.main import app
    from app.rate_limit import limiter
    from app.services.nav_service import NavService
    from app.services.yahoo_nav_service import YahooNavService

    async def _no_network(codes):
        raise AssertionError(f"a test tried to fetch NAVs from the network: {codes}")

    real_gensalt = bcrypt.gensalt
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bcrypt, "gensalt", lambda *args, **kwargs: real_gensalt(rounds=4))
        patch.setattr(NavService, "fetch_nav_bulk", staticmethod(_no_network))
        patch.setattr(YahooNavService, "fetch_nav_bulk", staticmethod(_no_network))
        patch.setattr(limiter, "enabled", False)
        create_schema()
        with TestClient(app) as test_client:
            yield test_client


@pytest.fixture(scope="session")
def db(client):
    """SQL access for assertions and for planting rows (see tests/support/db.py)."""
    return shared_db()


# -- per test --------------------------------------------------------------


def _reset_process_state() -> None:
    """State the app keeps in module globals, put back after every test."""
    from app.maintenance import maintenance
    from app.rate_limit import limiter
    from app.routers import system_router

    limiter.reset()
    limiter.enabled = False
    maintenance.end()
    system_router.restore_status = system_router.RestoreState(
        state="idle", message="No operation in progress"
    )


@pytest.fixture(autouse=True)
def _isolate(request, db):
    """Every test starts on empty tables with ids restarted. Every request
    commits its own transaction, so rolling a test back is not possible;
    emptying the tables is (see ``Db.reset``).

    A module marked ``shared_db`` builds its data once (module fixture) and
    its tests only read, so the per-test reset is skipped there.
    """
    if request.node.get_closest_marker("shared_db") is None:
        db.reset()
        replay.start_test(db)
    else:
        replay.poison()
    yield
    _reset_process_state()


@pytest.fixture(autouse=True)
def _integrity_guard(request, _isolate):
    """After every test that passed, the integrity report of every ledger must
    show no error and exactly the warnings the test declared with
    ``@pytest.mark.expect_warnings(code=count)``.

    Skipped when the test body failed (so an expected failure stays one) and
    for ``no_integrity_guard`` tests, which plant faults on purpose.
    """
    yield
    report = getattr(request.node, "rep_call", None)
    if report is None or not report.passed:
        return
    if request.node.get_closest_marker("no_integrity_guard") is not None:
        return
    expected: dict[str, int] = {}
    for marker in request.node.iter_markers("expect_warnings"):
        expected.update(marker.kwargs)
    problems = guard_problems(expected)
    assert not problems, "integrity guard:\n  " + "\n  ".join(problems)


# -- worlds ----------------------------------------------------------------
# Built through the API the first time, replayed from a copy of those rows
# afterwards (tests/support/replay.py).


@pytest.fixture
def world(client, _isolate):
    """alice with a UK ledger: Current (asset, opening 1000), Savings, Card
    (liability), and categories Salary, Living > Groceries and Utilities,
    Bank fees, Investment charges."""
    return replay.step("world", lambda: factories.build_world(client))


@pytest.fixture
def world2(world):
    """``world`` plus an India ledger with one account (cross-ledger cases)."""
    return replay.step("india", lambda: factories.add_india(world), world)


@pytest.fixture
def bob_world(client, _isolate):
    """A second user with his own ledger, account and categories."""
    return replay.step("bob", lambda: factories.build_bob(client))


@pytest.fixture
def mf_world(world):
    """``world`` plus Broker cash (opening 5000), an AMC and funds A and B."""
    return replay.step("funds", lambda: factories.add_funds(world), world)


@pytest.fixture
def asset_world(world):
    """``world`` plus a Gold asset type and one gold asset."""
    return replay.step("gold", lambda: factories.add_gold(world), world)


@pytest.fixture
def full_world(mf_world, client):
    """Everything at once: ``mf_world`` plus the India ledger, the gold asset
    and, as ``.bob``, the second user."""
    world = replay.step("india", lambda: factories.add_india(mf_world), mf_world)
    world = replay.step("gold", lambda: factories.add_gold(world), world)
    bob = replay.step("bob", lambda: factories.build_bob(client))
    world.bob = bob
    return world


@pytest.fixture
def short_lock_wait():
    """New connections give up on a lock after 200 ms instead of 5 s."""
    from sqlalchemy import event

    from app.database.connection import engine

    def shorten(dbapi_conn, record, proxy):
        with dbapi_conn.cursor() as cur:
            cur.execute("SET lock_timeout = 200")
        dbapi_conn.commit()

    event.listen(engine, "checkout", shorten)
    yield
    event.remove(engine, "checkout", shorten)
    engine.dispose()

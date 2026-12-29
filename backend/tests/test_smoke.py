"""The harness itself: right database, side effects off, app answers."""

import asyncio

import pytest

from tests.support.db import table_names
from tests.support.env import ENV


def test_database_is_a_throwaway_test_database(db):
    name = db.scalar("SELECT current_database()")
    assert name.startswith("cashio_test")
    assert name == ENV.database

    from app.repositories.settings import settings

    assert settings.POSTGRES_DB == name
    assert settings.POSTGRES_PORT == ENV.port


def test_all_model_tables_exist(db):
    expected = {
        "users", "refresh_tokens", "api_tokens", "idempotency_keys", "ledgers", "accounts", "categories",
        "transactions", "transaction_splits", "tags", "transaction_tags", "asset_types",
        "physical_assets", "asset_transactions", "amcs", "mutual_funds", "budgets",
        "mf_transactions", "audit_log",
    }
    assert set(table_names()) == expected
    in_db = {
        row["table_name"]
        for row in db.all(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
    }
    assert expected <= in_db


def test_scheduler_is_off_and_limiter_disabled(client):
    from app.rate_limit import limiter
    from app.repositories.settings import settings
    from app.scheduler import scheduler

    assert settings.SCHEDULER_ENABLED is False
    assert scheduler.running is False
    assert scheduler.get_jobs() == []
    assert limiter.enabled is False


def test_nav_fetchers_refuse_to_touch_the_network(client):
    from app.services.nav_fetch_helpers import fetcher_for

    for nav_type in ("india", "uk"):
        with pytest.raises(AssertionError, match="network"):
            asyncio.run(fetcher_for(nav_type)(["VWRL.L"]))


def test_health_and_sysinfo_answer(client):
    from app.version import __version__

    assert client.get("/api/health").json() == {"status": "healthy"}
    info = client.get("/api/sysinfo").json()
    assert info["api_version"] == __version__


def test_tables_start_empty_and_users_are_cheap(client, db):
    assert db.count("users") == 0
    # 4-round bcrypt: the hash prefix carries the cost factor.
    from tests.support.factories import create_user

    create_user(client, "carol")
    assert db.scalar("SELECT hashed_password FROM users").startswith("$2b$04$")

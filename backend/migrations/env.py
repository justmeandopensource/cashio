"""Alembic environment for Cashio.

- The connection comes from ``config.attributes["connection"]`` when
  ``app.database.migrate`` drives the run (startup, restore, tests); the bare
  ``alembic`` command line opens its own from the app settings.
- No ``fileConfig``: it would switch off the app's structlog loggers when the
  migrations run in-process.
- The whole run is one transaction, under an advisory lock.
"""

from alembic import context
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from app.database.connection import Base
from app.database.migrate import MIGRATION_LOCK_ID
from app.models import model  # noqa: F401  (registers the tables on Base.metadata)
from app.repositories.settings import settings

config = context.config
target_metadata = Base.metadata

CONFIGURE = dict(
    target_metadata=target_metadata,
    compare_type=True,
    compare_server_default=True,
    transaction_per_migration=False,
)


def run_migrations_offline() -> None:
    """``alembic upgrade <range> --sql``: print the SQL instead of running it."""
    context.configure(
        url=settings.SQLALCHEMY_DATABASE_URL,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **CONFIGURE,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection) -> None:
    # Configure before anything is executed: if the connection is already in
    # a transaction (app.database.migrate started one), Alembic leaves the
    # commit to the caller; otherwise begin_transaction() commits at the end.
    context.configure(connection=connection, **CONFIGURE)
    with context.begin_transaction():
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    # The URL goes straight to create_engine, never through set_main_option:
    # configparser would mangle a '%' in the password.
    engine = create_engine(settings.SQLALCHEMY_DATABASE_URL, poolclass=NullPool)
    with engine.connect() as connection:
        _run(connection)
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

"""Test environment, decided once at conftest import.

This module must be imported before anything from ``app``: the app builds its
``Settings`` and its SQLAlchemy engine at import time, from ``os.environ``.
Environment variables win over any ``.env`` file, so the developer's real
database settings cannot leak into a test run.

Two modes:
- default: a throwaway Postgres cluster under a temp dir, listening on
  127.0.0.1:<free port> (started by ``tests.support.pg`` at session start);
- ``TEST_DATABASE_URL`` set: use that database (CI service container, or a
  disposable container on another host port). Its ``public`` schema is
  dropped and recreated at session start.

Either way the database name must start with ``cashio_test`` and the host
must be loopback, or the run is refused.
"""

import atexit
import os
import secrets
import shutil
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

DB_NAME_PREFIX = "cashio_test"
TMP_PREFIX = "cashio-pgtest-"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
# Fixed and obviously not a real key; must not be one of the refused placeholders.
TEST_SECRET_KEY = "cashio-test-suite-secret-key-not-for-any-real-deployment"


class UnsafeTestDatabase(RuntimeError):
    """The configured database is not one the suite is allowed to wipe."""


@dataclass(frozen=True)
class SuiteEnv:
    mode: str  # "temp" (own cluster) or "external" (TEST_DATABASE_URL)
    user: str
    password: str
    host: str
    port: int
    database: str
    tmp_dir: Path  # cluster data (temp mode), backups, password file

    @property
    def data_dir(self) -> Path:
        return self.tmp_dir / "data"

    @property
    def backup_dir(self) -> Path:
        return self.tmp_dir / "backups"

    def dsn(self, database: str | None = None) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "dbname": database or self.database,
            "connect_timeout": 10,
        }


def check_safe(database: str, host: str) -> None:
    """Refuse anything that could be a real Cashio database."""
    if not database.startswith(DB_NAME_PREFIX):
        raise UnsafeTestDatabase(
            f"Refusing to run tests against database {database!r}: the name must "
            f"start with {DB_NAME_PREFIX!r}. The suite truncates every table."
        )
    if host not in LOOPBACK_HOSTS and os.environ.get("CASHIO_TEST_ALLOW_REMOTE_DB") != "1":
        raise UnsafeTestDatabase(
            f"Refusing to run tests against host {host!r}: only loopback is allowed. "
            "Set CASHIO_TEST_ALLOW_REMOTE_DB=1 to override for a disposable database."
        )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _from_url(url: str) -> dict:
    parts = urlsplit(url)
    if not parts.scheme.startswith("postgres"):
        raise UnsafeTestDatabase(f"TEST_DATABASE_URL must be a postgresql:// URL, got {url!r}")
    database = unquote(parts.path.lstrip("/"))
    host = parts.hostname or ""
    check_safe(database, host)
    return {
        "mode": "external",
        "user": unquote(parts.username or ""),
        "password": unquote(parts.password or ""),
        "host": host,
        "port": parts.port or 5432,
        "database": database,
    }


def _build() -> SuiteEnv:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        fields = _from_url(url)  # refuses before anything is created
    else:
        fields = {
            "mode": "temp",
            "user": "cashio_test",
            "password": secrets.token_hex(16),
            "host": "127.0.0.1",
            "port": _free_port(),
            "database": "cashio_test",
        }
    tmp_dir = Path(tempfile.mkdtemp(prefix=TMP_PREFIX))
    # The stale sweep in tests.support.pg removes dirs whose owner is dead.
    (tmp_dir / "owner.pid").write_text(str(os.getpid()))
    return SuiteEnv(tmp_dir=tmp_dir, **fields)


def _export(env: SuiteEnv) -> None:
    env.backup_dir.mkdir(parents=True, exist_ok=True)
    os.environ.update(
        {
            "POSTGRES_USER": env.user,
            "POSTGRES_PASSWORD": env.password,
            "POSTGRES_DB": env.database,
            "POSTGRES_HOST": env.host,
            "POSTGRES_PORT": str(env.port),
            "SECRET_KEY": TEST_SECRET_KEY,
            "ALGORITHM": "HS256",
            # Long-lived: the world fixtures reuse one token per user for the
            # whole session, and a laptop suspend or a pause in a debugger
            # must not turn into a wall of 401s.
            "ACCESS_TOKEN_EXPIRE_MINUTES": "525600",
            "REFRESH_TOKEN_EXPIRE_DAYS": "7",
            # Gate tests monkeypatch settings.REGISTRATION_ENABLED.
            "REGISTRATION_ENABLED": "true",
            "SCHEDULER_ENABLED": "false",
            "LOG_LEVEL": "WARNING",
            "LOG_FORMAT": "console",
            "BACKUP_DIR": str(env.backup_dir),
            "ALLOWED_ORIGINS": '["http://testserver"]',
            "DOMAIN": "localhost",
        }
    )


_keep_tmp_dir = False


def keep_tmp_dir() -> None:
    """CASHIO_TEST_KEEP_PG=1: the cluster stays up, so its directory must too."""
    global _keep_tmp_dir
    _keep_tmp_dir = True


def remove_tmp_dir() -> None:
    if ENV is not None and not _keep_tmp_dir:
        shutil.rmtree(ENV.tmp_dir, ignore_errors=True)


# ENV is None (and ERROR says why) when the configured database was refused;
# conftest then stops the session before any test or app import runs.
ENV: SuiteEnv | None = None
ERROR: str | None = None
try:
    ENV = _build()
except UnsafeTestDatabase as exc:
    ERROR = str(exc)
else:
    _export(ENV)
    # Whatever happens next (--help, a collection error, a crash), the
    # directory does not outlive the process.
    atexit.register(remove_tmp_dir)

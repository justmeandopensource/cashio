"""A throwaway Postgres cluster for the test session.

``initdb`` into a temp dir, ``pg_ctl start`` on 127.0.0.1:<free port> with
durability switched off, and ``pg_ctl stop`` + ``rmtree`` at the end. About
a second to start. Not used when ``TEST_DATABASE_URL`` is set.

Binary lookup: ``CASHIO_TEST_PG_BIN``, then PATH, then ``pg_config --bindir``,
then ``/usr/lib/postgresql/*/bin``.
"""

import atexit
import glob
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import psycopg2

from tests.support.env import TMP_PREFIX, SuiteEnv

# Durability off: the cluster is thrown away, speed matters. The timeouts turn
# a leaked transaction or lock into a fast failure instead of a hang.
SERVER_SETTINGS = {
    "fsync": "off",
    "synchronous_commit": "off",
    "full_page_writes": "off",
    "autovacuum": "off",
    "lock_timeout": "10s",
    "statement_timeout": "30s",
    "idle_in_transaction_session_timeout": "60s",
}

HINT = """\
Could not find the Postgres server binaries (initdb, pg_ctl).

The test suite starts its own throwaway Postgres 18. Either:
  - run ./run-tests from inside the Nix dev shell (`nix develop`), which puts
    postgresql_18 on PATH;
  - or point CASHIO_TEST_PG_BIN at a Postgres bin directory, for example
      CASHIO_TEST_PG_BIN="$(nix build --no-link --print-out-paths 'nixpkgs#postgresql_18^out')/bin" ./run-tests
    (macOS: CASHIO_TEST_PG_BIN="$(brew --prefix postgresql@18)/bin");
  - or set TEST_DATABASE_URL to a disposable database whose name starts with
    cashio_test, for example a postgres:18 container:
      TEST_DATABASE_URL=postgresql://cashio_test:pw@127.0.0.1:55432/cashio_test ./run-tests
"""


class PostgresNotFound(RuntimeError):
    pass


def find_bin_dir() -> Path:
    candidates: list[Path] = []
    explicit = os.environ.get("CASHIO_TEST_PG_BIN")
    if explicit:
        candidates.append(Path(explicit))
    on_path = shutil.which("initdb")
    if on_path:
        candidates.append(Path(on_path).resolve().parent)
    pg_config = shutil.which("pg_config")
    if pg_config:
        try:
            out = subprocess.run(
                [pg_config, "--bindir"], capture_output=True, text=True, timeout=10
            )
            if out.returncode == 0 and out.stdout.strip():
                candidates.append(Path(out.stdout.strip()))
        except (OSError, subprocess.TimeoutExpired):
            pass
    candidates += [Path(p) for p in sorted(glob.glob("/usr/lib/postgresql/*/bin"), reverse=True)]
    for directory in candidates:
        if (directory / "initdb").is_file() and (directory / "pg_ctl").is_file():
            return directory
    if explicit:
        raise PostgresNotFound(
            f"CASHIO_TEST_PG_BIN={explicit!r} has no initdb and pg_ctl.\n\n{HINT}"
        )
    raise PostgresNotFound(HINT)


def _major_version(bin_dir: Path) -> int:
    out = subprocess.run(
        [str(bin_dir / "initdb"), "--version"], capture_output=True, text=True, timeout=10
    ).stdout
    # "initdb (PostgreSQL) 18.1"
    try:
        return int(out.strip().split()[-1].split(".")[0])
    except (IndexError, ValueError):
        return 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def sweep_stale(bin_dir: Path | None) -> list[str]:
    """Remove temp dirs left by runs that were killed before they could clean up.

    A dir is stale when the pytest process that made it is gone. If its
    postmaster is still running (pytest was SIGKILLed), stop it first.
    """
    removed = []
    for path in glob.glob(os.path.join(tempfile.gettempdir(), TMP_PREFIX + "*")):
        directory = Path(path)
        owner = _read_pid(directory / "owner.pid")
        if owner is None or _pid_alive(owner):
            continue
        data = directory / "data"
        postmaster = _read_pid(data / "postmaster.pid")
        if postmaster is not None and _pid_alive(postmaster):
            if bin_dir is None:
                continue
            subprocess.run(
                [str(bin_dir / "pg_ctl"), "-D", str(data), "-m", "immediate", "-w", "-t", "20", "stop"],
                capture_output=True,
            )
            if _pid_alive(postmaster):
                continue
        shutil.rmtree(directory, ignore_errors=True)
        removed.append(path)
    return removed


class TempPostgres:
    def __init__(self, env: SuiteEnv):
        self.env = env
        self.bin_dir = find_bin_dir()
        self.started = False
        self.keep = os.environ.get("CASHIO_TEST_KEEP_PG") == "1"

    def _run(self, *args: str, what: str) -> None:
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"{what} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
            )

    def start(self) -> None:
        env, data = self.env, self.env.data_dir
        pwfile = env.tmp_dir / "pwfile"
        pwfile.write_text(env.password + "\n")
        pwfile.chmod(0o600)
        initdb = [
            str(self.bin_dir / "initdb"),
            "-D", str(data),
            "-U", env.user,
            "--auth-local=trust",
            "--auth-host=scram-sha-256",
            f"--pwfile={pwfile}",
            "--locale=C",
            "-E", "UTF8",
            "--no-sync",
        ]
        if _major_version(self.bin_dir) >= 18:
            initdb.append("--no-data-checksums")
        self._run(*initdb, what="initdb")

        settings = {
            "listen_addresses": env.host,
            "port": str(env.port),
            "unix_socket_directories": str(env.tmp_dir),
            **SERVER_SETTINGS,
        }
        options = " ".join(f"-c {key}={value}" for key, value in settings.items())
        atexit.register(self.stop)  # fallback if pytest_sessionfinish never runs
        self.started = True
        self._run(
            str(self.bin_dir / "pg_ctl"),
            "-D", str(data),
            "-l", str(env.tmp_dir / "postgres.log"),
            "-o", options,
            "-w", "-t", "60",
            "start",
            what="pg_ctl start",
        )
        conn = psycopg2.connect(**env.dsn("postgres"))
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(f'CREATE DATABASE "{env.database}"')
        finally:
            conn.close()

    def psql_command(self) -> str:
        env = self.env
        return f"{self.bin_dir / 'psql'} -h {env.tmp_dir} -p {env.port} -U {env.user} {env.database}"

    def stop(self) -> None:
        if not self.started:
            return
        self.started = False
        if self.keep:
            # Without an owner the stale sweep of a later run leaves it alone.
            (self.env.tmp_dir / "owner.pid").unlink(missing_ok=True)
            print(
                "\n[cashio tests] CASHIO_TEST_KEEP_PG=1: cluster left running.\n"
                f"  connect: {self.psql_command()}\n"
                f"  stop:    {self.bin_dir / 'pg_ctl'} -D {self.env.data_dir} -m immediate stop"
                f" && rm -rf {self.env.tmp_dir}"
            )
            return
        subprocess.run(
            [str(self.bin_dir / "pg_ctl"), "-D", str(self.env.data_dir),
             "-m", "immediate", "-w", "-t", "30", "stop"],
            capture_output=True,
        )

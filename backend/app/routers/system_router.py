import contextlib
import gzip
import platform
import os
import re
import subprocess
import shutil
import threading
import time
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import List, Literal

import psycopg2
import structlog
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File
from fastapi.responses import FileResponse
from psycopg2 import sql as pgsql
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.version import __version__
from app.database.connection import Base, SessionLocal, engine, get_db
from app.database.migrate import DatabaseNewerError, MigrationError, upgrade_database
from app.maintenance import maintenance
from app.security.user_security import get_current_user, get_current_user_jwt
from app.schemas.user_schema import User
from app.repositories.settings import settings
from app.services.auto_nav_update_service import (
    get_last_run_state,
    trigger_manual_run,
)

system_router = APIRouter(prefix="/api")

logger = structlog.get_logger()

BACKUP_DIR = settings.BACKUP_DIR
if not os.path.exists(BACKUP_DIR):
    os.makedirs(BACKUP_DIR)

MAX_BACKUPS = getattr(settings, 'MAX_BACKUPS', 50)
BACKUP_RETENTION_DAYS = getattr(settings, 'BACKUP_RETENTION_DAYS', 0)

# pg_dump writes this comment at the very end of a complete plain-format dump.
DUMP_TRAILER = b"-- PostgreSQL database dump complete"
MAX_SQL_BYTES = 1024 ** 3
REQUIRED_TABLES = ("users", "ledgers", "accounts", "categories", "transactions")
_CONNECT_META = re.compile(rb"(?m)^\\(?:connect|c)(?:\s|$)")

# One backup or restore at a time. Acquired by the endpoint, released by the worker.
_op_lock = threading.Lock()


class OperationError(Exception):
    """A backup or restore failure whose message is safe to show in the UI."""


@dataclass
class RestoreState:
    state: Literal["idle", "backing_up", "backup_failed", "restoring", "restore_complete", "restore_failed"]
    message: str = ""
    filename: str | None = None
    error: str | None = None
    pre_restore_backup: str | None = None


restore_status = RestoreState(state="idle", message="No operation in progress")


def _db_settings() -> dict:
    return {
        "host": settings.POSTGRES_HOST,
        "port": settings.POSTGRES_PORT,
        "user": settings.POSTGRES_USER,
        "password": settings.POSTGRES_PASSWORD,
        "db": settings.POSTGRES_DB,
    }


def _pg_env(s: dict) -> dict:
    env = os.environ.copy()
    env["PGPASSWORD"] = s["password"]
    env["PGCONNECT_TIMEOUT"] = "10"
    env["PGAPPNAME"] = "cashio-restore"
    return env


def _err(b: bytes | None) -> str:
    return (b or b"").decode(errors="replace").strip()[:1500] or "no error output"


def _validate_sql_identifier(name: str) -> bool:
    """Validate SQL identifiers to prevent injection."""
    return bool(re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', name)) and len(name) <= 63


@contextlib.contextmanager
def _admin_conn(s: dict, dbname: str = "postgres", autocommit: bool = True):
    conn = psycopg2.connect(
        host=s["host"], port=s["port"], user=s["user"], password=s["password"],
        dbname=dbname, connect_timeout=10, application_name="cashio-restore",
    )
    conn.autocommit = autocommit
    try:
        yield conn
    finally:
        conn.close()  # closing without commit rolls back


def _database_exists(conn, name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
        return cur.fetchone() is not None


def _matching_databases(conn, live: str, kind: str) -> list[str]:
    """Databases named <live>_<kind>_YYYYMMDD_HHMMSS, oldest first."""
    pattern = re.compile(rf"{re.escape(live)}_{kind}_\d{{8}}_\d{{6}}")
    with conn.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database")
        return sorted(n for (n,) in cur.fetchall() if pattern.fullmatch(n))


def _drop_databases(conn, names: list[str]) -> None:
    with conn.cursor() as cur:
        for name in names:
            cur.execute(pgsql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(pgsql.Identifier(name)))
            logger.info("restore_dropped_database", database=name)


def _dump_database(s: dict, dest_path: str) -> None:
    """pg_dump the live database to a gzip file, written atomically."""
    cmd = [
        "pg_dump",
        "-h", s["host"],
        "-p", str(s["port"]),
        "-U", s["user"],
        "-d", s["db"],
        "-F", "p",  # Plain SQL format
        "--no-owner",
        "--no-acl",
        "--no-privileges",
    ]
    try:
        proc = subprocess.run(cmd, env=_pg_env(s), capture_output=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OperationError(f"pg_dump could not run: {e}.") from e
    if proc.returncode != 0:
        raise OperationError(f"pg_dump failed (exit {proc.returncode}): {_err(proc.stderr)}")
    if DUMP_TRAILER not in proc.stdout[-4096:]:
        raise OperationError("pg_dump output is incomplete: the completion marker is missing.")

    part = dest_path + ".part"
    try:
        with open(part, "wb") as f:
            f.write(gzip.compress(proc.stdout))
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, dest_path)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.remove(part)
        raise OperationError(f"Could not write backup file: {e}.") from e


def _read_dump(path: str) -> bytes:
    """Decompress a backup and check it is a complete, single-database dump."""
    buf = bytearray()
    try:
        with gzip.open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                buf += chunk
                if len(buf) > MAX_SQL_BYTES:
                    raise OperationError("The backup is larger than 1 GiB when decompressed.")
    except (OSError, EOFError, zlib.error) as e:
        raise OperationError(f"The backup file is not a valid gzip file: {e}.") from e
    if DUMP_TRAILER not in buf[-4096:]:
        raise OperationError("The backup file is incomplete: the pg_dump completion marker is missing.")
    if _CONNECT_META.search(buf):
        raise OperationError(
            r"The backup contains \connect (pg_dump --create or pg_dumpall); this is not supported."
        )
    return bytes(buf)


def _load_dump(s: dict, dbname: str, sql_bytes: bytes) -> None:
    cmd = [
        "psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction",
        "-h", s["host"], "-p", str(s["port"]), "-U", s["user"], "-d", dbname,
    ]
    try:
        proc = subprocess.run(
            cmd, input=sql_bytes, env=_pg_env(s),
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OperationError(f"psql could not run: {e}.") from e
    if proc.returncode != 0:
        raise OperationError(f"The backup could not be loaded (psql exit {proc.returncode}): {_err(proc.stderr)}")


def _validate_scratch(s: dict, scratch: str) -> dict[str, int]:
    """Check the restored copy looks like a Cashio database with someone in it."""
    with _admin_conn(s, dbname=scratch) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )
        have = {row[0] for row in cur.fetchall()}
        missing_tables = [t for t in REQUIRED_TABLES if t not in have]
        if missing_tables:
            raise OperationError(
                f"The backup is not a Cashio database: missing tables {', '.join(missing_tables)}."
            )

        counts: dict[str, int] = {}
        for table in REQUIRED_TABLES:
            cur.execute(pgsql.SQL("SELECT count(*) FROM public.{}").format(pgsql.Identifier(table)))
            counts[table] = cur.fetchone()[0]
        if counts["users"] < 1:
            raise OperationError("The backup contains no users.")
    return counts


def _migrate_scratch(scratch: str) -> str:
    """Bring the restored copy to this Cashio's schema, before it goes live.

    A backup from before Cashio 26.5.0 has no schema revision; it is adopted
    if its schema is one the migrations know (app/database/migrate.py). A
    failure here leaves the live database untouched.
    """
    # A URL object, not str(url): the string form masks the password.
    url = make_url(settings.SQLALCHEMY_DATABASE_URL).set(database=scratch)
    try:
        return upgrade_database(url, wait_seconds=0)
    except DatabaseNewerError as e:
        raise OperationError(
            f"The backup was made by a newer Cashio than this one. {e}"
        ) from e
    except MigrationError as e:
        raise OperationError(
            f"The backup's schema cannot be upgraded to this Cashio's. {e}"
        ) from e
    except Exception as e:
        logger.exception("restore_migrate_failed", database=scratch)
        raise OperationError(
            f"Upgrading the backup to the current schema failed: {str(e).strip()[:1500]}"
        ) from e


def _check_scratch_schema(s: dict, scratch: str) -> None:
    """After the migrations: every table and column the code uses must exist."""
    with _admin_conn(s, dbname=scratch) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = 'public'"
        )
        have: dict[str, set[str]] = {}
        for table, column in cur.fetchall():
            have.setdefault(table, set()).add(column)
    missing = sorted(
        f"{t.name}.{c.name}" if t.name in have else t.name
        for t in Base.metadata.sorted_tables
        for c in t.columns
        if c.name not in have.get(t.name, ())
    )
    if missing:
        raise OperationError(
            "The restored copy does not have the schema this Cashio needs; missing: "
            f"{', '.join(sorted(set(missing)))}."
        )


def _swap_databases(s: dict, live: str, scratch: str, old: str, attempts: int = 3) -> None:
    """Rename live -> old and scratch -> live in one transaction, with retries."""
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with _admin_conn(s, autocommit=False) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname IN (%s, %s) AND pid <> pg_backend_pid()",
                    (live, scratch),
                )
                cur.execute(pgsql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                    pgsql.Identifier(live), pgsql.Identifier(old)))
                cur.execute(pgsql.SQL("ALTER DATABASE {} RENAME TO {}").format(
                    pgsql.Identifier(scratch), pgsql.Identifier(live)))
                conn.commit()
            return
        except psycopg2.Error as e:
            last = e
            logger.warning("restore_swap_attempt_failed", attempt=attempt, error=str(e).strip())
            # The commit may have landed even if the client saw an error.
            with contextlib.suppress(psycopg2.Error):
                with _admin_conn(s) as conn:
                    if _database_exists(conn, old) and not _database_exists(conn, scratch):
                        return
            time.sleep(1)
    raise OperationError(f"Could not swap databases: {str(last).strip()}")


def run_backup(db_settings: dict, backup_filepath: str):
    """Worker thread: create a database backup. Releases _op_lock."""
    global restore_status
    logger.info("backup_started", filepath=backup_filepath)
    try:
        _dump_database(db_settings, backup_filepath)
        logger.info("backup_successful", filepath=backup_filepath)
        restore_status = RestoreState(state="idle", message="Backup completed successfully")
    except OperationError as e:
        logger.error("backup_failed", error=str(e))
        restore_status = RestoreState(state="backup_failed", message="Backup failed", error=str(e))
    except Exception as e:
        logger.exception("backup_exception")
        restore_status = RestoreState(state="backup_failed", message="Backup failed", error=str(e))
    finally:
        _op_lock.release()


def run_restore(db_settings: dict, backup_filepath: str):
    """
    Worker thread: restore the database from a .sql.gz backup.

    The dump is loaded into a scratch database, validated and upgraded to the
    current schema there; the live database is dumped to a pre-restore backup;
    then the two are swapped by rename. Any failure before the swap leaves the
    live database untouched. The replaced database is kept as <db>_old_<ts>
    until the next successful restore.
    Releases _op_lock and ends the maintenance gate.
    """
    global restore_status
    s = db_settings
    filename = os.path.basename(backup_filepath)
    ts = datetime.now()
    tag = ts.strftime("%Y%m%d_%H%M%S")
    live = s["db"]
    scratch, old = f"{live}_restore_{tag}", f"{live}_old_{tag}"
    pre_name = f"cashio_backup_{ts:%Y-%m-%d_%H-%M-%S}_pre-restore.sql.gz"
    scratch_created = swapped = False
    # Published only after cleanup, so a final state means the restore has fully ended.
    final: RestoreState | None = None

    def step(message: str) -> None:
        global restore_status
        restore_status = RestoreState(state="restoring", message=message, filename=filename)
        logger.info("restore_step", step=message, filename=filename)

    try:
        for name in (live, s["user"], scratch, old):
            if not _validate_sql_identifier(name):
                raise OperationError(f"Invalid database or user name: {name!r}.")

        step("Reading backup file...")
        sql_bytes = _read_dump(backup_filepath)

        step("Preparing scratch database...")
        with _admin_conn(s) as conn:
            _drop_databases(conn, _matching_databases(conn, live, "restore"))
            with conn.cursor() as cur:
                cur.execute(pgsql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(
                    pgsql.Identifier(scratch), pgsql.Identifier(s["user"])))
        scratch_created = True

        step("Loading backup into scratch database...")
        _load_dump(s, scratch, sql_bytes)
        del sql_bytes

        step("Validating restored data...")
        counts = _validate_scratch(s, scratch)
        logger.info("restore_validated", **counts)

        step("Updating restored data to the current schema...")
        outcome = _migrate_scratch(scratch)
        logger.info("restore_migrated", outcome=outcome)
        _check_scratch_schema(s, scratch)

        step("Backing up current database...")
        _dump_database(s, os.path.join(BACKUP_DIR, pre_name))
        logger.info("restore_pre_restore_backup", filename=pre_name)

        step("Swapping databases...")
        maintenance.set_exclusive(True)
        if not maintenance.wait_idle(10):
            logger.warning("restore_requests_still_in_flight")
        engine.dispose()
        _swap_databases(s, live, scratch, old)
        swapped = True
        logger.info("restore_swapped", live=live, previous=old)

        try:  # best effort after the swap: log, never fail the restore
            engine.dispose()
            with _admin_conn(s) as conn:
                _drop_databases(conn, [n for n in _matching_databases(conn, live, "old") if n != old])
        except Exception:
            logger.exception("restore_post_swap_step_failed")

        logger.info("restore_successful", filename=filename, pre_restore_backup=pre_name)
        final = RestoreState(
            state="restore_complete",
            message=f"Database restored. The previous data was saved as {pre_name}.",
            filename=filename,
            pre_restore_backup=pre_name,
        )
    except OperationError as e:
        logger.error("restore_failed", error=str(e))
        final = RestoreState(
            state="restore_failed", message="Restore failed", filename=filename,
            error=f"{e} The current database was not changed.",
        )
    except Exception as e:
        logger.exception("restore_exception")
        final = RestoreState(
            state="restore_failed", message="Restore failed", filename=filename,
            error=f"Unexpected error: {e}. The current database was not changed.",
        )
    finally:
        if scratch_created and not swapped:
            try:
                with _admin_conn(s) as conn:
                    _drop_databases(conn, [scratch])
            except Exception:
                logger.exception("restore_scratch_cleanup_failed", database=scratch)
        maintenance.end()
        if final is None:  # BaseException escaped; never leave the UI stuck on "restoring"
            final = RestoreState(state="restore_failed", message="Restore failed", filename=filename,
                                 error="Restore was interrupted.")
        restore_status = final
        _op_lock.release()


@system_router.get("/health", tags=["system"])
async def health():
    try:
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
        finally:
            db.close()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database unreachable",
        )
    return {"status": "healthy"}


@system_router.get("/sysinfo", tags=["system"])
async def get_sysinfo():
    return {
        "api_version": __version__,
        "python_version": platform.python_version(),
    }

# --- Backup and restore ---
# Browser login only (get_current_user_jwt): a leaked API token must not be able
# to download a full dump, or upload and restore arbitrary SQL. The nav-update
# endpoints below stay on get_current_user.

@system_router.post("/system/upload-backup", tags=["system"])
async def upload_backup_file(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Uploads a database backup file to the server.
    """
    if not file.filename or not file.filename.endswith(".sql.gz"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type. Only .sql.gz files are allowed.")

    # Check gzip magic bytes
    contents = file.file.read(2)
    file.file.seek(0)
    if contents != b'\x1f\x8b':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file format. File must be a gzip-compressed SQL dump.")

    safe_filename = os.path.basename(file.filename)
    if not safe_filename:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename.")

    destination_path = os.path.join(BACKUP_DIR, safe_filename)

    if os.path.exists(destination_path):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"File '{safe_filename}' already exists. Please delete the existing file or rename your upload.")

    try:
        with open(destination_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to save uploaded file: {e}")
    finally:
        file.file.close()

    return {"message": "File uploaded successfully", "filename": safe_filename}

@system_router.post("/system/backup", status_code=status.HTTP_202_ACCEPTED, tags=["system"])
async def create_backup(
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Triggers a database backup in a worker thread. 409 while another backup or
    restore is running.
    """
    global restore_status
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    backup_filename = f"cashio_backup_{timestamp}.sql.gz"
    backup_filepath = os.path.join(BACKUP_DIR, backup_filename)

    if not _op_lock.acquire(blocking=False):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Another backup or restore is in progress.")
    try:
        restore_status = RestoreState(state="backing_up", message="Backing up database...")
        threading.Thread(
            target=run_backup, args=(_db_settings(), backup_filepath),
            name="cashio-backup", daemon=True,
        ).start()
    except Exception:
        _op_lock.release()
        raise

    return {"message": "Database backup process started.", "filename": backup_filename}


@system_router.get("/system/backups", response_model=List[str], tags=["system"])
async def list_backups(current_user: User = Depends(get_current_user_jwt)):
    """
    Lists all available backup files.
    """
    try:
        files = os.listdir(BACKUP_DIR)
        backup_files = sorted(
            [f for f in files if f.endswith(".sql.gz")],
            reverse=True
        )
        return backup_files
    except FileNotFoundError:
        return []


@system_router.post("/system/restore/{filename}", status_code=status.HTTP_202_ACCEPTED, tags=["system"])
async def restore_from_backup(
    filename: str,
    current_user: User = Depends(get_current_user_jwt),
    db: Session = Depends(get_db),  # the same cached session the auth dependency used
):
    """
    Restores the database from a backup file, in a worker thread.

    The backup is loaded into a scratch database and validated, the current
    database is saved as a *_pre-restore.sql.gz backup, and only then are the
    two swapped. A failure before the swap leaves the current data untouched.
    While the restore runs, other requests get 503.
    """
    global restore_status
    if os.path.basename(filename) != filename or not filename.endswith(".sql.gz"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type. Only .sql.gz files are allowed.")

    backup_filepath = os.path.join(BACKUP_DIR, filename)

    if not os.path.isfile(backup_filepath):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup file not found.")

    if get_last_run_state().status == "running":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A NAV update is running. Try again when it finishes.")

    if not _op_lock.acquire(blocking=False):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Another backup or restore is in progress.")
    try:
        # Return this request's connection to the pool now. FastAPI would close
        # the session only after the response, and the restore terminates every
        # backend on the live database.
        db.close()
        restore_status = RestoreState(state="restoring", message="Restore starting...", filename=filename)
        maintenance.begin()
        threading.Thread(
            target=run_restore, args=(_db_settings(), backup_filepath),
            name="cashio-restore", daemon=True,
        ).start()
    except Exception:
        maintenance.end()
        _op_lock.release()
        raise

    return {"message": "Database restore process started from file.", "filename": filename}


@system_router.delete("/system/backups/{filename}", status_code=status.HTTP_200_OK, tags=["system"])
async def delete_backup(
    filename: str,
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Deletes a specific backup file.
    """
    backup_filepath = os.path.join(BACKUP_DIR, filename)

    if not os.path.exists(backup_filepath):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup file not found.")
    
    if not filename.endswith(".sql.gz"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid file type.")

    try:
        os.remove(backup_filepath)
        return {"message": "Backup file deleted successfully.", "filename": filename}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to delete file: {e}")


@system_router.get("/system/download-backup/{filename}", tags=["system"])
async def download_backup(
    filename: str,
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Downloads a specific backup file.
    """
    if ".." in filename or filename.startswith("/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename.")

    backup_filepath = os.path.join(BACKUP_DIR, filename)

    if not os.path.exists(backup_filepath):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Backup file not found.")

    return FileResponse(path=backup_filepath, media_type='application/octet-stream', filename=filename)


@system_router.get("/system/restore-status", response_model=RestoreState, tags=["system"])
async def get_restore_status(
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Returns the current restore status.
    """
    return restore_status


@system_router.post("/system/restore-status/reset", tags=["system"])
async def reset_restore_status(
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Resets the restore status back to idle.
    """
    global restore_status
    if restore_status.state in ("backing_up", "restoring"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A backup or restore is in progress.")
    restore_status = RestoreState(state="idle", message="Reset by user")
    return {"message": "Restore status reset to idle."}


@system_router.post("/system/verify-backup", tags=["system"])
async def verify_backup(
    current_user: User = Depends(get_current_user_jwt)
):
    """
    Verify backup prerequisites: disk space, container reachable, tool versions.
    """
    # Check pg_dump version
    try:
        pg_dump_version_proc = subprocess.run(
            ["pg_dump", "--version"],
            capture_output=True, text=True, timeout=10
        )
        pg_dump_version = pg_dump_version_proc.stdout.strip() if pg_dump_version_proc.returncode == 0 else "Not found"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pg_dump_version = "Not found"

    # Check psql version
    try:
        psql_version_proc = subprocess.run(
            ["psql", "--version"],
            capture_output=True, text=True, timeout=10
        )
        psql_version = psql_version_proc.stdout.strip() if psql_version_proc.returncode == 0 else "Not found"
    except (FileNotFoundError, subprocess.TimeoutExpired):
        psql_version = "Not found"

    # Check disk space
    try:
        usage = shutil.disk_usage(BACKUP_DIR)
        free_bytes = usage.free
        free_gb = round(free_bytes / (1024 ** 3), 2)
    except OSError:
        free_bytes = 0
        free_gb = 0.0

    return {
        "pg_dump_version": pg_dump_version,
        "psql_version": psql_version,
        "backup_dir": BACKUP_DIR,
        "backup_dir_free_bytes": free_bytes,
        "backup_dir_free_gb": free_gb,
        "backup_count": len([f for f in os.listdir(BACKUP_DIR) if f.endswith(".sql.gz")]) if os.path.isdir(BACKUP_DIR) else 0,
        "max_backups": MAX_BACKUPS,
        "backup_retention_days": BACKUP_RETENTION_DAYS,
    }


def _serialize_run_state(state) -> dict:
    return {
        "status": state.status,
        "started_at": state.started_at.isoformat() if state.started_at else None,
        "finished_at": state.finished_at.isoformat() if state.finished_at else None,
        "triggered_by": state.triggered_by,
        "total_ledgers": state.total_ledgers,
        "total_funds": state.total_funds,
        "total_updated": state.total_updated,
        "total_failed": state.total_failed,
        "error": state.error,
        "ledgers": [
            {
                "ledger_id": l.ledger_id,
                "ledger_name": l.ledger_name,
                "total_funds": l.total_funds,
                "updated": l.updated,
                "failed": l.failed,
                "skipped_no_code": l.skipped_no_code,
            }
            for l in state.ledgers
        ],
    }


@system_router.get("/system/nav-update/status", tags=["system"])
async def get_nav_update_status(current_user: User = Depends(get_current_user)):
    """Return the most-recent NAV update run state."""
    return _serialize_run_state(get_last_run_state())


@system_router.post(
    "/system/nav-update/run",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["system"],
)
async def run_nav_update_now(current_user: User = Depends(get_current_user)):
    """Manually trigger the NAV update job.

    Returns 202 with the current state. If a run is already in flight,
    no new run is started and the existing state is returned.
    """
    state = await trigger_manual_run()
    return _serialize_run_state(state)

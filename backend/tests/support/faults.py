"""Making a write fail or wait at a chosen point, to test what is left behind.

``failing`` and ``gate`` plant a trigger on one table and drop it afterwards.
The trigger names start with ``cashio_test_``.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Callable

import psycopg2
from sqlalchemy import event

from tests.support.db import Db
from tests.support.env import ENV

_GATE_KEY = 715_517


@contextmanager
def _trigger(db: Db, table: str, body: str, on: str, when: str | None, deferred: bool):
    name = "cashio_test_fault"
    condition = f"WHEN ({when})" if when else ""
    db.execute(
        f"CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS "
        f"$f$ BEGIN {body} IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $f$"
    )
    if deferred:
        create = f"CREATE CONSTRAINT TRIGGER {name} AFTER {on} ON {table} DEFERRABLE INITIALLY DEFERRED"
    else:
        create = f"CREATE TRIGGER {name} BEFORE {on} ON {table}"
    db.execute(f"{create} FOR EACH ROW {condition} EXECUTE FUNCTION {name}()")
    try:
        yield
    finally:
        db.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
        db.execute(f"DROP FUNCTION IF EXISTS {name}()")


@contextmanager
def failing(db: Db, table: str, on: str = "INSERT", when: str | None = None, deferred: bool = False):
    """Every matching row write to ``table`` fails with a check violation,
    which the app answers with 409. ``deferred`` makes it fail at COMMIT."""
    body = "RAISE EXCEPTION 'planted fault' USING ERRCODE = '23514';"
    with _trigger(db, table, body, on, when, deferred):
        yield


@contextmanager
def gate(db: Db, table: str, on: str = "INSERT", when: str | None = None):
    """Matching writes to ``table`` wait until ``release(n)`` is called, which
    first waits for ``n`` backends to be waiting on some lock. That makes two
    requests overlap for certain instead of by luck."""
    holder = psycopg2.connect(**ENV.dsn())
    holder.autocommit = True
    cur = holder.cursor()
    cur.execute("SELECT pg_advisory_lock(%s)", (_GATE_KEY,))
    opened = False

    def release(waiters: int, timeout: float = 4.0) -> None:
        nonlocal opened
        wait_for_lock_waiters(db, waiters, timeout)
        cur.execute("SELECT pg_advisory_unlock(%s)", (_GATE_KEY,))
        opened = True

    try:
        body = f"PERFORM pg_advisory_xact_lock_shared({_GATE_KEY});"
        with _trigger(db, table, body, on, when, deferred=False):
            try:
                yield release
            finally:
                if not opened:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (_GATE_KEY,))
    finally:
        holder.close()


def wait_for_lock_waiters(db: Db, waiters: int, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        waiting = db.scalar(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        if waiting >= waiters:
            return
        assert time.monotonic() < deadline, f"{waiting} of {waiters} requests are waiting"
        time.sleep(0.01)


@contextmanager
def commits():
    """Counts the commits the app's engine sends: ``with commits() as seen``,
    then ``len(seen)``."""
    from app.database.connection import engine

    seen: list[int] = []

    def on_commit(conn):
        seen.append(1)

    event.listen(engine, "commit", on_commit)
    try:
        yield seen
    finally:
        event.remove(engine, "commit", on_commit)


@contextmanager
def started(*calls: Callable):
    """Start the calls in threads; yields a function that returns their results."""
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        futures = [pool.submit(call) for call in calls]
        yield lambda: [future.result(timeout=20) for future in futures]


def in_parallel(*calls: Callable) -> list:
    with started(*calls) as results:
        return results()

"""Replay of the world fixtures' rows.

Almost every test starts from the same few rows: a user, a ledger, three
accounts, six categories. Creating them through the API costs about 90 ms
(11 requests); most tests then make 2 to 5 requests of their own. So the
first test that needs a world builds it through the API, and the rows that
appeared are copied aside. Later tests get the same rows back with one
INSERT ... SELECT, which costs about 1 ms.

What makes this safe:
- a step is replayed only onto the exact state it was recorded on: the
  chain of steps so far must match, and so must every id sequence (anything
  that inserted a row in between moves a sequence, and the step then runs
  through the API as usual);
- the copy holds the rows the API wrote, ids included, and the sequences are
  set to where the API left them, so the database is the same as if the
  requests had been repeated (only timestamps are older);
- a step that changed a row that existed before it is never replayed;
- only the fixtures in conftest.py use this. A test body's own requests are
  never replayed.

CASHIO_TEST_NO_REPLAY=1 switches it off: every fixture then goes through the
API every time. Both ways must give the same results.
"""

import os
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable

from tests.support.db import Db, shared_db, table_names, untriggered

DISABLED = os.environ.get("CASHIO_TEST_NO_REPLAY") == "1"
SCHEMA_PREFIX = "cashio_replay_"


@dataclass
class _Step:
    restore_sql: str | None  # None: not replayable, always build
    attrs: dict
    sequences_after: dict


_steps: dict[tuple[str, ...], _Step] = {}
_chain: tuple[str, ...] = ()
_sequences: dict | None = None  # where the sequences must be for the next replay


def start_test(db: Db) -> None:
    """Called right after the tables were emptied."""
    global _chain, _sequences
    _chain = ()
    _sequences = db.sequence_state()


def poison() -> None:
    """The database is in a state no recording describes (shared_db modules)."""
    global _sequences
    _sequences = None


def drop_schemas(db: Db) -> None:
    rows = db.all(
        "SELECT nspname FROM pg_namespace WHERE nspname LIKE %(p)s", p=SCHEMA_PREFIX + "%"
    )
    for row in rows:
        db.execute(f'DROP SCHEMA "{row["nspname"]}" CASCADE')


def _primary_key(table: str) -> str:
    from app.database.connection import Base

    (column,) = Base.metadata.tables[table].primary_key.columns
    return column.name


def _high_water(db: Db) -> dict[str, int]:
    return {
        table: db.scalar(f'SELECT COALESCE(max("{_primary_key(table)}"), 0) FROM "{table}"')
        for table in table_names()
    }


def _old_rows_fingerprint(db: Db, marks: dict[str, int]) -> dict[str, str]:
    return {
        table: db.scalar(
            f"SELECT md5(COALESCE(string_agg(t::text, '|' ORDER BY t::text), '')) "
            f'FROM "{table}" t WHERE "{_primary_key(table)}" <= %(mark)s',
            mark=mark,
        )
        for table, mark in marks.items()
    }


def _record(db: Db, key: tuple[str, ...], marks: dict[str, int], old_before: dict) -> str | None:
    """Copy the rows the step added into a side schema; return the replay SQL."""
    if _old_rows_fingerprint(db, marks) != old_before:
        return None  # the step changed earlier rows: copying new rows is not enough
    schema = SCHEMA_PREFIX + "_".join(key)
    db.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    db.execute(f'CREATE SCHEMA "{schema}"')
    inserts = []
    for table, mark in marks.items():
        added = db.execute(
            f'CREATE TABLE "{schema}"."{table}" AS '
            f'SELECT * FROM public."{table}" WHERE "{_primary_key(table)}" > %(mark)s',
            mark=mark,
        )
        if added:
            inserts.append(
                f'i{len(inserts)} AS (INSERT INTO public."{table}" SELECT * FROM "{schema}"."{table}")'
            )
    # One statement: foreign keys are checked at its end, so the order of the
    # inserts (and the users <-> ledgers cycle) does not matter.
    setvals = ", ".join(
        f"setval('public.\"{name}\"', {value}, true)"
        for name, value in sorted(db.sequence_state().items())
        if value is not None
    )
    return f"WITH {', '.join(inserts)} SELECT {setvals or '1'}"


def step(name: str, build: Callable[[], SimpleNamespace], target: SimpleNamespace | None = None):
    """Run one world-building step, or replay its rows.

    ``build`` returns a new namespace of ids (``target`` is None), or adds
    attributes to ``target`` and returns it. Either way the caller gets the
    same namespace it would get from running ``build``.
    """
    global _chain, _sequences
    db = shared_db()
    if DISABLED or _sequences is None or db.sequence_state() != _sequences:
        _sequences = None
        return build()

    key = _chain + (name,)
    saved = _steps.get(key)
    if saved is None:
        marks = _high_water(db)
        old_before = _old_rows_fingerprint(db, marks)
        known = set(vars(target)) if target is not None else set()
        result = build()
        attrs = {k: v for k, v in vars(result).items() if k not in known}
        saved = _steps[key] = _Step(_record(db, key, marks, old_before), attrs, db.sequence_state())
    elif saved.restore_sql is None:
        result = build()
    else:
        db.execute(untriggered(saved.restore_sql))
        if target is None:
            result = SimpleNamespace(**saved.attrs)
        else:
            vars(target).update(saved.attrs)
            result = target
    _chain = key
    _sequences = saved.sequences_after if saved.restore_sql is not None else None
    return result

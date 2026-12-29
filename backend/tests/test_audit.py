"""The audit log: every change of a row, written by the database itself
(revision 0006, app/database/audit.py, app/routers/audit_router.py)."""

import re
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.support import factories as f
from tests.support.api import detail
from tests.support.db import table_names
from tests.test_idempotency import _expense, _replayed
from tests.test_one_commit import WRITES, _history, _simple_writes

# Why each of these is not audited: sessions come and go by themselves, keys
# live a day and hold a copy of an answer, and the log cannot log itself.
NOT_AUDITED = {"refresh_tokens", "idempotency_keys", "audit_log"}
REDACTED = "[redacted]"


@pytest.fixture(scope="module")
def triggers(client):
    """{table: (pk column, secret columns, quiet columns)} as the database has them."""
    from tests.support.db import shared_db

    found = {}
    for row in shared_db().all(
        "SELECT tgrelid::regclass::text AS name, pg_get_triggerdef(oid) AS def FROM pg_trigger "
        "WHERE tgname = 'cashio_audit'"
    ):
        assert "AFTER INSERT OR DELETE OR UPDATE ON" in row["def"] and "FOR EACH ROW" in row["def"]
        pk, secret, quiet = re.search(r"cashio_audit\('(.*)', '(.*)', '(.*)'\)", row["def"]).groups()
        found[row["name"]] = (pk, set(filter(None, secret.split(","))), set(filter(None, quiet.split(","))))
    return found


def _log(db, after=0):
    return db.all("SELECT * FROM audit_log WHERE audit_id > %(after)s ORDER BY audit_id", after=after)


def _last(db):
    return db.scalar("SELECT COALESCE(max(audit_id), 0) FROM audit_log")


def _state(db, triggers):
    """Every audited row by (table, id), secrets hidden and quiet columns left out."""
    state = {}
    for table, (pk, secret, quiet) in triggers.items():
        for row in db.all(f"SELECT to_jsonb(t) AS row FROM {table} t"):
            state[table, row["row"][pk]] = {
                k: REDACTED if k in secret else v for k, v in row["row"].items() if k not in quiet
            }
    return state


def _apply(state, log, triggers):
    """What the log says the rows became."""
    state = {key: dict(row) for key, row in state.items()}
    for entry in log:
        key = entry["table_name"], entry["row_pk"]
        quiet = triggers[entry["table_name"]][2]
        before, after = (
            None if side is None else {k: v for k, v in side.items() if k not in quiet}
            for side in (entry["before"], entry["after"])
        )
        if entry["action"] == "insert":
            assert key not in state and before is None
            state[key] = after
        elif entry["action"] == "delete":
            assert state.pop(key) == before and after is None
        else:
            assert before.keys() == after.keys()
            assert {k: state[key][k] for k in before} == before
            state[key].update(after)
    return state


def _check(db, triggers, call):
    """Run a write; the log must explain the whole difference it made."""
    before, mark = _state(db, triggers), _last(db)
    call()
    log = _log(db, mark)
    assert _apply(before, log, triggers) == _state(db, triggers)
    if log:
        assert len({(e["request_id"], e["txid"], e["operation"], e["actor"]) for e in log}) == 1
        assert log[0]["request_id"] is not None
    return log


# -- capture ---------------------------------------------------------------


def test_every_table_is_audited_or_listed_here(triggers):
    from app.database.connection import Base

    assert set(triggers) == set(table_names()) - NOT_AUDITED
    for table, (pk, secret, quiet) in triggers.items():
        columns = Base.metadata.tables[table].columns
        assert [c.name for c in Base.metadata.tables[table].primary_key.columns] == [pk]
        assert secret | quiet <= set(columns.keys())
        # A new column with such a name must be declared secret.
        assert {c for c in columns.keys() if re.search("hash|password|secret", c)} == secret


@pytest.mark.parametrize("name", WRITES)
def test_the_log_explains_every_money_write(full_world, db, triggers, name):
    """Bulk deletes and cascades included."""
    w = full_world
    _history(w, db)
    log = _check(db, triggers, lambda: WRITES[name](w, w.api))
    assert (log == []) == (name in ("fund nav", "bulk nav"))  # prices only, on purpose
    assert {(e["actor"], e["user_id"], e["api_token_id"], e["ledger_id"]) for e in log} <= {
        ("web", w.api.user_id, None, w.uk)}


def test_the_log_explains_every_simple_write(full_world, client, db, triggers, monkeypatch):
    from app.repositories.settings import settings

    monkeypatch.setattr(settings, "REGISTRATION_ENABLED", True)
    logged = {name: _check(db, triggers, call) for name, call in _simple_writes(full_world, client)}
    assert {name for name, log in logged.items() if not log} == {"login", "refresh", "logout"}
    (signup,) = logged["user create"]
    assert (signup["actor"], signup["user_id"], signup["operation"]) == (
        "anonymous", None, "POST /user/create")


def test_no_secret_reaches_the_log(full_world, client, db):
    w = full_world
    hashes = set()

    def collect():
        for sql in ("SELECT hashed_password AS h FROM users", "SELECT token_hash AS h FROM api_tokens",
                    "SELECT token_hash AS h FROM refresh_tokens"):
            hashes.update(row["h"] for row in db.all(sql))

    f.api_key_for(w.api)
    client.post("/user/login", data={"username": "alice", "password": f.PASSWORD}).raise_for_status()
    collect()
    mark = _last(db)
    w.api.put("/user/change-password",
              {"current_password": f.PASSWORD, "new_password": "a-new-passphrase"})
    collect()
    (change,) = _log(db, mark)
    assert change["before"]["hashed_password"] == change["after"]["hashed_password"] == REDACTED
    everything = db.scalar("SELECT string_agg(a::text, ' ') FROM audit_log a")
    assert len(hashes) == 5  # two users, one new password, an API token, a refresh token
    assert not [h for h in hashes if h in everything]


def test_a_price_update_is_not_logged_but_a_trade_shows_the_value(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    (fund,) = [e for e in _log(db) if e["table_name"] == "mutual_funds" and e["action"] == "update"]
    assert (fund["before"]["total_units"], fund["after"]["total_units"]) == (0, 10)
    assert fund["after"]["current_value"] == 100
    assert "name" not in fund["after"]  # changed columns only
    mark = _last(db)
    w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/update-nav", {"latest_nav": 11})
    assert _log(db, mark) == []


def test_an_api_token_is_named_in_the_log(world, db):
    w = world
    keyed = f.api_key_for(w.api)
    mark = _last(db)
    f.expense(keyed, w.uk, w.current, 5, w.groceries)
    log = _log(db, mark)  # and nothing for the token's last_used_at
    assert {e["table_name"] for e in log} == {"transactions", "accounts"}
    assert {(e["actor"], e["user_id"], e["api_token_id"]) for e in log} == {
        ("api_token", w.api.user_id, db.scalar("SELECT id FROM api_tokens"))}
    assert {e["operation"] for e in log} == {"POST /ledger/{ledger_id}/transaction/expense"}


def test_two_requests_are_two_entries_and_a_replay_is_none(world, db):
    w = world
    mark = _last(db)
    _expense(w, "k1")
    _expense(w, "k2")
    assert len({e["request_id"] for e in _log(db, mark)}) == 2
    with db.unchanged():
        assert _replayed(_expense(w, "k1"))


def test_direct_sql_is_logged_without_a_request(world, db):
    mark = _last(db)
    db.execute("UPDATE accounts SET notes = 'by hand' WHERE account_id = %(id)s", id=world.current)
    db.execute("UPDATE accounts SET notes = 'by hand' WHERE account_id = %(id)s", id=world.current)
    (entry,) = _log(db, mark)  # the second changed nothing
    assert (entry["before"], entry["after"]) == ({"notes": None}, {"notes": "by hand"})
    assert [entry[c] for c in ("request_id", "actor", "user_id", "api_token_id", "ledger_id",
                               "operation")] == [None] * 6


def test_a_pooled_connection_forgets_the_last_request(world, db):
    from app.database.connection import SessionLocal, engine

    w = world
    engine.dispose()  # so that both use the same new connection
    f.expense(w.api, w.uk, w.current, 5, w.groceries)
    mark = _last(db)
    with SessionLocal() as session:
        assert session.execute(text("SELECT current_setting('cashio.request_id', true)")).scalar() == ""
        session.execute(text("UPDATE accounts SET notes = 'x'"))
        session.commit()
    log = _log(db, mark)
    assert log and {(e["request_id"], e["actor"], e["ledger_id"]) for e in log} == {(None, None, None)}


# -- reading ---------------------------------------------------------------


def test_the_list_has_one_entry_per_request_newest_first(world, db):
    w = world
    row = f.expense(w.api, w.uk, w.current, 5, w.groceries)["transaction_id"]
    w.api.delete(f"/ledger/{w.uk}/transaction/{row}")
    with db.unchanged():
        entries = w.api.get("/audit", params={"limit": 2})["entries"]
    deleted, created = entries
    assert deleted["operation"] == "DELETE /ledger/{ledger_id}/transaction/{transaction_id}"
    assert (created["actor"], created["api_token_name"], created["ledger_id"]) == ("web", None, w.uk)
    assert created["at"].endswith(("Z", "+00:00"))
    assert sorted(created["changes"], key=str) == sorted([
        {"table": "transactions", "action": "insert", "row_ids": [row]},
        {"table": "accounts", "action": "update", "row_ids": [w.current]},
    ], key=str)


def test_one_request_in_full(world, db):
    w = world
    keyed = f.api_key_for(w.api)
    row = f.expense(keyed, w.uk, w.current, "5.50", w.groceries, notes="tea")["transaction_id"]
    entry = w.api.get("/audit", params={"limit": 1})["entries"][0]
    full = w.api.get(f"/audit/{entry['request_id']}")
    assert full["api_token_name"] == db.scalar("SELECT name FROM api_tokens")
    assert {k: full[k] for k in ("request_id", "at", "operation")} == {
        k: entry[k] for k in ("request_id", "at", "operation")}
    changes = {c["table"]: c for c in full["changes"]}
    assert changes["transactions"]["row_id"] == row
    assert changes["transactions"]["before"] is None
    assert (changes["transactions"]["after"]["debit"], changes["transactions"]["after"]["notes"]) == (5.5, "tea")
    assert (changes["accounts"]["before"]["balance"], changes["accounts"]["after"]["balance"]) == (0, -5.5)


def test_the_filters(full_world, db):
    w = full_world
    first = f.expense(w.api, w.uk, w.current, 5, w.groceries)["transaction_id"]
    f.expense(w.api, w.uk, w.savings, 6, w.groceries)
    f.account(w.api, w.india, "Extra")
    w.api.delete(f"/ledger/{w.uk}/transaction/{first}")

    def operations(**params):
        return [e["operation"].split()[0] for e in w.api.get("/audit", params=params)["entries"]]

    assert operations(table="transactions") == ["DELETE", "POST", "POST"]
    assert operations(table="transactions", row_id=first) == ["DELETE", "POST"]
    # A filter picks requests, and each is still listed whole.
    entry = w.api.get("/audit", params={"table": "transactions", "limit": 1})["entries"][0]
    assert {c["table"] for c in entry["changes"]} == {"transactions", "accounts"}
    assert all(e["ledger_id"] == w.india for e in
               w.api.get("/audit", params={"ledger_id": w.india})["entries"])
    assert "Unknown table" in detail(w.api.get("/audit", params={"table": "nope"}, expect=400))
    assert "needs table" in detail(w.api.get("/audit", params={"row_id": 1}, expect=400))


def test_paging_reaches_every_request_once(world, db):
    w = world
    for amount in range(1, 6):
        f.expense(w.api, w.uk, w.current, amount, w.groceries)
    everything = [e["request_id"] for e in w.api.get("/audit", params={"limit": 200})["entries"]]
    paged, before = [], None
    while True:
        page = w.api.get("/audit", params={"limit": 2} | ({"before_id": before} if before else {}))
        paged += [e["request_id"] for e in page["entries"]]
        before = page["next_before_id"]
        if before is None:
            break
    assert paged == everything and len(set(paged)) == len(paged) > 5


def test_a_user_sees_only_their_own_changes(full_world, db):
    w = full_world
    f.expense(w.api, w.uk, w.current, 5, w.groceries)
    alices = w.api.get("/audit", params={"limit": 1})["entries"][0]["request_id"]
    bobs = w.bob.api.get("/audit", params={"limit": 200})["entries"]
    assert bobs and alices not in {e["request_id"] for e in bobs}
    w.bob.api.get(f"/audit/{alices}", expect=404)
    w.api.get(f"/audit/{uuid4()}", expect=404)
    w.api.with_headers({}).get("/audit", expect=401)
    w.api.with_headers({}).get(f"/audit/{alices}", expect=401)

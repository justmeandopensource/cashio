"""``Idempotency-Key``: a repeated request is saved once (app/database/idempotency.py)."""

import psycopg2
import pytest
from fastapi.routing import APIRoute

from tests.support import factories as f
from tests.support.api import detail
from tests.support.env import ENV
from tests.support.faults import commits, failing, gate, started, wait_for_lock_waiters
from tests.test_one_commit import WRITES, _history


def _keyed(api, key="k1"):
    return api.with_headers({**api.headers, "Idempotency-Key": key})


def _expense(w, key="k1", amount=5, api=None, **kwargs):
    body = {"account_id": w.current, "type": "expense", "credit": 0, "debit": amount,
            "date": f.DAY, "category_id": w.groceries}
    return _keyed(api or w.api, key).post(
        f"/ledger/{w.uk}/transaction/expense", body, raw=True, **kwargs)


def _replayed(response):
    return response.headers.get("Idempotency-Replayed") == "true"


def test_a_repeated_key_gives_the_first_answer_and_writes_once(world, db):
    w = world
    first = _expense(w)
    with db.unchanged(), commits() as seen:
        again = _expense(w)
    assert (again.status_code, again.content) == (first.status_code, first.content)
    assert again.headers["Content-Type"] == first.headers["Content-Type"]
    assert (_replayed(first), _replayed(again)) == (False, True)
    assert seen == []
    assert db.count("transactions") == 1


@pytest.mark.parametrize("name", WRITES)
def test_every_money_write_can_be_repeated(full_world, db, name):
    """Deletes too: the repeat gets the first 200, not a 404."""
    w = full_world
    _history(w, db)
    with commits() as seen:
        first = WRITES[name](w, _keyed(w.api))
    assert len(seen) == 1
    with db.unchanged():
        assert WRITES[name](w, _keyed(w.api)) == first


def test_two_keys_are_two_writes(world, db):
    """Two identical coffees are two purchases."""
    _expense(world, "k1")
    assert not _replayed(_expense(world, "k2"))
    assert db.count("transactions") == 2


def test_without_a_key_nothing_is_stored(world, db):
    w = world
    f.expense(w.api, w.uk, w.current, 5, w.groceries)
    f.expense(w.api, w.uk, w.current, 5, w.groceries)
    assert (db.count("transactions"), db.count("idempotency_keys")) == (2, 0)


def test_a_key_reused_for_another_request_is_refused(world, db):
    w = world
    _expense(w)
    body = _expense(w).json()
    with db.unchanged():
        assert "different request" in detail(_expense(w, amount=6, expect=422).json())
        _keyed(w.api).delete(f"/ledger/{w.uk}/transaction/{body['transaction_id']}", expect=422)


@pytest.mark.parametrize("key", ["", "two words", "x" * 256])
def test_a_malformed_key_is_refused(world, db, key):
    with db.unchanged():
        assert "Idempotency-Key must be" in detail(_expense(world, key, expect=400).json())


def test_a_refused_request_does_not_use_up_its_key(world, db):
    with db.unchanged():
        _expense(world, amount=0, expect=422)
        _expense(world, amount=0.004, expect=400)
    assert not _replayed(_expense(world, amount=5))


def test_the_answer_is_saved_with_the_change_or_not_at_all(world, db):
    with failing(db, "idempotency_keys", on="UPDATE"), db.unchanged():
        _expense(world, expect=409)
    with failing(db, "transactions"), db.unchanged():
        _expense(world, expect=409)
    assert not _replayed(_expense(world))


def test_the_same_key_twice_at_once_writes_once(world, db):
    w = world
    with gate(db, "transactions") as release:
        with started(lambda: _expense(w), lambda: _expense(w)) as results:
            release(2)  # one at the gate, one waiting for the key
            responses = results()
    assert sorted(_replayed(r) for r in responses) == [False, True]
    assert responses[0].content == responses[1].content
    assert db.count("transactions") == 1


def test_the_second_runs_when_the_first_fails(world, db):
    w = world
    first = psycopg2.connect(**ENV.dsn())
    try:
        first.cursor().execute(
            "INSERT INTO idempotency_keys (user_id, key, request_hash) VALUES (%s, 'k1', 'x')",
            (w.api.user_id,))
        with started(lambda: _expense(w)) as results:
            wait_for_lock_waiters(db, 1)
            first.rollback()
            assert not _replayed(results()[0])
    finally:
        first.close()
    assert db.count("transactions") == 1


def test_waiting_too_long_for_the_same_key_gives_503(world, db, short_lock_wait):
    w = world
    with gate(db, "transactions", when="NEW.debit = 5") as release:
        with started(lambda: _expense(w, expect=None)) as first:
            wait_for_lock_waiters(db, 1)
            second = _expense(w, expect=503)
            assert second.headers["Retry-After"] == "1"
            release(0)
            first()


def test_an_api_key_adds_only_its_own_commit(world, db):
    w = world
    api = f.api_key_for(w.api)
    with commits() as seen:
        _expense(w, api=api)
    assert len(seen) == 2
    with commits() as seen, db.unchanged(ignore=("api_tokens",)):
        assert _replayed(_expense(w, api=api))
    assert len(seen) == 1


def test_keys_expire_after_a_day_and_are_removed(world, db):
    _expense(world, "k1")
    _expense(world, "k2")
    db.execute("UPDATE idempotency_keys SET created_at = now() - interval '23 hours'")
    assert _replayed(_expense(world, "k1"))
    db.execute("UPDATE idempotency_keys SET created_at = now() - interval '25 hours'")
    assert not _replayed(_expense(world, "k1"))
    assert db.count("idempotency_keys") == 1
    assert db.count("transactions") == 3


def test_a_key_needs_a_login_and_belongs_to_one_user(full_world, db):
    w = full_world
    _expense(w)
    _expense(w, api=w.api.with_headers({}), expect=401)
    # Bob gets his own answer (alice's ledger is not his), not hers.
    other = _expense(w, api=w.bob.api, expect=404)
    assert not _replayed(other)


def test_which_writes_take_a_key(client):
    """A new write must be put on an ``idempotent_router`` or listed here."""
    from app.database.idempotency import NOT_KEYED, IdempotentRoute, claim
    from app.routers import (account_router, audit_router, budget_router, category_router, fund_flow_router,
                             insights_router, integrity_router, ledger_router, mutual_funds_router,
                             net_worth_router, physical_assets_router, search_router, system_router,
                             tag_router, transaction_router, user_router)

    modules = {k: v for k, v in locals().items() if k.endswith("_router")}
    without = set()
    for name, module in modules.items():
        for route in getattr(module, name).routes:
            assert isinstance(route, APIRoute)
            if route.methods <= {"GET", "HEAD", "OPTIONS"}:
                continue
            keyed = isinstance(route, IdempotentRoute)
            assert keyed == any(d.dependency is claim for d in route.dependencies)
            if not keyed or route.name in NOT_KEYED:
                without.add((name, route.name))
    assert {n for r, n in without if r not in ("user_router", "system_router")} == NOT_KEYED


def test_a_new_transfer_returns_its_ids(world, db):
    w = world
    body = w.api.post(f"/ledger/{w.uk}/transaction/transfer",
                      f.transfer_body(w.current, w.savings, 5))
    source, destination = db.transfer_legs(body["transfer_id"])
    assert body["source_transaction_id"] == source["transaction_id"]
    assert body["destination_transaction_id"] == destination["transaction_id"]

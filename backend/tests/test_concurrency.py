"""Two requests at the same time give the same result as one after the other.

Where the interleaving matters it is forced with a gate (a trigger both
requests wait at), not left to luck.
"""

from decimal import Decimal

import psycopg2
import pytest

from tests.support import factories as f
from tests.support.api import detail
from tests.support.env import ENV
from tests.support.faults import gate, in_parallel, started


def _statuses(responses):
    return sorted(r.status_code for r in responses)


def _raw(api, method, path, body=None):
    kwargs = {} if body is None else {"json": body}
    return lambda: api.request(method, path, expect=None, raw=True, **kwargs)


def _expense(w, account, amount):
    return lambda: f.expense(w.api, w.uk, account, amount, w.groceries)


def test_two_expenses_on_one_account(world, db):
    w = world
    with gate(db, "transactions") as release:
        with started(_expense(w, w.current, 10), _expense(w, w.current, 25)) as results:
            release(2)
            results()
    assert db.balance(w.current) == Decimal("-35")


def test_expense_during_an_opening_balance_change(world, db):
    w = world
    with gate(db, "transactions") as release:
        with started(
            _expense(w, w.current, 10),
        ) as results:
            release(1)
            w.api.put(f"/ledger/{w.uk}/account/{w.current}/update", {"opening_balance": 2000})
            results()
    assert db.balances(w.current) == (Decimal("-10"), Decimal("1990"))


def test_two_buys_of_one_fund(mf_world, db):
    w = mf_world
    with gate(db, "transactions") as release:
        with started(
            lambda: f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100),
            lambda: f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 5, 60),
        ) as results:
            release(2)
            results()
    fund = db.fund(w.fund_a)
    assert (fund["total_units"], fund["total_invested_cash"]) == (Decimal("15"), Decimal("160"))
    assert db.balance(w.broker) == Decimal("-160")


def test_the_same_units_cannot_be_sold_twice(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    sell = lambda: f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 8, 90, expect=None)
    with gate(db, "transactions") as release:
        with started(sell, sell) as results:
            release(2)
            bodies = results()
    refusals = [detail(b) for b in bodies if "detail" in b]
    assert len(refusals) == 1 and "Insufficient units" in refusals[0]
    assert db.fund(w.fund_a)["total_units"] == Decimal("2")


def test_the_same_gold_cannot_be_sold_twice(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, 5)
    sell = lambda: f.asset_sell(w.api, w.uk, w.gold, w.current, 8, 6, expect=None)
    with gate(db, "transactions") as release:
        with started(sell, sell) as results:
            release(2)
            bodies = results()
    refusals = [detail(b) for b in bodies if "detail" in b]
    assert len(refusals) == 1 and "Insufficient asset quantity" in refusals[0]
    assert db.asset(w.gold)["total_quantity"] == Decimal("2")


def _delete_twice(db, api, table, first, second):
    """Both deletes are under way before either has removed its rows."""
    with gate(db, table, "DELETE") as release:
        with started(_raw(api, "DELETE", first), _raw(api, "DELETE", second)) as results:
            release(2)
            return _statuses(results())


def test_double_delete_of_a_transaction(world, db):
    w = world
    path = f"/ledger/{w.uk}/transaction/{f.expense(w.api, w.uk, w.current, 10)['transaction_id']}"
    assert _delete_twice(db, w.api, "transactions", path, path) == [200, 404]
    assert db.balance(w.current) == 0


def test_a_transfer_deleted_through_both_legs(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, 100)
    paths = [f"/ledger/{w.uk}/transaction/{leg['transaction_id']}" for leg in db.transfer_legs(tid)]
    assert _delete_twice(db, w.api, "transactions", *paths) == [200, 404]
    assert (db.balance(w.current), db.balance(w.savings)) == (0, 0)


def test_a_switch_deleted_through_both_sides(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    rows = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 4, 50, 5, 50)
    paths = [f"/ledger/{w.uk}/mf-transaction/{row['mf_transaction_id']}" for row in rows]
    assert _delete_twice(db, w.api, "mf_transactions", *paths) == [200, 404]
    assert db.fund(w.fund_a)["total_units"] == Decimal("10")
    assert db.fund(w.fund_b)["total_units"] == 0


def test_double_delete_of_an_mf_buy(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    row = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    path = f"/ledger/{w.uk}/mf-transaction/{row['mf_transaction_id']}"
    assert _delete_twice(db, w.api, "mf_transactions", path, path) == [200, 404]
    assert db.fund(w.fund_a)["total_units"] == Decimal("10")
    assert db.balance(w.broker) == Decimal("-100")


def test_double_delete_of_an_asset_trade(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 1, 10)
    row = f.asset_buy(w.api, w.uk, w.gold, w.current, 2, 10)
    path = f"/ledger/{w.uk}/asset-transaction/{row['asset_transaction_id']}"
    assert _delete_twice(db, w.api, "asset_transactions", path, path) == [200, 404]
    assert db.asset(w.gold)["total_quantity"] == Decimal("1")
    assert db.balance(w.current) == Decimal("-10")


def test_moving_a_transaction_while_its_new_account_is_used(world, db):
    w = world
    row = f.expense(w.api, w.uk, w.current, 10, w.groceries)
    move = _raw(w.api, "PUT", f"/ledger/{w.uk}/transaction/{row['transaction_id']}",
                {"account_id": w.savings})
    with gate(db, "transactions") as release:
        with started(_expense(w, w.savings, 25)) as spending:
            release(1)
            assert move().status_code == 200
            spending()
    assert db.balance(w.current) == 0
    assert db.balance(w.savings) == Decimal("-35")


def test_opposite_transfers_do_not_deadlock(world, db):
    w = world
    post = lambda a, b, amount: _raw(
        w.api, "POST", f"/ledger/{w.uk}/transaction/transfer", f.transfer_body(a, b, amount))
    for _ in range(15):
        responses = in_parallel(post(w.current, w.savings, 7), post(w.savings, w.current, 3))
        assert _statuses(responses) == [200, 200]
    assert db.balance(w.current) == Decimal("-60")
    assert db.balance(w.savings) == Decimal("60")


def test_opposite_switches_do_not_deadlock(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, 1000)
    f.mf_buy(w.api, w.uk, w.fund_b, w.broker, 100, 1000)
    for _ in range(10):
        in_parallel(
            lambda: f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 3, 30, 3, 30),
            lambda: f.mf_switch(w.api, w.uk, w.fund_b, w.fund_a, 1, 10, 1, 10),
        )
    assert db.fund(w.fund_a)["total_units"] == Decimal("80")
    assert db.fund(w.fund_b)["total_units"] == Decimal("120")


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


def test_a_long_wait_is_answered_with_503(world, db, short_lock_wait):
    w = world
    holder = psycopg2.connect(**ENV.dsn())
    try:
        holder.cursor().execute(
            "SELECT 1 FROM accounts WHERE account_id = %s FOR UPDATE", (w.current,))
        with db.unchanged():
            body = {"account_id": w.current, "type": "expense", "credit": 0, "debit": 10,
                    "date": f.DAY, "category_id": w.groceries}
            response = _raw(w.api, "POST", f"/ledger/{w.uk}/transaction/expense", body)()
    finally:
        holder.close()
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert "Nothing was changed" in response.json()["detail"]


# -- the lock helpers' own guards (no request can reach these) ----------------


@pytest.fixture
def session(client):
    from app.database.connection import SessionLocal

    with SessionLocal() as db_session:
        yield db_session


def test_a_balance_change_without_its_lock_raises(world, session):
    from app.models.model import Account
    from app.repositories.locks import lock_counters
    from app.repositories.transaction_crud import book_on_account

    account = session.get(Account, world.current)
    with pytest.raises(RuntimeError, match="without its row lock"):
        book_on_account(account, Decimal("1"), Decimal("0"))
    lock_counters(session, account_ids=[world.current])
    book_on_account(account, Decimal("1"), Decimal("0"))
    session.rollback()  # the lock ends with the transaction
    with pytest.raises(RuntimeError, match="without its row lock"):
        book_on_account(account, Decimal("1"), Decimal("0"))


def test_locks_out_of_order_or_after_a_write_raise(mf_world, session):
    from app.models.model import Account
    from app.repositories.locks import lock_counters

    lock_counters(session, fund_ids=[mf_world.fund_a])
    with pytest.raises(RuntimeError, match="must be locked before"):
        lock_counters(session, account_ids=[mf_world.current])
    session.rollback()

    session.get(Account, mf_world.current).notes = "changed"
    with pytest.raises(RuntimeError, match="unsaved changes"):
        lock_counters(session, account_ids=[mf_world.current])


def test_two_expenses_with_the_same_new_tag(world, db):
    """Before: the second insert broke the unique name and the expense was refused."""
    w = world
    add = lambda account: lambda: f.expense(
        w.api, w.uk, account, 5, w.groceries, tags=[{"name": "holiday"}])
    with gate(db, "tags") as release:
        with started(add(w.current), add(w.card)) as results:
            release(2)
            rows = results()
    assert db.count("tags") == 1
    assert [db.tag_names(r["transaction_id"]) for r in rows] == [["holiday"]] * 2

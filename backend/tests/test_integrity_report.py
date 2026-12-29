"""GET /ledger/{id}/integrity: access, read-only guarantee, scoping, output.

What each finding code means is covered case by case in
test_integrity_faults.py.
"""

from decimal import Decimal

import psycopg2
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from tests.support import factories as f
from tests.support.env import ENV
from tests.support.integrity import assert_integrity_clean, findings, report

D = Decimal


def test_empty_ledger_is_clean(world):
    rep = assert_integrity_clean(world.api, world.uk)
    assert rep["summary"]["checked"] == {
        "accounts": 3, "transactions": 0, "split_parents": 0, "transfers": 0,
        "mf_transactions": 0, "mutual_funds": 0, "asset_transactions": 0, "physical_assets": 0,
    }
    assert rep["summary"] == {
        "errors": 0, "warnings": 0, "by_code": {}, "checked": rep["summary"]["checked"],
        "truncated": False,
    }


def test_report_header(world):
    from app.version import __version__

    rep = report(world.api, world.uk)
    assert (rep["ledger_id"], rep["ledger_name"], rep["app_version"], rep["ok"]) == (
        world.uk, "UK", __version__, True)
    assert rep["findings"] == [] and rep["generated_at"]


def test_auth_jwt_or_api_key(world, client):
    w = world
    path = f"/ledger/{w.uk}/integrity"
    assert client.get(path).status_code == 401
    w.api.get(path)
    keyed = f.api_key_for(w.api)
    assert keyed.get(path)["ok"] is True
    w.api.delete(f"/user/api-tokens/{keyed.token_id}")
    keyed.get(path, expect=401)
    w.api.with_headers({"Authorization": "Bearer not-a-token"}).get(path, expect=401)


def test_other_users_and_missing_ledgers_are_404(world, bob_world):
    world.api.get(f"/ledger/{bob_world.ledger}/integrity", expect=404)
    bob_world.api.get(f"/ledger/{world.uk}/integrity", expect=404)
    world.api.get("/ledger/99999/integrity", expect=404)


def _busy_ledger(w):
    f.income(w.api, w.uk, w.current, "3000.00", w.salary, tags=[{"name": "work"}])
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "60.00"), (w.utilities, "40.00")])
    f.transfer(w.api, w.uk, w.current, w.card, "100.00", fee="1.50", fee_category=w.bank_fees)
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00")
    f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 30, "390.00", charges="5.00", category_id=w.charges)


def test_report_writes_nothing(mf_world, db):
    w = mf_world
    _busy_ledger(w)
    with db.unchanged():
        for _ in range(3):
            assert_integrity_clean(w.api, w.uk)


def test_with_an_api_key_only_the_tokens_last_use_changes(mf_world, db):
    w = mf_world
    _busy_ledger(w)
    keyed = f.api_key_for(w.api)
    assert db.scalar("SELECT last_used_at FROM api_tokens") is None
    before = db.fingerprint()
    assert keyed.get(f"/ledger/{w.uk}/integrity")["ok"] is True
    after = db.fingerprint()
    assert [name for name in before if before[name] != after[name]] == ["api_tokens"]
    assert db.scalar("SELECT last_used_at FROM api_tokens") is not None


def test_snapshot_transaction_refuses_writes(world, db):
    """The report's transaction is READ ONLY at the database, not by convention."""
    from app.database.connection import SessionLocal
    from app.services.integrity_service import begin_snapshot

    session = SessionLocal()
    try:
        session.execute(text("SELECT 1"))  # as the auth dependencies do, before the report
        begin_snapshot(session)
        settings = session.execute(text(
            "SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')"
        )).one()
        assert tuple(settings) == ("repeatable read", "on")
        with pytest.raises(DBAPIError, match="read-only transaction"):
            session.execute(text("UPDATE accounts SET balance = balance + 1"))
    finally:
        session.rollback()
        session.close()
    assert db.balance(world.current) == D("0.00")


def test_writes_work_right_after_a_report(world, db):
    """The read-only setting ends with the report's transaction; the pooled
    connection must not carry it into the next request."""
    w = world
    for _ in range(3):
        report(w.api, w.uk)
        f.expense(w.api, w.uk, w.current, "1.00", w.groceries)
    assert db.balance(w.current) == D("-3.00")


def test_report_is_not_blocked_by_an_open_write(world, db):
    """Another session holds an uncommitted UPDATE on an account; the report
    still answers, and from the committed data."""
    w = world
    f.income(w.api, w.uk, w.current, "10.00", w.salary)
    other = psycopg2.connect(**ENV.dsn())
    try:
        with other.cursor() as cur:
            cur.execute("UPDATE accounts SET balance = balance + 999 WHERE account_id = %s", (w.current,))
            assert_integrity_clean(w.api, w.uk)
    finally:
        other.rollback()
        other.close()


@pytest.mark.no_integrity_guard
def test_a_fault_in_one_ledger_stays_out_of_the_others_report(world2, db):
    w = world2
    f.income(w.api, w.uk, w.current, "10.00", w.salary)
    f.income(w.api, w.india, w.inr, "10.00", w.salary)
    db.execute("UPDATE accounts SET balance = 11, net_balance = 11 WHERE account_id = %(id)s", id=w.inr)
    assert_integrity_clean(w.api, w.uk)
    india = report(w.api, w.india)
    assert india["ok"] is False and india["summary"]["by_code"] == {"account_balance_mismatch": 1}
    (finding,) = india["findings"]
    assert (finding["severity"], finding["entity"]) == (
        "error", {"type": "account", "id": w.inr, "name": "INR savings"})
    assert (D(str(finding["stored"])), D(str(finding["expected"])), D(str(finding["difference"]))) == (
        D("11"), D("10"), D("1"))


@pytest.mark.no_integrity_guard
def test_findings_are_capped_at_500_but_counts_are_complete(world, db):
    w = world
    db.plant_transaction(w.current, credit=1, count=600, is_mf_transaction=True)
    db.execute("UPDATE accounts SET balance = 600, net_balance = opening_balance + 600 "
               "WHERE account_id = %(id)s", id=w.current)
    rep = report(w.api, w.uk)
    assert rep["ok"] is False
    assert rep["summary"]["by_code"] == {"flag_without_record": 600}
    assert (rep["summary"]["errors"], rep["summary"]["warnings"]) == (600, 0)
    assert rep["summary"]["truncated"] is True and len(rep["findings"]) == 500
    assert rep["summary"]["checked"]["transactions"] == 600


@pytest.mark.no_integrity_guard
def test_errors_are_listed_before_warnings(world, db):
    """category_is_group sorts before split_parent_without_splits by name, but
    it is a warning, so it comes second."""
    w = world
    other = f.expense(w.api, w.uk, w.current, "6.00", w.groceries)["transaction_id"]
    tid = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)["transaction_id"]
    db.execute("UPDATE transactions SET category_id = %(c)s WHERE transaction_id = %(t)s",
               c=w.living, t=tid)
    db.execute("UPDATE transactions SET is_split = true WHERE transaction_id = %(t)s", t=other)
    rep = report(w.api, w.uk)
    assert [(x["severity"], x["code"]) for x in rep["findings"]] == [
        ("error", "split_parent_without_splits"), ("warning", "category_is_group")]
    assert (rep["summary"]["errors"], rep["summary"]["warnings"], rep["ok"]) == (1, 1, False)
    assert findings(rep, "category_is_group")[0]["details"] == {"category_id": w.living}


@pytest.mark.no_integrity_guard
def test_warnings_alone_leave_ok_true(world, db):
    w = world
    tid = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)["transaction_id"]
    db.execute("UPDATE transactions SET category_id = %(c)s WHERE transaction_id = %(t)s",
               c=w.living, t=tid)
    rep = report(w.api, w.uk)
    assert rep["ok"] is True and rep["summary"]["by_code"] == {"category_is_group": 1}

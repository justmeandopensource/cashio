"""The generic transaction endpoints (GET, GET splits, PUT, DELETE
/ledger/{id}/transaction/{id}) are for income and expense rows of the path
ledger only (items 2-generic, 2-scope).

- A row that is missing, in another ledger or another user's gets the same
  404, so an id from elsewhere reveals nothing.
- Transfer, mutual-fund and physical-asset legs are refused with a 400 that
  names the endpoint to use: editing one leg alone would leave its partner
  rows out of step.
"""

from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import detail

D = Decimal
NOT_FOUND = "Transaction not found in this ledger"


def _call(api, method, ledger, transaction_id, expect):
    path = f"/ledger/{ledger}/transaction/{transaction_id}"
    if method == "GET":
        return api.get(path, expect=expect)
    if method == "SPLITS":
        return api.get(path + "/splits", expect=expect)
    if method == "PUT":
        return api.put(path, {"notes": "hijacked", "debit": 1}, expect=expect)
    return api.delete(path, expect=expect)


@pytest.mark.parametrize("method", ["GET", "SPLITS", "PUT", "DELETE"])
@pytest.mark.parametrize("case", ["wrong-ledger", "other-users-row", "foreign-ledger", "missing"])
def test_rows_outside_the_path_ledger_are_404(world2, bob_world, db, method, case):
    w, bob = world2, bob_world
    mine = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "6.00"), (w.utilities, "4.00")])["transaction_id"]
    his = f.expense(bob.api, bob.ledger, bob.account, "7.00", bob.category)["transaction_id"]
    ledger, transaction_id, message = {
        "wrong-ledger": (w.india, mine, NOT_FOUND),  # my row, through my other ledger
        "other-users-row": (w.uk, his, NOT_FOUND),  # his row, through my ledger
        "foreign-ledger": (bob.ledger, mine, "Ledger not found"),  # my row, through his ledger
        "missing": (w.uk, 99999, NOT_FOUND),
    }[case]
    with db.unchanged():
        body = _call(w.api, method, ledger, transaction_id, 404)
    assert detail(body) == message


def test_bob_cannot_reach_alices_row_through_her_ledger(world, bob_world, db):
    w = world
    mine = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)["transaction_id"]
    with db.unchanged():
        for method in ("GET", "SPLITS", "PUT", "DELETE"):
            assert detail(_call(bob_world.api, method, w.uk, mine, 404)) == "Ledger not found"


# -- linked legs ---------------------------------------------------------------

BODIES = [
    {"notes": "just a note"},
    {"debit": 1, "credit": 0},
    {"account_id": 1},
    {"category_id": None, "tags": []},
    {},
]


def test_put_on_a_transfer_leg_points_to_the_transfer_endpoint(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "40.00", fee="1.00", fee_category=w.bank_fees)
    with db.unchanged():
        for leg in db.transfer_legs(tid):
            for body in BODIES:
                got = w.api.put(f"/ledger/{w.uk}/transaction/{leg['transaction_id']}", body, expect=400)
                message = detail(got)
                assert f"Transaction {leg['transaction_id']} is one leg of a transfer" in message
                assert f"PUT /ledger/{w.uk}/transfer/{tid}" in message
                assert "Nothing was changed" in message


def test_put_and_delete_on_an_mf_leg_point_to_the_mf_endpoint(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00", charges="1.00", category_id=w.charges)
    mf_id = buy["mf_transaction_id"]
    leg = db.mf_row(mf_id)["financial_transaction_id"]
    target = f"/ledger/{w.uk}/mf-transaction/{mf_id}"
    with db.unchanged():
        for body in BODIES:
            message = detail(w.api.put(f"/ledger/{w.uk}/transaction/{leg}", body, expect=400))
            assert f"Transaction {leg} belongs to a mutual fund transaction" in message
            assert "cannot be edited on its own" in message
            assert f"PATCH {target}" in message and f"DELETE {target}" in message
        message = detail(w.api.delete(f"/ledger/{w.uk}/transaction/{leg}", expect=400))
        assert "cannot be deleted on its own" in message and f"DELETE {target}" in message
    assert db.balance(w.broker) == D("-101.00")


def test_put_and_delete_on_an_asset_leg_point_to_the_asset_endpoint(asset_world, db):
    w = asset_world
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, 2, "50.00")
    asset_tx = buy["asset_transaction_id"]
    leg = db.scalar("SELECT financial_transaction_id FROM asset_transactions")
    target = f"/ledger/{w.uk}/asset-transaction/{asset_tx}"
    with db.unchanged():
        for body in BODIES:
            message = detail(w.api.put(f"/ledger/{w.uk}/transaction/{leg}", body, expect=400))
            assert f"Transaction {leg} belongs to a physical asset transaction" in message
            assert f"PATCH {target}" in message and f"DELETE {target}" in message
        message = detail(w.api.delete(f"/ledger/{w.uk}/transaction/{leg}", expect=400))
        assert "cannot be deleted on its own" in message and f"DELETE {target}" in message
    assert db.balance(w.current) == D("-100.00")


def test_linked_legs_can_still_be_read(mf_world, db):
    """GET is not refused; a transfer leg's UUID comes back as a string."""
    w = mf_world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "40.00")
    src, dst = db.transfer_legs(tid)
    got = w.api.get(f"/ledger/{w.uk}/transaction/{src['transaction_id']}")
    assert (got["transfer_id"], got["transfer_type"], got["is_transfer"]) == (tid, "source", True)
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    leg = db.mf_row(buy["mf_transaction_id"])["financial_transaction_id"]
    got = w.api.get(f"/ledger/{w.uk}/transaction/{leg}")
    assert got["is_mf_transaction"] is True and got["transfer_id"] is None
    listed = w.api.get(f"/ledger/{w.uk}/transactions")["transactions"]
    assert [row["transfer_id"] for row in listed if row["is_transfer"]] == [tid, tid]
    by_account = w.api.get(f"/ledger/{w.uk}/account/{w.savings}/transactions")["transactions"]
    assert [row["transfer_id"] for row in by_account] == [tid]


# -- delete of plain rows ----------------------------------------------------------


@pytest.mark.parametrize("account, expected", [("current", "0.00"), ("card", "0.00")])
def test_delete_reverses_the_balance_and_removes_splits_and_tags(world, db, account, expected):
    w = world
    account_id = getattr(w, account)
    keep = f.income(w.api, w.uk, w.savings, "5.00", w.salary, tags=[{"name": "kept"}])["transaction_id"]
    doomed = f.split_expense(w.api, w.uk, account_id, [(w.groceries, "60.00"), (w.utilities, "40.00")],
                             tags=[{"name": "kept"}, {"name": "gone"}])["transaction_id"]
    assert abs(db.balance(account_id)) == D("100.00")
    assert w.api.delete(f"/ledger/{w.uk}/transaction/{doomed}") == {
        "message": "Transaction deleted successfully"}
    assert db.balance(account_id) == D(expected)
    assert db.count("transactions") == 1 and db.count("transaction_splits") == 0
    assert db.tag_names(keep) == ["kept"]
    assert db.count("transaction_tags") == 1
    w.api.get(f"/ledger/{w.uk}/transaction/{doomed}", expect=404)


def test_delete_income_takes_the_money_back(world, db):
    w = world
    tid = f.income(w.api, w.uk, w.current, "300.00", w.salary)["transaction_id"]
    w.api.delete(f"/ledger/{w.uk}/transaction/{tid}")
    assert db.balances(w.current) == (D("0.00"), D("1000.00"))
    w.api.delete(f"/ledger/{w.uk}/transaction/{tid}", expect=404)


def test_splits_endpoint_on_a_plain_row_is_404(world):
    w = world
    tid = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)["transaction_id"]
    body = w.api.get(f"/ledger/{w.uk}/transaction/{tid}/splits", expect=404)
    assert detail(body) == "No splits found for the given transaction ID"

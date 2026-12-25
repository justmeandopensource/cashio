"""Transfers: two legs that move together, with an optional fee (item 2-fee).

Storage rule under test: the source leg is debited amount + fee and, when
there is a fee, carries two splits ("Transfer amount" without a category and
"Transfer fee" with the fee's expense category). The destination is credited
the amount (same ledger) or destination_amount (cross-ledger).
"""

from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import D as money
from tests.support.api import detail

D = Decimal
WHEN = "2026-03-01T09:30:00"


def _put(w, transfer_id, source, destination, amount, expect=200, **kwargs):
    kwargs.setdefault("date", WHEN)
    return w.api.put(
        f"/ledger/{w.uk}/transfer/{transfer_id}",
        f.transfer_body(source, destination, amount, **kwargs),
        expect=expect,
    )


def _post(w, body, expect, api=None, ledger=None):
    return (api or w.api).post(
        f"/ledger/{ledger or w.uk}/transaction/transfer", body, expect=expect
    )


# -- create ------------------------------------------------------------------


def test_create_without_fee(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "250.00", date=WHEN, notes="to savings")
    src, dst = db.transfer_legs(tid)
    assert (src["account_id"], src["debit"], src["credit"]) == (w.current, D("250.00"), D("0.00"))
    assert (dst["account_id"], dst["credit"], dst["debit"]) == (w.savings, D("250.00"), D("0.00"))
    for leg in (src, dst):
        assert leg["is_transfer"] is True and leg["is_split"] is False
        assert leg["category_id"] is None and leg["notes"] == "to savings"
        assert not leg["is_mf_transaction"] and not leg["is_asset_transaction"]
    assert db.splits(src["transaction_id"]) == []
    assert db.balances(w.current) == (D("-250.00"), D("750.00"))
    assert db.balances(w.savings) == (D("250.00"), D("250.00"))


def test_create_with_fee_debits_amount_plus_fee(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00", fee="2.50", fee_category=w.bank_fees)
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], src["is_split"]) == (D("502.50"), True)
    assert (dst["credit"], dst["is_split"]) == (D("500.00"), False)
    assert db.splits(src["transaction_id"]) == [
        {"category_id": None, "credit": D("0.00"), "debit": D("500.00"), "notes": "Transfer amount"},
        {"category_id": w.bank_fees, "credit": D("0.00"), "debit": D("2.50"), "notes": "Transfer fee"},
    ]
    assert db.splits(dst["transaction_id"]) == []
    assert db.balance(w.current) == D("-502.50")
    assert db.balance(w.savings) == D("500.00")


def test_asset_to_liability_pays_the_debt_down(world, db):
    w = world
    f.expense(w.api, w.uk, w.card, "300.00", w.groceries)
    f.transfer(w.api, w.uk, w.current, w.card, "120.00")
    assert db.balance(w.current) == D("-120.00")
    assert db.balances(w.card) == (D("180.00"), D("180.00"))


def test_liability_to_asset_raises_the_debt(world, db):
    w = world
    f.transfer(w.api, w.uk, w.card, w.savings, "75.00", fee="3.00", fee_category=w.bank_fees)
    assert db.balance(w.card) == D("78.00")
    assert db.balance(w.savings) == D("75.00")


def test_cross_ledger_uses_destination_amount(world2, db):
    w = world2
    tid = f.transfer(w.api, w.uk, w.current, w.inr, "100.00", destination_amount="10500.00")
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], dst["credit"]) == (D("100.00"), D("10500.00"))
    assert db.balance(w.current) == D("-100.00")
    assert db.balance(w.inr) == D("10500.00")
    got = w.api.get(f"/ledger/transfer/{tid}")
    assert (got["source_ledger_name"], got["destination_ledger_name"]) == ("UK", "India")
    # Each ledger's list marks its leg as a cross-ledger transfer.
    for ledger in (w.uk, w.india):
        (row,) = w.api.get(f"/ledger/{ledger}/transactions")["transactions"]
        assert row["is_cross_ledger_transfer"] is True and row["transfer_id"] == tid


def test_tags_go_on_both_legs(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "10.00", tags=["rainy-day", "monthly"])
    src, dst = db.transfer_legs(tid)
    assert db.tag_names(src["transaction_id"]) == ["monthly", "rainy-day"]
    assert db.tag_names(dst["transaction_id"]) == ["monthly", "rainy-day"]
    assert db.count("tags") == 2


def test_amounts_are_rounded_before_adding(world, db):
    """10.005 + 0.335 is stored as 10.01 + 0.34: each part is rounded first,
    so the debit always equals the sum of its splits."""
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "10.005", fee="0.335", fee_category=w.bank_fees)
    src, dst = db.transfer_legs(tid)
    splits = db.splits(src["transaction_id"])
    assert [s["debit"] for s in splits] == [D("10.01"), D("0.34")]
    assert src["debit"] == D("10.35") == sum(s["debit"] for s in splits)
    assert dst["credit"] == D("10.01")
    assert db.balance(w.current) == D("-10.35")
    assert db.balance(w.savings) == D("10.01")


# -- create: refusals --------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"source_amount": 0},
        {"source_amount": -5},
        {"destination_amount": 0},
        {"fee_amount": -1, "fee_category_id": 1},
    ],
    ids=["zero-amount", "negative-amount", "zero-destination-amount", "negative-fee"],
)
def test_create_refuses_bad_amounts(world, db, change):
    w = world
    body = {**f.transfer_body(w.current, w.savings, "10.00"), **change}
    with db.unchanged():
        _post(w, body, 422)


def test_create_refuses_the_same_account(world, db):
    w = world
    with db.unchanged():
        _post(w, f.transfer_body(w.current, w.current, "10.00"), 422)


def test_create_refuses_destination_amount_within_one_ledger(world, db):
    w = world
    with db.unchanged():
        body = _post(w, f.transfer_body(w.current, w.savings, "10.00", destination_amount="12.00"), 400)
    assert "same ledger" in detail(body)


def test_create_cross_ledger_needs_destination_amount(world2, db):
    w = world2
    with db.unchanged():
        body = _post(w, f.transfer_body(w.current, w.inr, "10.00"), 400)
    assert "Destination amount is required" in detail(body)


def test_create_refuses_a_fee_without_a_category(world, db):
    w = world
    with db.unchanged():
        body = _post(w, f.transfer_body(w.current, w.savings, "10.00", fee="1.00"), 400)
    assert "fee_category_id is required" in detail(body)


@pytest.mark.parametrize("which", ["income", "group", "other-user", "missing"])
def test_create_refuses_a_bad_fee_category(world, bob_world, db, which):
    w = world
    category = {
        "income": w.salary,
        "group": w.living,
        "other-user": bob_world.category,
        "missing": 99999,
    }[which]
    with db.unchanged():
        body = _post(
            w, f.transfer_body(w.current, w.savings, "10.00", fee="1.00", fee_category=category), 400
        )
    assert "fee_category_id must be one of your expense categories" in detail(body)


def test_create_refuses_another_users_account(world, bob_world, db):
    w = world
    with db.unchanged():
        body = _post(w, f.transfer_body(w.current, bob_world.account, "10.00"), 400)
        assert "does not belong to the user" in detail(body)
        _post(w, f.transfer_body(bob_world.account, w.current, "10.00"), 400)
        _post(w, f.transfer_body(w.current, 99999, "10.00"), 404)


def test_create_needs_a_login(world, db, client):
    w = world
    with db.unchanged():
        response = client.post(
            f"/ledger/{w.uk}/transaction/transfer", json=f.transfer_body(w.current, w.savings, "10.00")
        )
    assert response.status_code == 401


# -- read --------------------------------------------------------------------


def test_get_without_fee_has_null_fee_fields(world):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "40.00")
    got = w.api.get(f"/ledger/transfer/{tid}")
    assert money(got["transfer_amount"]) == D("40.00")
    assert money(got["fee_amount"]) == 0
    assert got["fee_category_id"] is None and got["fee_category_name"] is None
    assert (got["source_account_name"], got["destination_account_name"]) == ("Current", "Savings")
    assert got["source_transaction"]["transfer_id"] == tid
    assert got["destination_transaction"]["transfer_type"] == "destination"


def test_get_refuses_bad_and_foreign_ids(world, bob_world):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "40.00")
    assert "valid UUID" in detail(w.api.get("/ledger/transfer/not-a-uuid", expect=400))
    w.api.get("/ledger/transfer/00000000-0000-4000-8000-000000000000", expect=404)
    bob_world.api.get(f"/ledger/transfer/{tid}", expect=404)


# -- update ------------------------------------------------------------------


def test_put_changes_the_amount_on_both_legs(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "100.00")
    _put(w, tid, w.current, w.savings, "120.00", notes="more")
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], dst["credit"]) == (D("120.00"), D("120.00"))
    assert src["notes"] == dst["notes"] == "more"
    assert db.balance(w.current) == D("-120.00")
    assert db.balance(w.savings) == D("120.00")
    assert db.count("transactions") == 2


def test_put_restating_the_fee_keeps_it(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00", fee="2.50", fee_category=w.bank_fees)
    _put(w, tid, w.current, w.savings, "400.00", fee="2.50", fee_category=w.bank_fees)
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], dst["credit"]) == (D("402.50"), D("400.00"))
    assert [(s["category_id"], s["debit"]) for s in db.splits(src["transaction_id"])] == [
        (None, D("400.00")), (w.bank_fees, D("2.50"))]
    assert db.balance(w.current) == D("-402.50")
    assert db.balance(w.savings) == D("400.00")


def test_put_changes_the_fee_and_its_category(world, db):
    w = world
    other = f.category(w.api, "Wire fees")["category_id"]
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00", fee="2.50", fee_category=w.bank_fees)
    _put(w, tid, w.current, w.savings, "500.00", fee="4.00", fee_category=other)
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], dst["credit"]) == (D("504.00"), D("500.00"))
    assert [(s["category_id"], s["debit"]) for s in db.splits(src["transaction_id"])] == [
        (None, D("500.00")), (other, D("4.00"))]
    assert db.balance(w.current) == D("-504.00")
    got = w.api.get(f"/ledger/transfer/{tid}")
    assert (money(got["fee_amount"]), got["fee_category_name"]) == (D("4.00"), "Wire fees")


def test_put_without_fee_amount_on_a_fee_transfer_is_refused(world, db):
    """An older client sends the fee-inclusive debit as source_amount and no
    fee. Accepting that would drop the fee and over-credit the destination."""
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00", fee="2.50", fee_category=w.bank_fees)
    with db.unchanged():
        body = _put(w, tid, w.current, w.savings, "502.50", expect=400)
    message = detail(body)
    assert "This transfer has a fee" in message and "nothing was changed" in message
    assert "source_amount=500.00" in message and "fee_amount=2.50" in message
    assert f"fee_category_id={w.bank_fees}" in message


@pytest.mark.parametrize("fee", [0, None], ids=["zero", "null"])
def test_put_with_fee_zero_or_null_removes_the_fee(world, db, fee):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00", fee="2.50", fee_category=w.bank_fees)
    body = {**f.transfer_body(w.current, w.savings, "500.00", date=WHEN), "fee_amount": fee}
    w.api.put(f"/ledger/{w.uk}/transfer/{tid}", body)
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], src["is_split"], dst["credit"]) == (D("500.00"), False, D("500.00"))
    assert db.count("transaction_splits") == 0
    assert db.balance(w.current) == D("-500.00")


def test_put_adds_a_fee_to_a_transfer_without_one(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00")
    _put(w, tid, w.current, w.savings, "500.00", fee="1.25", fee_category=w.bank_fees)
    src, dst = db.transfer_legs(tid)
    assert (src["debit"], src["is_split"], dst["credit"]) == (D("501.25"), True, D("500.00"))
    assert len(db.splits(src["transaction_id"])) == 2
    assert db.balance(w.current) == D("-501.25")
    assert db.balance(w.savings) == D("500.00")


def test_put_refuses_a_new_fee_without_or_with_a_bad_category(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "500.00")
    with db.unchanged():
        _put(w, tid, w.current, w.savings, "500.00", fee="1.00", expect=400)
        _put(w, tid, w.current, w.savings, "500.00", fee="1.00", fee_category=w.living, expect=400)
        _put(w, tid, w.current, w.savings, "500.00", fee="1.00", fee_category=w.salary, expect=400)


def test_put_moves_the_transfer_to_other_accounts(world, db):
    """Savings -> Current becomes Current -> Card: all three balances follow."""
    w = world
    tid = f.transfer(w.api, w.uk, w.savings, w.current, "200.00")
    assert db.balance(w.savings) == D("-200.00") and db.balance(w.current) == D("200.00")
    _put(w, tid, w.current, w.card, "200.00")
    src, dst = db.transfer_legs(tid)
    assert (src["account_id"], dst["account_id"]) == (w.current, w.card)
    assert db.balance(w.savings) == D("0.00")
    assert db.balance(w.current) == D("-200.00")
    assert db.balances(w.card) == (D("-200.00"), D("-200.00"))


def test_put_to_another_ledger_needs_destination_amount(world2, db):
    w = world2
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "200.00")
    with db.unchanged():
        body = _put(w, tid, w.current, w.inr, "200.00", expect=400)
    assert "Destination amount is required" in detail(body)
    _put(w, tid, w.current, w.inr, "200.00", destination_amount="21000.00")
    assert db.balance(w.savings) == D("0.00")
    assert db.balance(w.inr) == D("21000.00")
    assert db.balance(w.current) == D("-200.00")


def test_put_replaces_tags_on_both_legs(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "10.00", tags=["old"])
    _put(w, tid, w.current, w.savings, "10.00", tags=["new", "newer"])
    for leg in db.transfer_legs(tid):
        assert db.tag_names(leg["transaction_id"]) == ["new", "newer"]
    # tags omitted: left alone
    _put(w, tid, w.current, w.savings, "11.00")
    for leg in db.transfer_legs(tid):
        assert db.tag_names(leg["transaction_id"]) == ["new", "newer"]


def test_put_refuses_bad_ids_and_other_users(world, bob_world, db):
    w, bob = world, bob_world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, "10.00")
    body = f.transfer_body(w.current, w.savings, "20.00", date=WHEN)
    with db.unchanged():
        w.api.put(f"/ledger/{w.uk}/transfer/not-a-uuid", body, expect=400)
        w.api.put(f"/ledger/{w.uk}/transfer/00000000-0000-4000-8000-000000000000", body, expect=404)
        # Bob cannot edit Alice's transfer, through her ledger or his own
        bob.api.put(f"/ledger/{w.uk}/transfer/{tid}", body, expect=404)
        bob.api.put(f"/ledger/{bob.ledger}/transfer/{tid}", body, expect=404)
        # Alice cannot move her transfer onto Bob's account
        _put(w, tid, w.current, bob.account, "20.00", expect=403)
        _put(w, tid, w.current, 99999, "20.00", expect=404)
        _put(w, tid, w.current, w.current, "20.00", expect=422)
        _put(w, tid, w.current, w.savings, 0, expect=422)


# -- delete ------------------------------------------------------------------


@pytest.mark.parametrize("leg", ["source", "destination"])
def test_delete_by_either_leg_removes_both(world, db, leg):
    w = world
    f.income(w.api, w.uk, w.current, "1000.00", w.salary)
    tid = f.transfer(w.api, w.uk, w.current, w.card, "300.00", fee="5.00",
                     fee_category=w.bank_fees, tags=["x"])
    assert db.balance(w.current) == D("695.00") and db.balance(w.card) == D("-300.00")
    src, dst = db.transfer_legs(tid)
    target = src if leg == "source" else dst
    w.api.delete(f"/ledger/{w.uk}/transaction/{target['transaction_id']}")
    assert db.count("transactions", "transfer_id IS NOT NULL") == 0
    assert db.count("transaction_splits") == 0 and db.count("transaction_tags") == 0
    assert db.balances(w.current) == (D("1000.00"), D("2000.00"))
    assert db.balances(w.card) == (D("0.00"), D("0.00"))


def test_delete_cross_ledger_transfer_from_the_destination_ledger(world2, db):
    w = world2
    tid = f.transfer(w.api, w.uk, w.current, w.inr, "100.00", destination_amount="10500.00")
    _, dst = db.transfer_legs(tid)
    w.api.delete(f"/ledger/{w.india}/transaction/{dst['transaction_id']}")
    assert db.count("transactions") == 0
    assert db.balance(w.current) == D("0.00") and db.balance(w.inr) == D("0.00")

"""Mutual funds: AMCs, funds, buy, sell, switch, delete (items 2-quick,
2-scope, 2-category).

A buy or sell has a cash leg in ``transactions`` (is_mf_transaction) and a
record in ``mf_transactions``; the fund row keeps running counters. A switch
is two linked records (switch_out, switch_in) with no cash leg.
"""

from datetime import datetime
from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import detail

D = Decimal


def _counters(db, fund_id):
    row = db.fund(fund_id)
    return {
        "units": row["total_units"],
        "avg": row["average_cost_per_unit"],
        "invested": row["total_invested_cash"],
        "external": row["external_cash_invested"],
        "gain": row["total_realized_gain"],
    }


def _nav_state(db, fund_id):
    row = db.fund(fund_id)
    return row["latest_nav"], row["last_nav_update"], row["current_value"]


def _leg(db, mf_transaction_id):
    return db.transaction(db.mf_row(mf_transaction_id)["financial_transaction_id"])


# -- AMCs and funds ------------------------------------------------------------


def test_amc_crud(world, db):
    w = world
    created = f.amc(w.api, w.uk, "Vanguard")
    assert [a["name"] for a in w.api.get(f"/ledger/{w.uk}/amcs")] == ["Vanguard"]
    f.amc(w.api, w.uk, "Vanguard", expect=400)
    renamed = w.api.put(f"/ledger/{w.uk}/amc/{created['amc_id']}", {"name": "Vanguard UK"})
    assert renamed["name"] == "Vanguard UK"
    w.api.delete(f"/ledger/{w.uk}/amc/{created['amc_id']}")
    assert db.count("amcs") == 0


def test_amc_with_funds_cannot_be_deleted(mf_world, db):
    w = mf_world
    with db.unchanged():
        w.api.delete(f"/ledger/{w.uk}/amc/{w.amc}", expect=400)


def test_fund_crud(mf_world, db):
    w = mf_world
    fund = w.api.get(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}")
    assert (fund["name"], fund["amc_id"], D(str(fund["total_units"]))) == ("Fund A", w.amc, 0)
    with db.unchanged():
        assert "already exists" in detail(f.fund(w.api, w.uk, w.amc, "Fund A", expect=400))
    updated = w.api.put(
        f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", {"name": "Fund A acc", "code": "VWRP.L", "amc_id": w.amc}
    )
    assert (updated["name"], updated["code"]) == ("Fund A acc", "VWRP.L")
    w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/update-nav", {"latest_nav": 12.5})
    assert db.fund(w.fund_a)["latest_nav"] == D("12.5000")
    assert len(w.api.get(f"/ledger/{w.uk}/mutual-funds")) == 2
    w.api.delete(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}")
    assert db.count("mutual_funds") == 1


def test_fund_with_units_cannot_be_deleted(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    with db.unchanged():
        w.api.delete(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", expect=400)


def test_fund_with_history_cannot_be_deleted(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 10, "120.00")
    with db.unchanged():
        body = w.api.delete(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", expect=400)
        assert "2 transactions" in detail(body)


def test_fund_amc_must_be_in_the_funds_ledger(mf_world, db):
    w = f.add_india(mf_world)
    india_amc = f.amc(w.api, w.india, "HDFC")["amc_id"]
    with db.unchanged():
        for bad in (india_amc, 99999):
            body = f.fund(w.api, w.uk, bad, "Stray fund", expect=400)
            assert "AMC not found in this ledger" in detail(body)
            w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", {"amc_id": bad}, expect=400)


def test_fund_update_does_not_recheck_an_unchanged_amc(mf_world, db):
    """A fund whose stored AMC is in another ledger (legacy data) can still
    be renamed: only a changed amc_id is checked."""
    w = f.add_india(mf_world)
    india_amc = f.amc(w.api, w.india, "HDFC")["amc_id"]
    db.execute("UPDATE mutual_funds SET amc_id = %(a)s WHERE mutual_fund_id = %(f)s",
               a=india_amc, f=w.fund_a)
    w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", {"name": "Renamed", "amc_id": india_amc})
    assert db.fund(w.fund_a)["name"] == "Renamed"


# -- buy -------------------------------------------------------------------------


def test_buy_without_charges(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00", date="2026-02-01T00:00:00")
    row = db.mf_row(buy["mf_transaction_id"])
    assert (row["transaction_type"], row["units"], row["nav_per_unit"]) == ("buy", D("10.000"), D("10.0000"))
    assert (row["total_amount"], row["amount_excluding_charges"], row["other_charges"]) == (
        D("100.00"), D("100.00"), D("0.00"))
    assert (row["account_id"], row["target_fund_id"], row["linked_transaction_id"]) == (w.broker, None, None)
    leg = _leg(db, buy["mf_transaction_id"])
    assert (leg["account_id"], leg["debit"], leg["credit"]) == (w.broker, D("100.00"), D("0.00"))
    assert leg["is_mf_transaction"] is True and leg["is_split"] is False
    assert leg["category_id"] is None and leg["is_transfer"] is False
    assert leg["notes"] == "MF Buy: Fund A 10.000 units at NAV 10.0000"
    assert db.balances(w.broker) == (D("-100.00"), D("4900.00"))
    assert _counters(db, w.fund_a) == {
        "units": D("10.000"), "avg": D("10.0000"), "invested": D("100.0000"),
        "external": D("100.0000"), "gain": D("0.0000")}
    fund = db.fund(w.fund_a)
    assert (fund["latest_nav"], fund["current_value"]) == (D("10.0000"), D("100.00"))


def test_buy_with_charges_splits_the_cash_leg(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 50, "1000.00", charges="5.00", category_id=w.charges)
    row = db.mf_row(buy["mf_transaction_id"])
    assert (row["total_amount"], row["amount_excluding_charges"], row["other_charges"]) == (
        D("1005.00"), D("1000.00"), D("5.00"))
    leg = _leg(db, buy["mf_transaction_id"])
    assert (leg["debit"], leg["is_split"]) == (D("1005.00"), True)
    assert db.splits(leg["transaction_id"]) == [
        {"category_id": None, "credit": D("0.00"), "debit": D("1000.00"), "notes": "MF purchase"},
        {"category_id": w.charges, "credit": D("0.00"), "debit": D("5.00"), "notes": "Charges"},
    ]
    assert db.balance(w.broker) == D("-1005.00")
    # Charges are an expense, not part of the cost basis.
    assert _counters(db, w.fund_a)["invested"] == D("1000.0000")
    assert _counters(db, w.fund_a)["avg"] == D("20.0000")


def test_second_buy_averages_the_cost(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "140.00")
    assert _counters(db, w.fund_a) == {
        "units": D("20.000"), "avg": D("12.0000"), "invested": D("240.0000"),
        "external": D("240.0000"), "gain": D("0.0000")}
    fund = db.fund(w.fund_a)
    assert (fund["latest_nav"], fund["current_value"]) == (D("14.0000"), D("280.00"))
    assert db.balance(w.broker) == D("-240.00")


def _buy_body(w, **changes):
    body = {
        "mutual_fund_id": w.fund_a, "transaction_type": "buy", "units": 10,
        "amount_excluding_charges": 100.0, "other_charges": 0, "account_id": w.broker,
        "transaction_date": f.DAY,
    }
    body.update(changes)
    return {k: v for k, v in body.items() if v is not ...}


def test_buy_refusals(mf_world, bob_world, db):
    w = f.add_india(mf_world)
    india_amc = f.amc(w.api, w.india, "HDFC")["amc_id"]
    india_fund = f.fund(w.api, w.india, india_amc, "India fund")["mutual_fund_id"]
    url = f"/ledger/{w.uk}/mf-transaction/buy"
    cases = [
        (_buy_body(w, account_id=...), 400, "Account ID required"),
        (_buy_body(w, account_id=w.inr), 404, "Account not found"),
        (_buy_body(w, account_id=bob_world.account), 404, "Account not found"),
        (_buy_body(w, mutual_fund_id=india_fund), 404, "Mutual fund not found"),
        (_buy_body(w, mutual_fund_id=99999), 404, "Mutual fund not found"),
        (_buy_body(w, other_charges=5), 400, "Expense category is required"),
        (_buy_body(w, other_charges=5, expense_category_id=w.living), 400, "Invalid expense category"),
        (_buy_body(w, other_charges=5, expense_category_id=w.salary), 400, "Invalid expense category"),
        (_buy_body(w, other_charges=5, expense_category_id=bob_world.category), 400,
         "Invalid expense category"),
        (_buy_body(w, linked_transaction_id=1), 400, "linked_transaction_id cannot be set"),
        (_buy_body(w, target_fund_id=w.fund_b), 400, "target_fund_id is only for switches"),
        (_buy_body(w, transaction_type="sell"), 400, "buy transactions only"),
        (_buy_body(w, units=0), 422, ""),
        (_buy_body(w, amount_excluding_charges=0), 422, ""),
        (_buy_body(w, other_charges=-1), 422, ""),
    ]
    with db.unchanged():
        for body, status, message in cases:
            got = w.api.post(url, body, expect=status)
            assert message in detail(got), (body, got)
    assert db.count("mf_transactions") == 0 and db.count("transactions") == 0


# -- sell ------------------------------------------------------------------------


def test_partial_sell_with_charges(mf_world, db):
    """Sell 30 of 100 units for 390.00 with 5.00 charges: the account gets the
    net 385.00; the splits show the gross credit and the charge."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00", date="2026-02-01T00:00:00")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 30, "390.00", charges="5.00",
                     category_id=w.charges, date="2026-02-02T00:00:00")
    row = db.mf_row(sell["mf_transaction_id"])
    assert (row["total_amount"], row["amount_excluding_charges"], row["other_charges"]) == (
        D("385.00"), D("390.00"), D("5.00"))
    assert (row["cost_basis_of_units_sold"], row["realized_gain"], row["nav_per_unit"]) == (
        D("300.00"), D("90.00"), D("13.0000"))
    leg = _leg(db, sell["mf_transaction_id"])
    assert (leg["credit"], leg["debit"], leg["is_split"], leg["is_mf_transaction"]) == (
        D("385.00"), D("0.00"), True, True)
    assert db.splits(leg["transaction_id"]) == [
        {"category_id": None, "credit": D("390.00"), "debit": D("0.00"), "notes": "MF redemption"},
        {"category_id": w.charges, "credit": D("0.00"), "debit": D("5.00"), "notes": "Charges"},
    ]
    assert db.balance(w.broker) == D("-615.00")
    assert _counters(db, w.fund_a) == {
        "units": D("70.000"), "avg": D("10.0000"), "invested": D("700.0000"),
        "external": D("700.0000"), "gain": D("90.0000")}
    fund = db.fund(w.fund_a)
    assert (fund["latest_nav"], fund["current_value"]) == (D("13.0000"), D("910.00"))


def test_selling_everything_leaves_exactly_zero_invested(mf_world, db):
    """3 units for 100.00 is 33.3333 a unit; 3 x 33.3333 is 99.9999. Selling
    all units uses the invested total itself, so no residue is left."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 3, "100.00")
    assert _counters(db, w.fund_a)["avg"] == D("33.3333")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 3, "120.00")
    row = db.mf_row(sell["mf_transaction_id"])
    assert (row["cost_basis_of_units_sold"], row["realized_gain"]) == (D("100.00"), D("20.00"))
    assert _counters(db, w.fund_a) == {
        "units": D("0.000"), "avg": D("0.0000"), "invested": D("0.0000"),
        "external": D("0.0000"), "gain": D("20.0000")}
    assert db.balance(w.broker) == D("20.00")
    assert db.fund(w.fund_a)["current_value"] == D("0.00")


def test_sell_refusals(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    with db.unchanged():
        body = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 10.001, "100.00", expect=400)
        assert "Insufficient units" in detail(body)
        f.mf_sell(w.api, w.uk, w.fund_b, w.broker, 1, "10.00", expect=400)  # nothing held
        f.mf_sell(w.api, w.uk, w.fund_a, None, 1, "10.00", expect=400)
        f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "10.00", charges="1.00", expect=400)
        f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "10.00", charges="1.00",
                  category_id=w.living, expect=400)
        f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "10.00", linked_transaction_id=1, expect=400)
        f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "10.00", target_fund_id=w.fund_b, expect=400)
        w.api.post(f"/ledger/{w.uk}/mf-transaction/sell", _buy_body(w), expect=400)


@pytest.mark.parametrize("charges", ["10.00", "10.004", "12.00"])
def test_charges_must_be_less_than_the_sale(mf_world, db, charges):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    with db.unchanged():
        body = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "10.00", charges=charges,
                         category_id=w.charges, expect=400)
        assert "must be less than the sale amount" in detail(body)


# -- switch ----------------------------------------------------------------------


def _two_funds(w):
    """A: 100 units for 1000.00; B: 50 units for 1000.00."""
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00", date="2026-01-10T00:00:00")
    f.mf_buy(w.api, w.uk, w.fund_b, w.broker, 50, "1000.00", date="2026-01-10T00:00:00")


def test_switch_links_two_rows_and_moves_no_cash(mf_world, db):
    w = mf_world
    _two_funds(w)
    before = db.balances(w.broker)
    out, into = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00",
                            date="2026-02-10T00:00:00")
    out, into = db.mf_row(out["mf_transaction_id"]), db.mf_row(into["mf_transaction_id"])
    assert (out["transaction_type"], out["mutual_fund_id"], out["target_fund_id"]) == (
        "switch_out", w.fund_a, w.fund_b)
    assert (into["transaction_type"], into["mutual_fund_id"], into["target_fund_id"]) == (
        "switch_in", w.fund_b, w.fund_a)
    assert out["linked_transaction_id"] == into["mf_transaction_id"]
    assert into["linked_transaction_id"] == out["mf_transaction_id"]
    for row in (out, into):
        assert row["account_id"] is None and row["financial_transaction_id"] is None
    assert (out["units"], out["nav_per_unit"], out["total_amount"]) == (D("40.000"), D("12.0000"), D("480.00"))
    assert (out["cost_basis_of_units_sold"], out["realized_gain"]) == (D("400.00"), D("80.00"))
    assert (into["units"], into["nav_per_unit"], into["total_amount"]) == (D("20.000"), D("24.0000"), D("480.00"))
    # The units arrive at what they were worth, not at the source's cost.
    assert into["cost_basis_of_units_sold"] == D("480.00")

    assert db.balances(w.broker) == before
    assert db.count("transactions") == 2  # the two buys; the switch added none
    a, b = _counters(db, w.fund_a), _counters(db, w.fund_b)
    assert (a["units"], a["avg"], a["invested"], a["gain"]) == (
        D("60.000"), D("10.0000"), D("600.0000"), D("80.0000"))
    assert (b["units"], b["avg"], b["invested"], b["gain"], b["external"]) == (
        D("70.000"), D("21.1429"), D("1480.0000"), D("0.0000"), D("1000.0000"))
    assert (db.fund(w.fund_a)["latest_nav"], db.fund(w.fund_a)["current_value"]) == (D("12.0000"), D("720.00"))
    assert (db.fund(w.fund_b)["latest_nav"], db.fund(w.fund_b)["current_value"]) == (D("24.0000"), D("1680.00"))


def test_switch_refusals(mf_world, bob_world, db):
    w = f.add_india(mf_world)
    india_amc = f.amc(w.api, w.india, "HDFC")["amc_id"]
    india_fund = f.fund(w.api, w.india, india_amc, "India fund")["mutual_fund_id"]
    _two_funds(w)
    with db.unchanged():
        same = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_a, 1, "10.00", 1, "10.00", expect=400)
        assert "same fund" in detail(same)
        f.mf_switch(w.api, w.uk, w.fund_a, india_fund, 1, "10.00", 1, "10.00", expect=404)
        f.mf_switch(w.api, w.uk, india_fund, w.fund_a, 1, "10.00", 1, "10.00", expect=404)
        f.mf_switch(w.api, w.uk, w.fund_a, 99999, 1, "10.00", 1, "10.00", expect=404)
        short = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 100.001, "10.00", 1, "10.00", expect=400)
        assert "Insufficient units" in detail(short)
        f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 0, "10.00", 1, "10.00", expect=422)
        f.mf_switch(bob_world.api, w.uk, w.fund_a, w.fund_b, 1, "10.00", 1, "10.00", expect=404)


# -- delete ----------------------------------------------------------------------


def test_delete_buy_restores_everything(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy['mf_transaction_id']}")
    assert db.count("mf_transactions") == 0 and db.count("transactions") == 0
    assert db.balances(w.broker) == (D("0.00"), D("5000.00"))
    assert _counters(db, w.fund_a) == {
        "units": D("0.000"), "avg": D("0.0000"), "invested": D("0.0000"),
        "external": D("0.0000"), "gain": D("0.0000")}


def test_delete_buy_with_charges_removes_the_splits(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "140.00", charges="2.00", category_id=w.charges)
    assert db.balance(w.broker) == D("-242.00")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy['mf_transaction_id']}")
    assert db.count("transaction_splits") == 0 and db.count("transactions") == 1
    assert db.balance(w.broker) == D("-100.00")
    assert _counters(db, w.fund_a) == {
        "units": D("10.000"), "avg": D("10.0000"), "invested": D("100.0000"),
        "external": D("100.0000"), "gain": D("0.0000")}


def test_delete_sell_puts_units_cost_and_gain_back(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 30, "390.00", charges="5.00", category_id=w.charges)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{sell['mf_transaction_id']}")
    assert db.count("mf_transactions") == 1 and db.count("transactions") == 1
    assert db.count("transaction_splits") == 0
    assert db.balance(w.broker) == D("-1000.00")
    assert _counters(db, w.fund_a) == {
        "units": D("100.000"), "avg": D("10.0000"), "invested": D("1000.0000"),
        "external": D("1000.0000"), "gain": D("0.0000")}


@pytest.mark.parametrize("side", [0, 1], ids=["by-switch-out", "by-switch-in"])
def test_delete_switch_by_either_row_removes_both(mf_world, db, side):
    w = mf_world
    _two_funds(w)
    rows = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00",
                       date="2026-02-10T00:00:00")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{rows[side]['mf_transaction_id']}")
    assert db.count("mf_transactions", "transaction_type IN ('switch_out', 'switch_in')") == 0
    assert db.count("mf_transactions") == 2
    a, b = _counters(db, w.fund_a), _counters(db, w.fund_b)
    assert (a["units"], a["invested"], a["gain"], a["avg"]) == (
        D("100.000"), D("1000.0000"), D("0.0000"), D("10.0000"))
    assert (b["units"], b["invested"], b["gain"], b["avg"]) == (
        D("50.000"), D("1000.0000"), D("0.0000"), D("20.0000"))
    # Both funds go back to the NAV of their latest remaining record.
    assert _nav_state(db, w.fund_a) == (D("10.0000"), datetime(2026, 1, 10), D("1000.00"))
    assert _nav_state(db, w.fund_b) == (D("20.0000"), datetime(2026, 1, 10), D("1000.00"))


def test_delete_switch_keeps_a_nav_set_after_it(mf_world, db):
    """Only a NAV that came from the switch is taken back."""
    w = mf_world
    _two_funds(w)
    out, _ = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00",
                         date="2026-02-10T00:00:00")
    w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_b}/update-nav", {"latest_nav": 25})
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{out['mf_transaction_id']}")
    assert _nav_state(db, w.fund_a) == (D("10.0000"), datetime(2026, 1, 10), D("1000.00"))
    nav, when, value = _nav_state(db, w.fund_b)
    assert (nav, value) == (D("25.0000"), D("1250.00"))
    assert when > datetime(2026, 2, 10)


def test_delete_switch_with_a_utc_date_still_reverts_the_nav(mf_world, db):
    w = mf_world
    _two_funds(w)
    _, into = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00",
                          date="2026-02-10T09:30:00.123Z")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{into['mf_transaction_id']}")
    assert [_nav_state(db, fund)[0] for fund in (w.fund_a, w.fund_b)] == [D("10.0000"), D("20.0000")]


@pytest.mark.parametrize("side", [0, 1], ids=["by-switch-out", "by-switch-in"])
def test_delete_switch_is_refused_whole_when_its_units_are_gone(mf_world, db, side):
    """The switched-in units have been sold, so the switch cannot be undone.
    The refusal must leave both funds as they were, whichever row is sent."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00")
    rows = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00")
    f.mf_sell(w.api, w.uk, w.fund_b, w.broker, 15, "375.00")
    with db.unchanged():
        body = w.api.delete(f"/ledger/{w.uk}/mf-transaction/{rows[side]['mf_transaction_id']}", expect=400)
        assert "Insufficient units" in detail(body)


def test_delete_does_not_follow_a_link_into_another_ledger(mf_world, db):
    """A row whose linked_transaction_id points into another ledger (only
    possible in old data) must not take that other row with it."""
    w = f.add_india(mf_world)
    india_amc = f.amc(w.api, w.india, "HDFC")["amc_id"]
    india_fund = f.fund(w.api, w.india, india_amc, "India fund")["mutual_fund_id"]
    theirs = f.mf_buy(w.api, w.india, india_fund, w.inr, 5, "500.00")["mf_transaction_id"]
    ours = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")["mf_transaction_id"]
    db.execute("UPDATE mf_transactions SET linked_transaction_id = %(t)s WHERE mf_transaction_id = %(o)s",
               t=theirs, o=ours)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{ours}")
    assert db.count("mf_transactions", "mf_transaction_id = %(t)s", t=theirs) == 1
    assert db.fund(india_fund)["total_units"] == D("5.000")
    assert db.balance(w.inr) == D("-500.00")


def test_delete_and_patch_are_scoped_to_the_ledger(mf_world, bob_world, db):
    w = f.add_india(mf_world)
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")["mf_transaction_id"]
    with db.unchanged():
        w.api.delete(f"/ledger/{w.india}/mf-transaction/{buy}", expect=404)
        w.api.patch(f"/ledger/{w.india}/mf-transaction/{buy}", {"notes": "x"}, expect=404)
        w.api.delete(f"/ledger/{w.uk}/mf-transaction/99999", expect=404)
        bob_world.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy}", expect=404)
        bob_world.api.delete(f"/ledger/{bob_world.ledger}/mf-transaction/{buy}", expect=404)
    w.api.patch(f"/ledger/{w.uk}/mf-transaction/{buy}", {"notes": "first tranche"})
    assert db.mf_row(buy)["notes"] == "first tranche"
    # The cash leg keeps its generated note.
    assert _leg(db, buy)["notes"].startswith("MF Buy: Fund A")


def test_listings(mf_world):
    w = mf_world
    _two_funds(w)
    f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00")
    rows = w.api.get(f"/ledger/{w.uk}/mf-transactions")
    assert sorted(r["transaction_type"] for r in rows) == ["buy", "buy", "switch_in", "switch_out"]
    of_a = w.api.get(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/transactions")
    assert sorted(r["transaction_type"] for r in of_a) == ["buy", "switch_out"]
    assert {r["account_name"] for r in of_a if r["transaction_type"] == "buy"} == {"Broker cash"}
    assert {r["target_fund_name"] for r in of_a if r["transaction_type"] == "switch_out"} == {"Fund B"}
    w.api.get(f"/ledger/{w.uk}/mutual-fund/99999/transactions", expect=404)


# -- cost basis ------------------------------------------------------------------
# The average cost is always invested cash / units; a sell's cost is its share
# of invested cash, rounded once to the 2 decimals its record stores.


def test_sell_then_delete_restores_the_fund_exactly(mf_world, db):
    """3 units for 100.00 is 33.3333 a unit, which does not round."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 3, "100.00")
    before = _counters(db, w.fund_a)
    for units in (1, 2, 3):
        sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, units, "40.00")
        w.api.delete(f"/ledger/{w.uk}/mf-transaction/{sell['mf_transaction_id']}")
        assert _counters(db, w.fund_a) == before


def test_the_fund_always_equals_the_sum_of_its_records(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 3, "100.00")
    f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "40.00")
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, "7.123", "251.37")
    f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, "2.777", "99.99", "1.234", "99.99")
    f.mf_sell(w.api, w.uk, w.fund_a, w.broker, "0.001", "0.04")
    sums = db.one(
        "SELECT sum(CASE WHEN transaction_type = 'buy' THEN units ELSE -units END) AS units,"
        " sum(CASE WHEN transaction_type = 'buy' THEN amount_excluding_charges"
        "     ELSE -cost_basis_of_units_sold END) AS invested,"
        " sum(realized_gain) AS gain FROM mf_transactions WHERE mutual_fund_id = %(id)s", id=w.fund_a)
    fund = _counters(db, w.fund_a)
    assert (fund["units"], fund["invested"], fund["gain"]) == (sums["units"], sums["invested"], sums["gain"])
    assert fund["avg"] == round(fund["invested"] / fund["units"], 4)


def test_a_drifted_average_is_corrected_by_the_next_trade(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00")
    db.execute("UPDATE mutual_funds SET average_cost_per_unit = 11 WHERE mutual_fund_id = %(id)s", id=w.fund_a)
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 10, "120.00")
    assert db.mf_row(sell["mf_transaction_id"])["cost_basis_of_units_sold"] == D("100.00")
    assert _counters(db, w.fund_a)["avg"] == D("10.0000")


def test_units_round_once_and_the_fund_follows_the_records(mf_world, db):
    """10.0005 is stored as 10.001 in the record; the fund must move by that,
    or a buy and a sell of it would leave the fund off its records."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, "10.0005", "100.00")
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, "10.0005", "100.00")
    assert _counters(db, w.fund_a)["units"] == D("20.002")
    f.mf_sell(w.api, w.uk, w.fund_a, w.broker, "10.0005", "120.00")
    assert _counters(db, w.fund_a)["units"] == D("10.001")
    f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, "1.0005", "12.00", "2.0005", "12.00")
    assert (_counters(db, w.fund_a)["units"], _counters(db, w.fund_b)["units"]) == (D("9.000"), D("2.001"))


# -- liability accounts and rounding ---------------------------------------------
# A liability's balance is what is owed: a debit raises it, a credit lowers it.


def test_buy_on_a_liability_account_raises_the_debt(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.card, 10, "100.00")
    assert db.balances(w.card) == (D("100.00"), D("100.00"))
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy['mf_transaction_id']}")
    assert db.balances(w.card) == (D("0.00"), D("0.00"))


def test_sell_into_a_liability_account_lowers_the_debt(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.card, 4, "48.00")
    assert db.balances(w.card) == (D("-48.00"), D("-48.00"))
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{sell['mf_transaction_id']}")
    assert db.balances(w.card) == (D("0.00"), D("0.00"))


def test_charges_on_a_liability_account(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.card, 10, "100.00", charges="5.00", category_id=w.utilities)
    assert db.balance(w.card) == D("105.00")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.card, 4, "48.00", charges="3.00", category_id=w.utilities)
    assert db.balance(w.card) == D("60.00")
    for row in (sell, buy):
        w.api.delete(f"/ledger/{w.uk}/mf-transaction/{row['mf_transaction_id']}")
    assert db.balances(w.card) == (D("0.00"), D("0.00"))


@pytest.mark.parametrize("account, before, after", [("broker", "-105.00", "0.00"), ("card", "105.00", "0.00")])
def test_delete_reverses_a_legacy_separate_charge_leg(mf_world, db, account, before, after):
    """Old rows keep the charges as a second cash leg (82 of them in
    production on 2026-12-29). No endpoint writes that shape any more, so it
    is planted by SQL; the delete must reverse both legs."""
    w = mf_world
    account_id = getattr(w, account)
    buy = f.mf_buy(w.api, w.uk, w.fund_a, account_id, 10, "100.00")["mf_transaction_id"]
    charge = f.expense(w.api, w.uk, account_id, "5.00", w.utilities)["transaction_id"]
    db.execute("UPDATE transactions SET is_mf_transaction = true WHERE transaction_id = %(id)s", id=charge)
    db.execute(
        "UPDATE mf_transactions SET linked_charge_transaction_id = %(charge)s, other_charges = 5, "
        "total_amount = 105 WHERE mf_transaction_id = %(id)s",
        charge=charge, id=buy,
    )
    assert db.balance(account_id) == D(before)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy}")
    assert db.balance(account_id) == D(after)
    assert db.count("transactions") == 0


def test_amounts_round_half_up_once_and_everything_follows(mf_world, db):
    """100.005 is 100.01 in the cash leg, the balance, the record and the fund.
    The positive starting balance matters: -100.005 alone would round to
    -100.01 like the leg and hide an unrounded booking."""
    w = mf_world
    f.income(w.api, w.uk, w.savings, "500.00", w.salary)
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.savings, 10, "100.005", charges="1.005", category_id=w.utilities)
    row = db.mf_row(buy["mf_transaction_id"])
    assert (row["amount_excluding_charges"], row["other_charges"], row["total_amount"]) == (
        D("100.01"), D("1.01"), D("101.02"))
    assert _leg(db, buy["mf_transaction_id"])["debit"] == D("101.02")
    assert db.balance(w.savings) == D("398.98")
    assert _counters(db, w.fund_a)["invested"] == D("100.0100")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy['mf_transaction_id']}")
    assert db.balance(w.savings) == D("500.00")
    assert _counters(db, w.fund_a)["invested"] == D("0.0000")


def test_an_amount_that_rounds_to_nothing_is_refused(mf_world, db):
    w = mf_world
    with db.unchanged():
        body = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 1, "0.004", expect=400)
        assert "greater than 0" in detail(body)
        body = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, "0.0004", "10.00", expect=400)
        assert "Units must be greater than 0" in detail(body)
    # A switch checks both sides before it writes the first.
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    with db.unchanged():
        f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 1, "10.00", 1, "0.004", expect=400)
        f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 1, "10.00", "0.0004", "10.00", expect=400)


# -- deleting a purchase whose cost a later sale used --------------------------------


@pytest.mark.parametrize("first, second, sold", [
    ("100.00", "1000.00", 50),   # would leave 50 units with -400.00 invested
    ("100.00", "1000.00", 100),  # no units, -900.00
    ("1000.00", "10.00", 100),   # no units, 81.82
])
def test_a_buy_whose_cost_was_sold_cannot_be_deleted(mf_world, db, first, second, sold):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, first)
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, second)
    sale = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, sold, "500.00")
    path = f"/ledger/{w.uk}/mf-transaction"
    with db.unchanged():
        body = w.api.delete(f"{path}/{buy['mf_transaction_id']}", expect=400)
        assert "Delete the later records first" in detail(body)
    w.api.delete(f"{path}/{sale['mf_transaction_id']}")
    w.api.delete(f"{path}/{buy['mf_transaction_id']}")
    assert db.fund(w.fund_a)["total_invested_cash"] == D(first)


def test_a_cent_of_old_rounding_does_not_block_a_delete(mf_world, db):
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    db.execute("UPDATE mutual_funds SET total_invested_cash = 100.0100 WHERE mutual_fund_id = %(id)s",
               id=w.fund_a)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy['mf_transaction_id']}")
    assert db.fund(w.fund_a)["total_invested_cash"] == 0


# -- bulk NAV ------------------------------------------------------------------------


def _bulk(w, *items, expect=200):
    updates = [dict(zip(("mutual_fund_id", "latest_nav", "nav_date"), item)) for item in items]
    return w.api.put(f"/ledger/{w.uk}/mutual-funds/bulk-update-nav", {"updates": updates}, expect=expect)


def test_bulk_nav_updates_every_fund(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    body = _bulk(w, (w.fund_a, 12.34567, "15-01-2026"), (w.fund_b, 3, "14-01-2026"))
    assert body == {"updated_funds": [w.fund_a, w.fund_b], "total_updated": 2}
    assert _nav_state(db, w.fund_a) == (D("12.3457"), datetime(2026, 1, 15), D("123.46"))
    assert _nav_state(db, w.fund_b)[:2] == (D("3.0000"), datetime(2026, 1, 14))


def test_one_bad_item_refuses_the_whole_bulk_nav(mf_world, db):
    w = mf_world
    good = (w.fund_b, 12, "15-01-2026")
    with db.unchanged():
        for bad, reason in (
            ((w.fund_a, 12, "2026-01-15"), "nav_date must be DD-MM-YYYY"),
            ((w.fund_a, 0.00001, "15-01-2026"), "greater than 0"),
        ):
            message = detail(_bulk(w, good, bad, expect=400))
            assert f"Mutual fund {w.fund_a}" in message and reason in message
        assert "more than once" in detail(_bulk(w, good, good, expect=400))
        assert "999" in detail(_bulk(w, good, (999, 12, "15-01-2026"), expect=400))


def test_the_nightly_job_counts_an_unusable_price_as_failed(mf_world, db):
    """One bad price must not stop the other funds."""
    import asyncio

    from app.schemas.mutual_funds_schema import NavFetchResult
    from app.services import auto_nav_update_service as job

    w = mf_world
    for fund_id, name, code in ((w.fund_a, "Fund A", "AAA"), (w.fund_b, "Fund B", "BBB")):
        w.api.put(f"/ledger/{w.uk}/mutual-fund/{fund_id}", {"name": name, "code": code, "amc_id": w.amc})

    async def fetch(codes):
        dates = {"AAA": "not a date", "BBB": "15-01-2026"}
        return [NavFetchResult(scheme_code=c, success=True, nav_value=7, nav_date=dates[c]) for c in codes]

    with job.SessionLocal() as session:
        [(ledger_id, name, service, funds)] = job._load_ledgers_and_funds(session)
    result = asyncio.run(job._process_ledger(ledger_id, name, service, funds, fetcher_override=fetch))
    assert (result.updated, result.failed) == (1, 1)
    assert db.fund(w.fund_a)["latest_nav"] == 0
    assert db.fund(w.fund_b)["latest_nav"] == 7

"""Physical assets (gold and the like): buy, sell, delete.

A trade has a cash leg in ``transactions`` (is_asset_transaction) and a
record in ``asset_transactions``; the asset row keeps quantity, average cost,
latest price and current value. Deleting a trade recomputes the asset from
its remaining trades in date order.
"""

from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import detail

D = Decimal
D1, D2, D3 = "2026-02-01T10:00:00", "2026-02-02T10:00:00", "2026-02-03T10:00:00"


def _state(db, asset_id):
    row = db.asset(asset_id)
    return (row["total_quantity"], row["average_cost_per_unit"],
            row["latest_price_per_unit"], row["current_value"])


def _leg(db, asset_transaction_id):
    record = db.one(
        "SELECT * FROM asset_transactions WHERE asset_transaction_id = %(id)s", id=asset_transaction_id
    )
    return record, db.transaction(record["financial_transaction_id"])


def test_asset_type_and_asset_crud(world, db):
    w = world
    gold = f.asset_type(w.api, w.uk, "Gold")
    assert "already exists" in detail(f.asset_type(w.api, w.uk, "Gold", expect=400))
    coins = f.asset(w.api, w.uk, gold["asset_type_id"], "Coins")
    assert "already exists" in detail(f.asset(w.api, w.uk, gold["asset_type_id"], "Coins", expect=400))
    f.asset(w.api, w.uk, 99999, "Bars", expect=400)
    asset_id = coins["physical_asset_id"]
    got = w.api.get(f"/ledger/{w.uk}/physical-assets/{asset_id}")
    assert (got["name"], got["asset_type"]["unit_symbol"], D(str(got["total_quantity"]))) == ("Coins", "g", 0)
    w.api.put(f"/ledger/{w.uk}/physical-asset/{asset_id}", {"name": "Sovereigns"})
    # A type in use cannot be deleted; an unused asset and then its type can.
    w.api.delete(f"/ledger/{w.uk}/asset-type/{gold['asset_type_id']}", expect=400)
    w.api.delete(f"/ledger/{w.uk}/physical-asset/{asset_id}")
    w.api.delete(f"/ledger/{w.uk}/asset-type/{gold['asset_type_id']}")
    assert db.count("physical_assets") == 0 and db.count("asset_types") == 0


def test_buy(asset_world, db):
    w = asset_world
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date=D1)
    record, leg = _leg(db, buy["asset_transaction_id"])
    assert (record["transaction_type"], record["quantity"], record["price_per_unit"], record["total_amount"]) == (
        "buy", D("10.000000"), D("60.00"), D("600.00"))
    assert (leg["account_id"], leg["debit"], leg["credit"]) == (w.current, D("600.00"), D("0.00"))
    assert leg["is_asset_transaction"] is True and leg["is_split"] is False
    assert not leg["is_transfer"] and not leg["is_mf_transaction"] and leg["category_id"] is None
    assert leg["notes"] == "Physical Asset Buy: Gold coins 10.0000g at 60.00/g"
    assert db.balances(w.current) == (D("-600.00"), D("400.00"))
    assert _state(db, w.gold) == (D("10"), D("60.00"), D("60.00"), D("600.00"))


def test_buy_needs_enough_money_in_the_account(asset_world, db):
    w = asset_world
    with db.unchanged():
        body = f.asset_buy(w.api, w.uk, w.gold, w.current, 20, "60.00", expect=400)
    assert "Insufficient account balance" in detail(body)


def test_second_buy_averages_the_cost(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date=D1)
    f.asset_buy(w.api, w.uk, w.gold, w.current, 5, "66.00", date=D2)
    assert _state(db, w.gold) == (D("15"), D("62.00"), D("66.00"), D("990.00"))
    assert db.balances(w.current) == (D("-930.00"), D("70.00"))


def test_sell_keeps_the_average_cost(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date=D1)
    sell = f.asset_sell(w.api, w.uk, w.gold, w.savings, 4, "65.00", date=D2)
    record, leg = _leg(db, sell["asset_transaction_id"])
    assert (record["transaction_type"], record["total_amount"]) == ("sell", D("260.00"))
    assert (leg["account_id"], leg["credit"], leg["debit"]) == (w.savings, D("260.00"), D("0.00"))
    assert leg["notes"] == "Physical Asset Sell: Gold coins 4.0000g at 65.00/g"
    assert _state(db, w.gold) == (D("6"), D("60.00"), D("65.00"), D("390.00"))
    assert db.balance(w.current) == D("-600.00")
    assert db.balance(w.savings) == D("260.00")


def test_sell_needs_enough_quantity(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00")
    with db.unchanged():
        body = f.asset_sell(w.api, w.uk, w.gold, w.current, 10.5, "65.00", expect=400)
    assert "Insufficient asset quantity" in detail(body)


def test_fractional_quantity_rounds_the_cash_leg_to_cents(asset_world, db):
    w = asset_world
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, "1.234567", "61.99")
    record, leg = _leg(db, buy["asset_transaction_id"])
    # 1.234567 x 61.99 = 76.53080833
    assert (record["quantity"], record["total_amount"], leg["debit"]) == (
        D("1.234567"), D("76.53"), D("76.53"))
    assert db.balance(w.current) == D("-76.53")


def test_delete_sell_replays_the_remaining_trades(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date=D1)
    sell = f.asset_sell(w.api, w.uk, w.gold, w.current, 4, "65.00", date=D2)
    f.asset_buy(w.api, w.uk, w.gold, w.current, 5, "66.00", date=D3)
    assert _state(db, w.gold) == (D("11"), D("62.73"), D("66.00"), D("726.00"))
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{sell['asset_transaction_id']}")
    assert db.count("asset_transactions") == 2 and db.count("transactions") == 2
    assert _state(db, w.gold) == (D("15"), D("62.00"), D("66.00"), D("990.00"))
    assert db.balances(w.current) == (D("-930.00"), D("70.00"))


def test_delete_latest_buy_reverts_price_and_cost(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date=D1)
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, 5, "66.00", date=D2)
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{buy['asset_transaction_id']}")
    assert _state(db, w.gold) == (D("10"), D("60.00"), D("60.00"), D("600.00"))
    assert db.balances(w.current) == (D("-600.00"), D("400.00"))
    assert db.asset(w.gold)["last_price_update"].isoformat() == D1


def test_delete_the_only_trade_gives_zeros(asset_world, db):
    w = asset_world
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00")
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{buy['asset_transaction_id']}")
    assert db.count("asset_transactions") == 0 and db.count("transactions") == 0
    assert _state(db, w.gold) == (D("0"), D("0.00"), D("0.00"), D("0.00"))
    assert db.asset(w.gold)["last_price_update"] is None
    assert db.balances(w.current) == (D("0.00"), D("1000.00"))


def test_buy_and_delete_on_a_liability_account(asset_world, db):
    """A liability's balance is what is owed, so a buy raises it."""
    w = asset_world
    loan = f.account(w.api, w.uk, "Loan", type="liability", subtype="loan", opening=1000)["account_id"]
    buy = f.asset_buy(w.api, w.uk, w.gold, loan, 2, "50.00")
    assert db.balances(loan) == (D("100.00"), D("1100.00"))
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{buy['asset_transaction_id']}")
    assert db.balances(loan) == (D("0.00"), D("1000.00"))


def test_sell_and_delete_on_a_liability_account(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date=D1)
    sell = f.asset_sell(w.api, w.uk, w.gold, w.card, 4, "65.00", date=D2)
    assert db.balances(w.card) == (D("-260.00"), D("-260.00"))
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{sell['asset_transaction_id']}")
    assert db.balances(w.card) == (D("0.00"), D("0.00"))


def test_trades_refuse_assets_and_accounts_from_elsewhere(asset_world, bob_world, db):
    w = f.add_india(asset_world)
    india_type = f.asset_type(w.api, w.india, "Silver")["asset_type_id"]
    india_asset = f.asset(w.api, w.india, india_type, "Silver bars")["physical_asset_id"]
    with db.unchanged():
        for asset_id in (india_asset, 99999):
            body = f.asset_buy(w.api, w.uk, asset_id, w.current, 1, "10.00", expect=400)
            assert "Invalid physical_asset_id" in detail(body)
        for account_id in (w.inr, bob_world.account, 99999):
            body = f.asset_buy(w.api, w.uk, w.gold, account_id, 1, "10.00", expect=400)
            assert "Invalid account_id" in detail(body)
        f.asset_buy(w.api, w.uk, w.gold, w.current, 0, "10.00", expect=422)
        f.asset_buy(w.api, w.uk, w.gold, w.current, 1, 0, expect=422)
        f.asset_sell(w.api, w.uk, w.gold, w.current, 1, "10.00", expect=400)  # nothing held
        f.asset(w.api, w.uk, india_type, "Wrong ledger type", expect=400)
        bob_world.api.post(f"/ledger/{w.uk}/asset-transaction/buy", {}, expect=404)


def test_delete_and_patch_are_scoped_to_the_ledger(asset_world, bob_world, db):
    w = f.add_india(asset_world)
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, 1, "10.00")["asset_transaction_id"]
    with db.unchanged():
        w.api.delete(f"/ledger/{w.india}/asset-transaction/{buy}", expect=404)
        w.api.patch(f"/ledger/{w.india}/asset-transaction/{buy}", {"notes": "x"}, expect=404)
        w.api.delete(f"/ledger/{w.uk}/asset-transaction/99999", expect=404)
        bob_world.api.delete(f"/ledger/{w.uk}/asset-transaction/{buy}", expect=404)
        bob_world.api.delete(f"/ledger/{bob_world.ledger}/asset-transaction/{buy}", expect=404)
        w.api.delete(f"/ledger/{w.uk}/physical-asset/{w.gold}", expect=400)  # has a trade
    w.api.patch(f"/ledger/{w.uk}/asset-transaction/{buy}", {"notes": "birthday coin"})
    assert _leg(db, buy)[0]["notes"] == "birthday coin"


def test_manual_price_update_revalues_the_holding(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00")
    w.api.put(f"/ledger/{w.uk}/physical-asset/{w.gold}/update-price", {"latest_price_per_unit": 71.5})
    assert _state(db, w.gold) == (D("10"), D("60.00"), D("71.50"), D("715.00"))
    rows = w.api.get(f"/ledger/{w.uk}/physical-assets/{w.gold}/transactions")
    assert [(r["transaction_type"], r["account_name"]) for r in rows] == [("buy", "Current")]
    assert len(w.api.get(f"/ledger/{w.uk}/asset-transactions")) == 1


def test_a_trade_that_rounds_to_nothing_is_refused(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 1, 50)
    for trade in (f.asset_buy, f.asset_sell):
        with db.unchanged():
            body = trade(w.api, w.uk, w.gold, w.current, 0.0000004, 50, expect=400)
            assert "Quantity must be greater than 0" in detail(body)
            body = trade(w.api, w.uk, w.gold, w.current, 0.0001, 10, expect=400)
            assert "Total must be greater than 0" in detail(body)


def test_a_buy_that_was_sold_cannot_be_deleted(asset_world, db):
    """Before: the holding was silently set to 0."""
    w = asset_world
    buy = f.asset_buy(w.api, w.uk, w.gold, w.current, 10, 10, date=D1)
    sale = f.asset_sell(w.api, w.uk, w.gold, w.current, 8, 12, date=D2)
    path = f"/ledger/{w.uk}/asset-transaction"
    with db.unchanged():
        body = w.api.delete(f"{path}/{buy['asset_transaction_id']}", expect=400)
        assert "Delete the later sale first" in detail(body)
    w.api.delete(f"{path}/{sale['asset_transaction_id']}")
    w.api.delete(f"{path}/{buy['asset_transaction_id']}")
    assert _state(db, w.gold) == (0, 0, 0, 0)


@pytest.mark.expect_warnings(asset_sell_before_buy=1)
def test_a_backdated_sale_does_not_change_the_quantity_on_delete(asset_world, db):
    """Before: the sale, dated before the buy, was dropped from the recount."""
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, 10, date=D3)
    f.asset_sell(w.api, w.uk, w.gold, w.current, 8, 12, date=D1)
    extra = f.asset_buy(w.api, w.uk, w.gold, w.current, 1, 10, date=D3)
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{extra['asset_transaction_id']}")
    assert _state(db, w.gold)[:2] == (D("2"), D("10.00"))

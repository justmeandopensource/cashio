"""One planted fault per integrity finding code.

Each case builds a little clean data through the API, breaks one thing (by
SQL, or through the API where a known bug does the breaking) and states the
report's exact ``by_code``. A few faults cannot be planted without tripping a
second check; those companion codes are part of the expectation on purpose,
with the reason next to them.

``test_every_finding_code_has_a_fault`` fails when integrity_service.py gains
a code with no case here.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

import pytest

from tests.support import factories as f
from tests.support.integrity import codes_in_service, findings, report

D = Decimal
pytestmark = pytest.mark.no_integrity_guard


# -- building blocks -----------------------------------------------------------


def _income(w, amount="100.00"):
    return f.income(w.api, w.uk, w.current, amount, w.salary)["transaction_id"]


def _split(w):
    return f.split_expense(w.api, w.uk, w.current, [(w.groceries, "60.00"), (w.utilities, "40.00")])[
        "transaction_id"]


def _transfer(w, db, amount="40.00", **kwargs):
    tid = f.transfer(w.api, w.uk, w.current, w.savings, amount, **kwargs)
    src, dst = db.transfer_legs(tid)
    return tid, src["transaction_id"], dst["transaction_id"]


def _buy(w, db, fund=None, account=None, units=10, amount="100.00", **kwargs):
    row = f.mf_buy(w.api, w.uk, fund or w.fund_a, account or w.broker, units, amount, **kwargs)
    return row["mf_transaction_id"], db.mf_row(row["mf_transaction_id"])["financial_transaction_id"]


def _sell(w, db, units=3, amount="36.00", **kwargs):
    row = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, units, amount, **kwargs)
    return row["mf_transaction_id"], db.mf_row(row["mf_transaction_id"])["financial_transaction_id"]


def _switch(w, db):
    _buy(w, db, units=100, amount="1000.00")
    out, into = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00")
    return out["mf_transaction_id"], into["mf_transaction_id"]


def _gold(w, db, quantity=10, price="60.00", date="2026-02-01T10:00:00"):
    row = f.asset_buy(w.api, w.uk, w.gold, w.current, quantity, price, date=date)
    leg = db.scalar("SELECT financial_transaction_id FROM asset_transactions "
                    "WHERE asset_transaction_id = %(id)s", id=row["asset_transaction_id"])
    return row["asset_transaction_id"], leg


def _shift_balance(db, account_id, by):
    """Move balance and net_balance together, so only the transactions disagree."""
    db.execute("UPDATE accounts SET balance = balance + %(by)s, net_balance = net_balance + %(by)s "
               "WHERE account_id = %(id)s", by=D(by), id=account_id)


def _set(db, table, key, row_id, **columns):
    assignments = ", ".join(f"{name} = %({name})s" for name in columns)
    changed = db.execute(f"UPDATE {table} SET {assignments} WHERE {key} = %(row_id)s",
                         row_id=row_id, **columns)
    assert changed == 1, (table, row_id, columns)


def _tx(db, transaction_id, **columns):
    _set(db, "transactions", "transaction_id", transaction_id, **columns)


def _mf(db, mf_transaction_id, **columns):
    _set(db, "mf_transactions", "mf_transaction_id", mf_transaction_id, **columns)


def _fund(db, fund_id, **columns):
    _set(db, "mutual_funds", "mutual_fund_id", fund_id, **columns)


def _asset(db, asset_id, **columns):
    _set(db, "physical_assets", "physical_asset_id", asset_id, **columns)


# -- the faults ------------------------------------------------------------------
# Each plant(w, db) returns whatever its check needs (often an id).


def balance_off_on_asset_account(w, db):
    _income(w)
    _shift_balance(db, w.current, "5.00")


def check_balance_off(rep, w, _):
    (finding,) = findings(rep, "account_balance_mismatch")
    assert finding["entity"] == {"type": "account", "id": w.current, "name": "Current"}
    assert (finding["stored"], finding["expected"], finding["difference"]) == (105.0, 100.0, 5.0)


def balance_off_on_liability_account(w, db):
    f.expense(w.api, w.uk, w.card, "200.00", w.utilities)
    _shift_balance(db, w.card, "-10.00")


def check_liability_expected_is_debits_minus_credits(rep, w, _):
    (finding,) = findings(rep, "account_balance_mismatch")
    assert (finding["stored"], finding["expected"]) == (190.0, 200.0)
    assert finding["details"]["liability_sign_effect"] == 0.0


def net_balance_off(w, db):
    _income(w)
    db.execute("UPDATE accounts SET net_balance = net_balance + 1 WHERE account_id = %(id)s", id=w.current)


def mf_buy_on_liability_account(w, db):
    """Through the API: the known sign bug does the breaking."""
    _buy(w, db, account=w.card)


def check_liability_sign(rep, w, _):
    (finding,) = findings(rep, "account_balance_liability_sign")
    assert (finding["stored"], finding["expected"], finding["difference"]) == (-100.0, 100.0, -200.0)
    assert finding["details"]["liability_sign_effect"] == -200.0
    assert finding["details"]["unexplained"] == 0.0
    (leg,) = findings(rep, "leg_on_liability_account")
    assert (leg["severity"], leg["details"]["kind"]) == ("warning", "mf")
    assert (leg["details"]["booked_effect"], leg["details"]["correct_effect"]) == (-100.0, 100.0)


def mf_buy_on_liability_plus_other_drift(w, db):
    _buy(w, db, account=w.card)
    _shift_balance(db, w.card, "3.00")


def check_partly_explained(rep, w, _):
    (finding,) = findings(rep, "account_balance_mismatch")
    assert finding["details"]["liability_sign_effect"] == -200.0
    assert finding["details"]["unexplained"] == 3.0


def asset_buy_on_liability_account(w, db):
    loan = f.account(w.api, w.uk, "Loan", type="liability", subtype="loan", opening=1000)["account_id"]
    f.asset_buy(w.api, w.uk, w.gold, loan, 2, "50.00")


def check_asset_leg_is_booked_correctly(rep, w, _):
    (leg,) = findings(rep, "leg_on_liability_account")
    assert leg["details"]["kind"] == "asset"
    assert leg["details"]["booked_effect"] == leg["details"]["correct_effect"] == 100.0


def asset_buy_then_delete_on_liability_account(w, db):
    """Through the API: the delete reverses with asset-account signs."""
    loan = f.account(w.api, w.uk, "Loan", type="liability", subtype="loan", opening=1000)["account_id"]
    buy = f.asset_buy(w.api, w.uk, w.gold, loan, 2, "50.00")
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{buy['asset_transaction_id']}")


def check_twice_the_amount(rep, w, _):
    (finding,) = findings(rep, "account_balance_mismatch")
    assert (finding["stored"], finding["expected"], finding["details"]["unexplained"]) == (200.0, 0.0, 200.0)


def mf_buy_with_half_a_cent(w, db):
    """Through the API: the unrounded MF amount drifts the balance by a cent."""
    f.income(w.api, w.uk, w.savings, "500.00", w.salary)
    _buy(w, db, account=w.savings, amount="100.005")


def check_one_cent(rep, w, _):
    (finding,) = findings(rep, "account_balance_mismatch")
    assert (finding["stored"], finding["expected"], finding["difference"]) == (400.0, 399.99, 0.01)


def row_with_no_amount(w, db):
    db.plant_transaction(w.current, credit=0, debit=0)


def row_with_both_amounts(w, db):
    db.plant_transaction(w.current, credit=5, debit=5)  # nets to nothing: the balance still agrees


def transfer_flag_without_transfer_id(w, db):
    _tx(db, _income(w), is_transfer=True)


def transfer_type_without_transfer_flag(w, db):
    _tx(db, _income(w), transfer_type="source")


def row_flagged_as_both_mf_and_asset(w, db):
    _tx(db, _income(w), is_mf_transaction=True, is_asset_transaction=True)


def split_flag_without_splits(w, db):
    _tx(db, _income(w), is_split=True)


def splits_do_not_add_up(w, db):
    tid = _split(w)
    db.execute("UPDATE transaction_splits SET debit = 55 WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", t=tid, c=w.groceries)
    return tid


def check_both_sides_rule(rep, w, tid):
    (finding,) = findings(rep, "split_sum_mismatch")
    assert finding["entity"]["id"] == tid and finding["details"]["rule"] == "both_sides"
    assert (finding["details"]["debit"], finding["details"]["split_debit"]) == (100.0, 95.0)


def mf_sell_splits_do_not_net(w, db):
    _buy(w, db)
    _, leg = _sell(w, db, charges="1.00", category_id=w.charges)
    db.execute("UPDATE transaction_splits SET debit = 2 WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", t=leg, c=w.charges)


def check_mf_net_rule(rep, w, _):
    (finding,) = findings(rep, "split_sum_mismatch")
    assert finding["details"]["rule"] == "mf_net"
    assert (finding["stored"], finding["expected"]) == (34.0, 35.0)


def negative_split(w, db):
    tid = _split(w)  # 60 + 40 becomes 110 - 10: still adds up, but one row is negative
    db.execute("UPDATE transaction_splits SET debit = CASE WHEN category_id = %(c)s THEN 110 ELSE -10 END "
               "WHERE transaction_id = %(t)s", t=tid, c=w.groceries)


def two_sided_split(w, db):
    tid = _split(w)  # 60 + 40 becomes (65 debit and 5 credit) + 35: debits still add up to 100
    db.execute("UPDATE transaction_splits SET debit = 65, credit = 5 WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", t=tid, c=w.groceries)
    db.execute("UPDATE transaction_splits SET debit = 35 WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", t=tid, c=w.utilities)


def splits_under_a_plain_row(w, db):
    _tx(db, _split(w), is_split=False)


def transfer_with_one_leg(w, db):
    _, _, dst = _transfer(w, db)
    db.execute("DELETE FROM transactions WHERE transaction_id = %(t)s", t=dst)
    _shift_balance(db, w.savings, "-40.00")


def transfer_with_three_legs(w, db):
    tid, _, _ = _transfer(w, db)
    db.plant_transaction(w.card, credit=40, is_transfer=True, transfer_id=tid, transfer_type="destination")
    _shift_balance(db, w.card, "-40.00")


def transfer_to_another_users_account(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, account_id=w.bob.account)
    _shift_balance(db, w.savings, "-40.00")
    _shift_balance(db, w.bob.account, "40.00")


def transfer_with_two_source_legs(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, transfer_type="source")


def transfer_onto_the_same_account(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, account_id=w.current)
    _shift_balance(db, w.savings, "-40.00")
    _shift_balance(db, w.current, "40.00")


def transfer_leg_not_flagged(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, is_transfer=False)


def transfer_destination_amount_differs(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, credit=41)
    _shift_balance(db, w.savings, "1.00")


def transfer_fee_was_dropped_by_an_old_client(w, db):
    """What the pre-fee update did: destination credited the fee-inclusive debit."""
    _, _, dst = _transfer(w, db, amount="500.00", fee="2.50", fee_category=w.bank_fees)
    _tx(db, dst, credit=D("502.50"))
    _shift_balance(db, w.savings, "2.50")


def check_fee_mismatch(rep, w, _):
    (finding,) = findings(rep, "transfer_amount_mismatch")
    assert (finding["stored"], finding["expected"], finding["details"]["fee"]) == (502.5, 500.0, 2.5)


def transfer_legs_with_different_notes(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, notes="edited on one side")


def transfer_legs_with_different_dates(w, db):
    _, _, dst = _transfer(w, db)
    _tx(db, dst, date="2026-09-09T00:00:00")


def mf_row_in_another_ledger(w, db):
    mf_id, _ = _buy(w, db)
    _mf(db, mf_id, ledger_id=w.india)


def asset_row_in_another_ledger(w, db):
    asset_tx, _ = _gold(w, db)
    _set(db, "asset_transactions", "asset_transaction_id", asset_tx, ledger_id=w.india)


def check_cross_ledger_links(rep, w, _):
    """The row now sits in India; its fund or asset, account and cash leg are still in the UK."""
    (finding,) = findings(rep, "cross_ledger_link")
    assert finding["details"]["row_ledger_id"] == w.india
    assert finding["details"]["links"] in (["fund", "account", "cash_leg"], ["asset", "account", "cash_leg"])


def buy_with_a_target_fund(w, db):
    mf_id, _ = _buy(w, db)
    _mf(db, mf_id, target_fund_id=w.fund_b)


def buy_without_its_cash_leg(w, db):
    mf_id, _ = _buy(w, db)
    _mf(db, mf_id, financial_transaction_id=None)


def switch_with_an_account(w, db):
    out, _ = _switch(w, db)
    _mf(db, out, account_id=w.broker)


def mf_leg_amount_differs(w, db):
    _, leg = _buy(w, db)
    _tx(db, leg, debit=90)
    _shift_balance(db, w.broker, "10.00")


def mf_leg_not_flagged(w, db):
    _, leg = _buy(w, db)
    _tx(db, leg, is_mf_transaction=False)


def mf_leg_on_another_account(w, db):
    _, leg = _buy(w, db)
    _tx(db, leg, account_id=w.savings)
    _shift_balance(db, w.broker, "100.00")
    _shift_balance(db, w.savings, "-100.00")


def asset_leg_amount_differs(w, db):
    _, leg = _gold(w, db)
    _tx(db, leg, debit=590)
    _shift_balance(db, w.current, "10.00")


def asset_leg_not_flagged(w, db):
    _, leg = _gold(w, db)
    _tx(db, leg, is_asset_transaction=False)


def mf_record_dated_away_from_its_leg(w, db):
    mf_id, _ = _buy(w, db)
    _mf(db, mf_id, transaction_date="2026-03-15T10:00:00")


def switch_sides_dated_apart(w, db):
    _, into = _switch(w, db)
    _mf(db, into, transaction_date="2026-03-15T10:00:00")


def asset_record_dated_away_from_its_leg(w, db):
    asset_tx, _ = _gold(w, db)
    _set(db, "asset_transactions", "asset_transaction_id", asset_tx, transaction_date="2026-03-15T10:00:00")


def switch_link_removed_on_one_side(w, db):
    out, _ = _switch(w, db)
    _mf(db, out, linked_transaction_id=None)


def switch_link_points_at_nothing(w, db):
    out, into = _switch(w, db)
    _mf(db, out, linked_transaction_id=99999)


def switch_link_points_at_a_buy(w, db):
    out, into = _switch(w, db)
    buy = db.scalar("SELECT mf_transaction_id FROM mf_transactions WHERE transaction_type = 'buy'")
    _mf(db, out, linked_transaction_id=buy)


def sell_row_gain_off_by_three_cents(w, db):
    """0.03 is past the per-row cent, inside the fund's gain tolerance."""
    _buy(w, db)
    sell, _ = _sell(w, db)
    _mf(db, sell, realized_gain=D("6.03"))


def buy_row_total_is_not_amount_plus_charges(w, db):
    mf_id, _ = _buy(w, db)
    _mf(db, mf_id, other_charges=D("0.50"))


def fund_units_off(w, db):
    _buy(w, db)
    _fund(db, w.fund_a, total_units=D("10.001"))


def fund_units_off_by_a_lot(w, db):
    _buy(w, db)
    _fund(db, w.fund_a, total_units=D("12.000"))


def _big_fund(w, db):
    """1000 units for 10000.00, then 300 sold: 700 units, one sell row.
    Tolerance for invested and gain: 0.05 + 0.01 x 1 = 0.06."""
    _buy(w, db, units=1000, amount="10000.00")
    _sell(w, db, units=300, amount="3300.00")


def fund_invested_inside_tolerance(w, db):
    _big_fund(w, db)
    _fund(db, w.fund_a, total_invested_cash=D("7000.05"))


def fund_invested_outside_tolerance(w, db):
    _big_fund(w, db)
    _fund(db, w.fund_a, total_invested_cash=D("7000.07"))


def fund_invested_off_by_a_lot(w, db):
    _buy(w, db)
    _fund(db, w.fund_a, total_invested_cash=D("101.00"))


def fund_gain_inside_tolerance(w, db):
    _big_fund(w, db)
    _fund(db, w.fund_a, total_realized_gain=D("300.06"))


def fund_gain_outside_tolerance(w, db):
    _big_fund(w, db)
    _fund(db, w.fund_a, total_realized_gain=D("300.07"))


def fund_average_cost_off(w, db):
    _buy(w, db)
    _fund(db, w.fund_a, average_cost_per_unit=D("10.5000"))


def fund_sold_out_but_average_cost_kept(w, db):
    _buy(w, db)
    _sell(w, db, units=10, amount="120.00")
    _fund(db, w.fund_a, average_cost_per_unit=D("10.0000"))


def fund_external_cash_negative(w, db):
    _buy(w, db)
    _fund(db, w.fund_a, external_cash_invested=D("-1.0000"))


def fund_current_value_off(w, db):
    _buy(w, db)
    _fund(db, w.fund_a, current_value=D("101.00"))


def asset_current_value_off(w, db):
    _gold(w, db)
    _asset(db, w.gold, current_value=D("601.00"))


def mf_flag_without_a_record(w, db):
    _tx(db, _income(w), is_mf_transaction=True)


def asset_flag_without_a_record(w, db):
    _tx(db, _income(w), is_asset_transaction=True)


def asset_quantity_off(w, db):
    _gold(w, db)
    _asset(db, w.gold, total_quantity=11, current_value=660)


def asset_quantity_off_value_left(w, db):
    _gold(w, db)
    _asset(db, w.gold, total_quantity=11)


def asset_average_cost_off(w, db):
    _gold(w, db)
    _asset(db, w.gold, average_cost_per_unit=61)


def asset_sold_out_but_average_cost_kept(w, db):
    _gold(w, db)
    f.asset_sell(w.api, w.uk, w.gold, w.current, 10, "65.00", date="2026-02-02T10:00:00")
    _asset(db, w.gold, average_cost_per_unit=60)


def asset_sell_dated_before_its_buy(w, db):
    _gold(w, db)
    sell = f.asset_sell(w.api, w.uk, w.gold, w.current, 4, "65.00", date="2026-02-02T10:00:00")
    leg = db.scalar("SELECT financial_transaction_id FROM asset_transactions "
                    "WHERE asset_transaction_id = %(id)s", id=sell["asset_transaction_id"])
    _set(db, "asset_transactions", "asset_transaction_id", sell["asset_transaction_id"],
         transaction_date="2026-01-01T10:00:00")
    _tx(db, leg, date="2026-01-01T10:00:00")


def row_with_another_users_category(w, db):
    _tx(db, _income(w), category_id=w.bob.category)


def split_with_another_users_category(w, db):
    tid = _split(w)
    db.execute("UPDATE transaction_splits SET category_id = %(b)s WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", b=w.bob.category, t=tid, c=w.utilities)


def row_with_a_group_category(w, db):
    _tx(db, _income(w), category_id=w.living)


def split_with_a_group_category(w, db):
    tid = _split(w)
    db.execute("UPDATE transaction_splits SET category_id = %(g)s WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", g=w.living, t=tid, c=w.utilities)


def row_with_another_users_tag(w, db):
    tid = _income(w)
    f.expense(w.bob.api, w.bob.ledger, w.bob.account, "1.00", w.bob.category, tags=[{"name": "bobs"}])
    db.execute("INSERT INTO transaction_tags (transaction_id, tag_id) "
               "SELECT %(t)s, tag_id FROM tags WHERE name = 'bobs'", t=tid)


@dataclass
class Fault:
    code: str  # the finding code this case is here for
    plant: Callable
    expected: dict  # exact by_code of the UK ledger's report
    check: Callable | None = None
    india: dict | None = None  # exact by_code of the India ledger's report, when it matters

    @property
    def id(self) -> str:
        return self.plant.__name__


FAULTS = [
    # accounts
    Fault("account_balance_mismatch", balance_off_on_asset_account,
          {"account_balance_mismatch": 1}, check_balance_off),
    Fault("account_balance_mismatch", balance_off_on_liability_account,
          {"account_balance_mismatch": 1}, check_liability_expected_is_debits_minus_credits),
    Fault("account_net_balance_mismatch", net_balance_off, {"account_net_balance_mismatch": 1}),
    Fault("account_balance_liability_sign", mf_buy_on_liability_account,
          {"account_balance_liability_sign": 1, "leg_on_liability_account": 1}, check_liability_sign),
    Fault("account_balance_mismatch", mf_buy_on_liability_plus_other_drift,
          {"account_balance_mismatch": 1, "leg_on_liability_account": 1}, check_partly_explained),
    Fault("leg_on_liability_account", asset_buy_on_liability_account,
          {"leg_on_liability_account": 1}, check_asset_leg_is_booked_correctly),
    Fault("account_balance_mismatch", asset_buy_then_delete_on_liability_account,
          {"account_balance_mismatch": 1}, check_twice_the_amount),
    Fault("account_balance_mismatch", mf_buy_with_half_a_cent,
          {"account_balance_mismatch": 1}, check_one_cent),
    # rows and splits
    Fault("transaction_amount_shape", row_with_no_amount, {"transaction_amount_shape": 1}),
    Fault("transaction_amount_shape", row_with_both_amounts, {"transaction_amount_shape": 1}),
    Fault("transaction_flags_inconsistent", transfer_flag_without_transfer_id,
          {"transaction_flags_inconsistent": 1}),
    Fault("transaction_flags_inconsistent", transfer_type_without_transfer_flag,
          {"transaction_flags_inconsistent": 1}),
    # two flags and no record behind either: both checks speak
    Fault("transaction_flags_inconsistent", row_flagged_as_both_mf_and_asset,
          {"transaction_flags_inconsistent": 1, "flag_without_record": 1}),
    Fault("split_parent_without_splits", split_flag_without_splits, {"split_parent_without_splits": 1}),
    Fault("split_sum_mismatch", splits_do_not_add_up, {"split_sum_mismatch": 1}, check_both_sides_rule),
    Fault("split_sum_mismatch", mf_sell_splits_do_not_net, {"split_sum_mismatch": 1}, check_mf_net_rule),
    Fault("split_amount_shape", negative_split, {"split_amount_shape": 1}),
    # the stray 5.00 credit also has no counterpart on the parent
    Fault("split_amount_shape", two_sided_split, {"split_amount_shape": 1, "split_sum_mismatch": 1}),
    Fault("splits_on_unsplit_transaction", splits_under_a_plain_row, {"splits_on_unsplit_transaction": 1}),
    # transfers
    Fault("transfer_leg_count", transfer_with_one_leg, {"transfer_leg_count": 1}),
    Fault("transfer_leg_count", transfer_with_three_legs, {"transfer_leg_count": 1}),
    Fault("transfer_cross_user", transfer_to_another_users_account, {"transfer_cross_user": 1}),
    Fault("transfer_leg_roles", transfer_with_two_source_legs, {"transfer_leg_roles": 1}),
    Fault("transfer_leg_roles", transfer_onto_the_same_account, {"transfer_leg_roles": 1}),
    # a leg with a transfer_id but no is_transfer flag also breaks the row-flag rule
    Fault("transfer_leg_roles", transfer_leg_not_flagged,
          {"transfer_leg_roles": 1, "transaction_flags_inconsistent": 1}),
    Fault("transfer_amount_mismatch", transfer_destination_amount_differs, {"transfer_amount_mismatch": 1}),
    Fault("transfer_amount_mismatch", transfer_fee_was_dropped_by_an_old_client,
          {"transfer_amount_mismatch": 1}, check_fee_mismatch),
    Fault("transfer_legs_differ", transfer_legs_with_different_notes, {"transfer_legs_differ": 1}),
    Fault("transfer_legs_differ", transfer_legs_with_different_dates, {"transfer_legs_differ": 1}),
    # mutual funds and physical assets
    Fault("cross_ledger_link", mf_row_in_another_ledger, {"cross_ledger_link": 1},
          check_cross_ledger_links, india={"cross_ledger_link": 1}),
    Fault("cross_ledger_link", asset_row_in_another_ledger, {"cross_ledger_link": 1},
          check_cross_ledger_links, india={"cross_ledger_link": 1}),
    Fault("record_shape", buy_with_a_target_fund, {"record_shape": 1}),
    # the cash leg is now a flagged row that no record points at
    Fault("record_shape", buy_without_its_cash_leg, {"record_shape": 1, "flag_without_record": 1}),
    Fault("record_shape", switch_with_an_account, {"record_shape": 1}),
    Fault("cash_leg_mismatch", mf_leg_amount_differs, {"cash_leg_mismatch": 1}),
    Fault("cash_leg_mismatch", mf_leg_not_flagged, {"cash_leg_mismatch": 1}),
    Fault("cash_leg_mismatch", mf_leg_on_another_account, {"cash_leg_mismatch": 1}),
    Fault("cash_leg_mismatch", asset_leg_amount_differs, {"cash_leg_mismatch": 1}),
    Fault("cash_leg_mismatch", asset_leg_not_flagged, {"cash_leg_mismatch": 1}),
    Fault("leg_date_differs", mf_record_dated_away_from_its_leg, {"leg_date_differs": 1}),
    Fault("leg_date_differs", switch_sides_dated_apart, {"leg_date_differs": 1}),
    Fault("leg_date_differs", asset_record_dated_away_from_its_leg, {"leg_date_differs": 1}),
    # the other side now points at a row that does not point back
    Fault("mf_switch_link_broken", switch_link_removed_on_one_side, {"mf_switch_link_broken": 2}),
    Fault("mf_switch_link_broken", switch_link_points_at_nothing, {"mf_switch_link_broken": 2}),
    Fault("mf_switch_link_broken", switch_link_points_at_a_buy, {"mf_switch_link_broken": 2}),
    Fault("record_amounts", sell_row_gain_off_by_three_cents, {"record_amounts": 1}),
    Fault("record_amounts", buy_row_total_is_not_amount_plus_charges, {"record_amounts": 1}),
    Fault("fund_units_mismatch", fund_units_off, {"fund_units_mismatch": 1}),
    # 2 more units at the stored average cost and NAV: cost basis and value disagree too
    Fault("fund_units_mismatch", fund_units_off_by_a_lot,
          {"fund_units_mismatch": 1, "fund_cost_basis_inconsistent": 1, "current_value_mismatch": 1}),
    Fault("fund_invested_mismatch", fund_invested_inside_tolerance, {}),
    Fault("fund_invested_mismatch", fund_invested_outside_tolerance, {"fund_invested_mismatch": 1}),
    # a whole unit of currency out: units x average cost no longer matches either
    Fault("fund_invested_mismatch", fund_invested_off_by_a_lot,
          {"fund_invested_mismatch": 1, "fund_cost_basis_inconsistent": 1}),
    Fault("fund_realized_gain_mismatch", fund_gain_inside_tolerance, {}),
    Fault("fund_realized_gain_mismatch", fund_gain_outside_tolerance, {"fund_realized_gain_mismatch": 1}),
    Fault("fund_cost_basis_inconsistent", fund_average_cost_off, {"fund_cost_basis_inconsistent": 1}),
    Fault("fund_cost_basis_inconsistent", fund_sold_out_but_average_cost_kept,
          {"fund_cost_basis_inconsistent": 1}),
    Fault("fund_cost_basis_inconsistent", fund_external_cash_negative, {"fund_cost_basis_inconsistent": 1}),
    Fault("current_value_mismatch", fund_current_value_off, {"current_value_mismatch": 1}),
    Fault("current_value_mismatch", asset_current_value_off, {"current_value_mismatch": 1}),
    Fault("flag_without_record", mf_flag_without_a_record, {"flag_without_record": 1}),
    Fault("flag_without_record", asset_flag_without_a_record, {"flag_without_record": 1}),
    Fault("asset_quantity_mismatch", asset_quantity_off, {"asset_quantity_mismatch": 1}),
    # the stored value still fits the real quantity, so it no longer fits the stored one
    Fault("asset_quantity_mismatch", asset_quantity_off_value_left,
          {"asset_quantity_mismatch": 1, "current_value_mismatch": 1}),
    Fault("asset_average_cost_drift", asset_average_cost_off, {"asset_average_cost_drift": 1}),
    Fault("asset_average_cost_drift", asset_sold_out_but_average_cost_kept, {"asset_average_cost_drift": 1}),
    Fault("asset_sell_before_buy", asset_sell_dated_before_its_buy, {"asset_sell_before_buy": 1}),
    # ownership
    Fault("category_foreign_owner", row_with_another_users_category, {"category_foreign_owner": 1}),
    Fault("category_foreign_owner", split_with_another_users_category, {"category_foreign_owner": 1}),
    Fault("category_is_group", row_with_a_group_category, {"category_is_group": 1}),
    Fault("category_is_group", split_with_a_group_category, {"category_is_group": 1}),
    Fault("tag_foreign_owner", row_with_another_users_tag, {"tag_foreign_owner": 1}),
]


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: fault.id)
def test_fault(full_world, db, fault):
    w = full_world
    context = fault.plant(w, db)
    rep = report(w.api, w.uk)
    assert rep["summary"]["by_code"] == fault.expected
    if fault.expected:
        assert fault.code in fault.expected
    severity = codes_in_service()
    errors = sum(n for code, n in fault.expected.items() if severity[code] == "error")
    warnings = sum(n for code, n in fault.expected.items() if severity[code] == "warning")
    assert (rep["summary"]["errors"], rep["summary"]["warnings"]) == (errors, warnings)
    assert rep["ok"] is (errors == 0)
    assert all(finding["severity"] == severity[finding["code"]] for finding in rep["findings"])
    if fault.check is not None:
        fault.check(rep, w, context)
    if fault.india is not None:
        assert report(w.api, w.india)["summary"]["by_code"] == fault.india


def test_every_finding_code_has_a_fault():
    """A new code in integrity_service.py needs a planted case in FAULTS."""
    in_service = set(codes_in_service())
    with_a_firing_case = {fault.code for fault in FAULTS if fault.code in fault.expected}
    assert in_service == with_a_firing_case
    assert len(in_service) == 33


def test_severities_are_as_documented():
    """CLAUDE.md, "Integrity report": which codes are warnings."""
    warnings = {code for code, severity in codes_in_service().items() if severity == "warning"}
    assert warnings == {
        "leg_on_liability_account", "splits_on_unsplit_transaction", "transfer_legs_differ",
        "leg_date_differs", "record_amounts", "fund_cost_basis_inconsistent",
        "current_value_mismatch", "asset_average_cost_drift", "asset_sell_before_buy",
        "category_is_group",
    }


def test_transfer_between_users_shows_in_both_users_reports(full_world, db):
    w = full_world
    transfer_to_another_users_account(w, db)
    assert report(w.api, w.uk)["summary"]["by_code"] == {"transfer_cross_user": 1}
    theirs = report(w.bob.api, w.bob.ledger)
    assert theirs["summary"]["by_code"] == {"transfer_cross_user": 1}
    # Each owner is shown only their own leg's id.
    (finding,) = theirs["findings"]
    (bobs_leg,) = finding["details"]["transaction_ids"]
    assert db.transaction(bobs_leg)["account_id"] == w.bob.account


def test_sell_create_delete_cycles_stay_inside_the_tolerance(full_world, db):
    """Three rounds of sell and delete at an average cost that does not round
    (33.3333). Units come back exactly. Invested cash and gain keep a residue
    of about a third of a cent per round (test_known_bugs.py), which the
    report's tolerance is there to absorb."""
    w = full_world
    _buy(w, db, units=3, amount="100.00")
    for _ in range(3):
        sell, _leg = _sell(w, db, units=1, amount="40.00")
        w.api.delete(f"/ledger/{w.uk}/mf-transaction/{sell}")
    assert report(w.api, w.uk)["summary"]["by_code"] == {}
    fund = db.fund(w.fund_a)
    assert fund["total_units"] == D("3.000")
    assert abs(fund["total_invested_cash"] - D("100")) < D("0.05")
    assert abs(fund["total_realized_gain"]) < D("0.05")

"""Known bugs, pinned as strict expected failures.

Each test asserts the CORRECT behaviour, so it fails today. ``strict`` means
the suite goes red the moment a bug is fixed (an unexpected pass): remove the
marker then, and move the test to the module for its area. ``raises=
AssertionError`` means only a wrong value counts as the expected failure; a
500 or any other exception still fails the run.

To see today's wrong values: ./run-tests tests/test_known_bugs.py --runxfail

Liability-account signs (a liability's balance is what is owed: a debit
raises it, a credit lowers it):
- MF buy/sell book every account with asset-account signs
  (mf_transaction_crud.py, "Update account balance once with total/net amount");
- MF delete reverses with asset-account signs (same file, "Delete financial
  transaction and update account balance");
- asset-trade delete reverses with asset-account signs
  (asset_transaction_crud.py, "Step 4: Reverse account balance"). Asset create
  is correct.
"""

from datetime import datetime
from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.integrity import report

D = Decimal
known_bug = pytest.mark.xfail(strict=True, raises=AssertionError)


def _no_errors(api, ledger_id):
    rep = report(api, ledger_id)
    errors = {f_["code"] for f_ in rep["findings"] if f_["severity"] == "error"}
    assert rep["ok"] is True and not errors, f"integrity errors: {rep['summary']['by_code']}"


# The report lists every MF leg on a liability account as a warning; whether
# that warning stays after the fix is for the fix to decide.
@pytest.mark.expect_warnings(leg_on_liability_account=1)
@known_bug
def test_mf_buy_on_liability_account_raises_the_debt(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.card, 10, "100.00")
    # Today: (-100.00, -100.00), reported as account_balance_liability_sign, difference -200.
    assert db.balances(w.card) == (D("100.00"), D("100.00"))
    _no_errors(w.api, w.uk)


@pytest.mark.expect_warnings(leg_on_liability_account=1)
@known_bug
def test_mf_sell_into_liability_account_lowers_the_debt(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    f.mf_sell(w.api, w.uk, w.fund_a, w.card, 4, "48.00")
    # Today: (48.00, 48.00), difference 96.
    assert db.balances(w.card) == (D("-48.00"), D("-48.00"))
    _no_errors(w.api, w.uk)


@known_bug
def test_mf_delete_on_liability_account_from_a_correct_balance(mf_world, db):
    """Through the API alone the create and delete sign errors cancel, so the
    correct post-buy balance is planted by SQL before the delete."""
    w = mf_world
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.card, 10, "100.00")
    db.execute(
        "UPDATE accounts SET balance = 100.00, net_balance = 100.00 WHERE account_id = %(id)s",
        id=w.card,
    )
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{buy['mf_transaction_id']}")
    # Today: (200.00, 200.00).
    assert db.balances(w.card) == (D("0.00"), D("0.00"))
    _no_errors(w.api, w.uk)


@known_bug
def test_asset_buy_delete_on_liability_account(asset_world, db):
    w = asset_world
    loan = f.account(w.api, w.uk, "Loan", type="liability", subtype="loan", opening=1000)["account_id"]
    buy = f.asset_buy(w.api, w.uk, w.gold, loan, 2, "50.00")
    assert db.balances(loan) == (D("100.00"), D("1100.00"))  # create is correct today
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{buy['asset_transaction_id']}")
    # Today: (200.00, 1200.00), reported as account_balance_mismatch.
    assert db.balances(loan) == (D("0.00"), D("1000.00"))
    _no_errors(w.api, w.uk)


@known_bug
def test_asset_sell_delete_on_liability_account(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 10, "60.00", date="2026-01-10T10:00:00")
    sell = f.asset_sell(w.api, w.uk, w.gold, w.card, 4, "65.00", date="2026-01-11T10:00:00")
    assert db.balances(w.card) == (D("-260.00"), D("-260.00"))  # create is correct today
    w.api.delete(f"/ledger/{w.uk}/asset-transaction/{sell['asset_transaction_id']}")
    # Today: (-520.00, -520.00).
    assert db.balances(w.card) == (D("0.00"), D("0.00"))
    _no_errors(w.api, w.uk)


@known_bug
def test_mf_buy_with_a_half_cent_books_the_rounded_amount(mf_world, db):
    """MF amounts are not rounded before the balance is booked
    (mf_transaction_crud.py: no _money on amount_excluding_charges). The cash
    leg is stored as 100.01 but the balance moves by 100.005, which the
    column then rounds the other way. Needs a positive resulting balance: on
    a fresh account -100.005 rounds to -100.01 like the leg, and nothing drifts."""
    w = mf_world
    f.income(w.api, w.uk, w.savings, "500.00", w.salary)
    buy = f.mf_buy(w.api, w.uk, w.fund_a, w.savings, 10, "100.005")
    leg = db.transaction(db.mf_row(buy["mf_transaction_id"])["financial_transaction_id"])
    assert leg["debit"] == D("100.01")
    # Today: 400.00, reported as account_balance_mismatch, difference +0.01.
    assert db.balance(w.savings) == D("399.99")
    _no_errors(w.api, w.uk)


def _switched(w):
    """A: 100 units for 1000.00 and B: 50 units for 1000.00 on 10 Jan, then a
    switch of 40 A units (480.00) into 20 B units (480.00) on 10 Feb."""
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00", date="2026-01-10T00:00:00")
    f.mf_buy(w.api, w.uk, w.fund_b, w.broker, 50, "1000.00", date="2026-01-10T00:00:00")
    return f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00",
                       date="2026-02-10T00:00:00")


def _nav_state(db, fund_id):
    row = db.fund(fund_id)
    return row["latest_nav"], row["last_nav_update"], row["current_value"]


@known_bug
def test_switch_delete_reverts_the_target_funds_nav(mf_world, db):
    """delete_mf_transaction reverts latest_nav / last_nav_update (and so
    current_value) to the fund's latest remaining row, but only for the fund
    of the row whose id was sent. The fund on the other side of the switch
    keeps the switch's NAV and date (mf_transaction_crud.py, "For switch
    transactions, revert NAV to the most recent remaining transaction")."""
    w = mf_world
    switch_out, _ = _switched(w)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{switch_out['mf_transaction_id']}")
    assert _nav_state(db, w.fund_a) == (D("10.0000"), datetime(2026, 1, 10), D("1000.00"))
    # Today: (24.0000, 2026-02-10, 1200.00).
    assert _nav_state(db, w.fund_b) == (D("20.0000"), datetime(2026, 1, 10), D("1000.00"))
    _no_errors(w.api, w.uk)


@known_bug
def test_switch_delete_by_the_switch_in_row_reverts_the_source_funds_nav(mf_world, db):
    w = mf_world
    _, switch_in = _switched(w)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{switch_in['mf_transaction_id']}")
    assert _nav_state(db, w.fund_b) == (D("20.0000"), datetime(2026, 1, 10), D("1000.00"))
    # Today: (12.0000, 2026-02-10, 1200.00).
    assert _nav_state(db, w.fund_a) == (D("10.0000"), datetime(2026, 1, 10), D("1000.00"))
    _no_errors(w.api, w.uk)


# -- found while writing this suite ------------------------------------------------


@known_bug
def test_switch_delete_leaves_the_average_cost_at_invested_over_units(mf_world, db):
    """update_mutual_fund_balances recomputes the average cost from the stored,
    4-decimal average (mutual_fund_crud.py, "Calculate new average cost per
    unit") instead of from total_invested_cash. B: 50 units for 1000.00, plus
    20 units at 480.00 gives 21.1429; taking the 480.00 out again gives
    (70 x 21.1429 - 480) / 50 = 20.00006, stored as 20.0001."""
    w = mf_world
    switch_out, _ = _switched(w)
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{switch_out['mf_transaction_id']}")
    fund = db.fund(w.fund_b)
    assert (fund["total_units"], fund["total_invested_cash"]) == (D("50.000"), D("1000.0000"))
    # Today: 20.0001.
    assert fund["average_cost_per_unit"] == D("20.0000")


@known_bug
def test_sell_then_delete_restores_invested_cash_and_gain_exactly(mf_world, db):
    """A sell takes units x average cost (4 decimals) out of the fund's
    counters but stores the row's cost basis and gain at 2 decimals; the
    delete puts the row's 2-decimal values back. With an average cost that
    does not round (3 units for 100.00 is 33.3333) each round leaves a
    residue. The integrity report tolerates it; it is still drift."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 3, "100.00")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 1, "40.00")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{sell['mf_transaction_id']}")
    fund = db.fund(w.fund_a)
    assert fund["total_units"] == D("3.000")
    # Today: (99.9967, -0.0033).
    assert (fund["total_invested_cash"], fund["total_realized_gain"]) == (D("100.0000"), D("0.0000"))


@known_bug
def test_list_endpoints_give_null_transfer_id_for_rows_that_are_not_transfers(world):
    """The ledger and account lists build transfer_id with str(), which turns
    a missing id into the text "None" (transaction_crud.py,
    get_transactions_for_ledger_id and get_transactions_for_account_id).
    GET /transaction/{id} returns null for the same row."""
    w = world
    row = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)
    assert w.api.get(f"/ledger/{w.uk}/transaction/{row['transaction_id']}")["transfer_id"] is None
    by_ledger = w.api.get(f"/ledger/{w.uk}/transactions")["transactions"]
    by_account = w.api.get(f"/ledger/{w.uk}/account/{w.current}/transactions")["transactions"]
    # Today: ["None", "None"].
    assert [by_ledger[0]["transfer_id"], by_account[0]["transfer_id"]] == [None, None]

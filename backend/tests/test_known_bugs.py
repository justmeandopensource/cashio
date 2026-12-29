"""Known bugs, pinned as strict expected failures.

Each test asserts the CORRECT behaviour, so it fails today. ``strict`` means
the suite goes red the moment a bug is fixed (an unexpected pass): remove the
marker then, and move the test to the module for its area. ``raises=
AssertionError`` means only a wrong value counts as the expected failure; a
500 or any other exception still fails the run.

To see today's wrong values: ./run-tests tests/test_known_bugs.py --runxfail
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

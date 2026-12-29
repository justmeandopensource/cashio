"""Known bugs, pinned as strict expected failures.

Each test asserts the CORRECT behaviour, so it fails today. ``strict`` means
the suite goes red the moment a bug is fixed (an unexpected pass): remove the
marker then, and move the test to the module for its area. ``raises=
AssertionError`` means only a wrong value counts as the expected failure; a
500 or any other exception still fails the run.

To see today's wrong values: ./run-tests tests/test_known_bugs.py --runxfail
"""

from decimal import Decimal

import pytest

from tests.support import factories as f

D = Decimal
known_bug = pytest.mark.xfail(strict=True, raises=AssertionError)


@known_bug
def test_sell_then_delete_restores_external_cash_after_a_switch_out(mf_world, db):
    """A sell takes min(cost basis, external_cash_invested) off the external
    cash, but the record does not store how much that was, and a switch-out
    leaves external cash alone. After one, external cash (1000) is above
    invested cash (600), the delete finds no room to put anything back
    (mf_transaction_crud.py, _take_trade_back), and 100 is lost. No client
    shows this counter. A fix needs a new column on mf_transactions."""
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, "1000.00")
    f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00")
    assert db.fund(w.fund_a)["external_cash_invested"] == D("1000.0000")
    sell = f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 10, "120.00")
    w.api.delete(f"/ledger/{w.uk}/mf-transaction/{sell['mf_transaction_id']}")
    # Today: 900.0000.
    assert db.fund(w.fund_a)["external_cash_invested"] == D("1000.0000")

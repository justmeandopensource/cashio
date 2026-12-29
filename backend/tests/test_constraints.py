"""What the database itself refuses, whoever writes it (revision 0004).

The app never gets this far: it refuses with a clear 400 first. These rules
are for hand-written SQL and for bugs.
"""

import psycopg2
import pytest

from tests.support import factories as f

ROW = "UPDATE transactions SET {} WHERE transaction_id = %(tx)s"
LEG = "UPDATE transactions SET {} WHERE transaction_id = %(leg)s"
SPLIT = "UPDATE transaction_splits SET {} WHERE transaction_id = %(split)s"

REFUSED = {
    "no amount": ("transactions_one_side_check", ROW.format("debit = 0")),
    "both amounts": ("transactions_one_side_check", ROW.format("credit = 5")),
    "negative amount": ("transactions_one_side_check", ROW.format("debit = -5")),
    "transfer flag alone": ("transactions_transfer_fields_check", ROW.format("is_transfer = true")),
    "transfer type alone": ("transactions_transfer_fields_check", ROW.format("transfer_type = 'source'")),
    "leg without its flag": ("transactions_transfer_fields_check", LEG.format("is_transfer = false")),
    "two kinds": ("transactions_one_kind_check",
                  ROW.format("is_mf_transaction = true, is_asset_transaction = true")),
    "transfer and fund": ("transactions_one_kind_check", LEG.format("is_mf_transaction = true")),
    "two source legs": ("uq_transactions_transfer_leg", LEG.format("transfer_type = 'source'")),
    "negative split": ("transaction_splits_amounts_check", SPLIT.format("debit = -1")),
    "two-sided split": ("transaction_splits_amounts_check", SPLIT.format("credit = 1")),
    "no units": ("mf_transactions_units_check", "UPDATE mf_transactions SET units = 0"),
    "no quantity": ("asset_transactions_quantity_check", "UPDATE asset_transactions SET quantity = 0"),
    "fund below zero": ("mutual_funds_total_units_check", "UPDATE mutual_funds SET total_units = -0.001"),
    "asset below zero": ("physical_assets_total_quantity_check",
                         "UPDATE physical_assets SET total_quantity = -0.000001"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_the_database_refuses(full_world, db, case):
    w = full_world
    ids = {"tx": f.expense(w.api, w.uk, w.current, 5, w.groceries)["transaction_id"]}
    transfer = f.transfer(w.api, w.uk, w.current, w.savings, 40)
    ids["leg"] = db.transfer_legs(transfer)[1]["transaction_id"]
    ids["split"] = f.split_expense(
        w.api, w.uk, w.current, [(w.groceries, 6), (w.utilities, 4)])["transaction_id"]
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    f.asset_buy(w.api, w.uk, w.gold, w.current, 1, 50)
    constraint, sql = REFUSED[case]
    with db.unchanged():
        with pytest.raises(psycopg2.IntegrityError) as refused:
            db.execute(sql, **ids)
    assert refused.value.diag.constraint_name == constraint


def test_a_split_that_rounds_to_nothing_is_still_accepted(world, db):
    w = world
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "10.00"), (w.utilities, "0.004")],
                    total="10.00")
    assert db.count("transaction_splits") == 2

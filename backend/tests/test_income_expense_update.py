"""PUT /ledger/{id}/transaction/{id} on income and expense rows (items
2-split, 2-generic, 2-category).

The update is checked against the row as it will be after the change:
incoming fields over the stored ones, incoming splits or else the stored
ones. Every check runs before any write, including the balance reversal.
"""

from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import D as money
from tests.support.api import detail

D = Decimal


def _put(w, transaction_id, body, expect=200, ledger=None, api=None):
    return (api or w.api).put(
        f"/ledger/{ledger or w.uk}/transaction/{transaction_id}", body, expect=expect
    )


@pytest.fixture
def expense(world):
    """An expense of 50.00 on Current (Groceries)."""
    return f.expense(world.api, world.uk, world.current, "50.00", world.groceries,
                     notes="weekly shop", store="Tesco", tags=[{"name": "food"}])["transaction_id"]


@pytest.fixture
def split(world):
    """A split expense of 100.00 on Current: Groceries 60 + Utilities 40."""
    w = world
    return f.split_expense(w.api, w.uk, w.current, [(w.groceries, "60.00"), (w.utilities, "40.00")],
                           notes="mixed")["transaction_id"]


# -- happy paths ---------------------------------------------------------------


def test_amount_edit_on_an_asset_account(world, db, expense):
    w = world
    row = _put(w, expense, {"debit": 47.25})
    assert money(row["debit"]) == D("47.25")
    assert db.transaction(expense)["debit"] == D("47.25")
    assert db.balances(w.current) == (D("-47.25"), D("952.75"))


def test_amount_edit_on_a_liability_account(world, db):
    w = world
    tid = f.expense(w.api, w.uk, w.card, "200.00", w.utilities)["transaction_id"]
    _put(w, tid, {"debit": 180.00})
    assert db.balances(w.card) == (D("180.00"), D("180.00"))


def test_side_switch_from_expense_to_income(world, db, expense):
    w = world
    _put(w, expense, {"type": "income", "credit": 30.00, "debit": 0, "category_id": w.salary})
    stored = db.transaction(expense)
    assert (stored["credit"], stored["debit"], stored["category_id"]) == (D("30.00"), D("0.00"), w.salary)
    assert db.balance(w.current) == D("30.00")


def test_notes_tags_date_and_store_edits_leave_the_money_alone(world, db, expense):
    w = world
    f.expense(w.api, w.uk, w.current, "1.00", w.groceries, store="Co-op")
    _put(w, expense, {"notes": "big shop", "date": "2026-05-05T18:00:00", "store": " co-op ",
                      "location": "Rugby", "tags": [{"name": "weekly"}, {"name": "food"}]})
    stored = db.transaction(expense)
    assert (stored["notes"], stored["store"], stored["location"]) == ("big shop", "Co-op", "Rugby")
    assert stored["date"].isoformat() == "2026-05-05T18:00:00"
    assert db.tag_names(expense) == ["food", "weekly"]
    assert (stored["debit"], db.balance(w.current)) == (D("50.00"), D("-51.00"))
    _put(w, expense, {"tags": []})
    assert db.tag_names(expense) == []


def test_explicit_null_means_leave_unchanged(world, db, expense):
    w = world
    before = db.transaction(expense)
    _put(w, expense, {"account_id": None, "credit": None, "debit": None, "date": None,
                      "is_split": None, "is_asset_transaction": None, "notes": "only this"})
    after = db.transaction(expense)
    assert after["notes"] == "only this"
    for column in ("account_id", "credit", "debit", "date", "is_split", "is_asset_transaction"):
        assert after[column] == before[column]
    assert db.balance(w.current) == D("-50.00")


def test_move_to_another_asset_account(world, db, expense):
    w = world
    _put(w, expense, {"account_id": w.savings})
    assert db.transaction(expense)["account_id"] == w.savings
    assert db.balances(w.current) == (D("0.00"), D("1000.00"))
    assert db.balance(w.savings) == D("-50.00")


def test_move_to_a_liability_account_with_a_new_amount(world, db, expense):
    w = world
    _put(w, expense, {"account_id": w.card, "debit": 55.00})
    assert db.balance(w.current) == D("0.00")
    assert db.balances(w.card) == (D("55.00"), D("55.00"))


def test_web_form_body_for_a_plain_row(world, db, expense):
    """The web edit form resends every field on each save."""
    w = world
    body = {
        "account_id": w.current, "category_id": w.utilities, "type": "expense",
        "credit": 0, "debit": 52.5, "date": "2026-01-15T10:00:00", "notes": "edited",
        "store": "Tesco", "location": None, "is_split": False, "is_asset_transaction": False,
        "splits": [], "tags": [{"name": "food"}],
    }
    row = _put(w, expense, body)
    assert (row["category_id"], money(row["debit"]), row["notes"]) == (w.utilities, D("52.50"), "edited")
    assert db.balance(w.current) == D("-52.50")
    assert db.count("transaction_splits") == 0


def test_web_form_body_for_a_split_row_resent_unchanged(world, db, split):
    w = world
    body = {
        "account_id": w.current, "category_id": None, "type": "expense", "credit": 0, "debit": 100,
        "date": "2026-01-15T10:00:00", "notes": "mixed", "is_split": True, "is_asset_transaction": False,
        "splits": f.split_parts([(w.groceries, 60), (w.utilities, 40)]), "tags": [],
    }
    _put(w, split, body)
    assert [(s["category_id"], s["debit"]) for s in db.splits(split)] == [
        (w.groceries, D("60.00")), (w.utilities, D("40.00"))]
    assert db.balance(w.current) == D("-100.00")


def test_split_row_can_change_amount_with_new_splits(world, db, split):
    w = world
    _put(w, split, {"debit": 120, "splits": f.split_parts([(w.groceries, 70), (w.bank_fees, 50)])})
    assert [(s["category_id"], s["debit"]) for s in db.splits(split)] == [
        (w.groceries, D("70.00")), (w.bank_fees, D("50.00"))]
    assert db.balance(w.current) == D("-120.00")


def test_turning_a_plain_row_into_a_split(world, db, expense):
    w = world
    _put(w, expense, {"is_split": True, "category_id": None,
                      "splits": f.split_parts([(w.groceries, 20), (w.utilities, 30)])})
    stored = db.transaction(expense)
    assert (stored["is_split"], stored["category_id"], stored["debit"]) == (True, None, D("50.00"))
    assert len(db.splits(expense)) == 2
    assert db.balance(w.current) == D("-50.00")


def test_unsplitting_deletes_the_stored_splits(world, db, split):
    w = world
    _put(w, split, {"is_split": False, "category_id": w.groceries})
    stored = db.transaction(split)
    assert (stored["is_split"], stored["category_id"]) == (False, w.groceries)
    assert db.count("transaction_splits") == 0
    assert db.balance(w.current) == D("-100.00")


@pytest.mark.no_integrity_guard  # the planted row is the fault
def test_legacy_row_with_bad_splits_can_still_get_notes_and_tags(world, db, split):
    """Old data has split rows whose splits do not add up. A request that
    touches none of credit, debit, is_split or splits must keep working."""
    w = world
    db.execute("UPDATE transaction_splits SET debit = 55.00 WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", t=split, c=w.groceries)
    _put(w, split, {"notes": "annotated", "tags": [{"name": "legacy"}], "account_id": w.savings})
    assert db.transaction(split)["notes"] == "annotated"
    assert db.tag_names(split) == ["legacy"]
    assert db.balance(w.savings) == D("-100.00") and db.balance(w.current) == D("0.00")
    # ...but touching the amount is held to the rule.
    with db.unchanged():
        _put(w, split, {"debit": 100}, expect=400)


@pytest.mark.expect_warnings(category_is_group=1)
def test_legacy_group_category_can_be_resent(world, db, expense):
    """Rows created before groups were refused still carry one. The web form
    resends the stored category on every save, so it is not re-checked."""
    w = world
    db.execute("UPDATE transactions SET category_id = %(c)s WHERE transaction_id = %(t)s",
               c=w.living, t=expense)
    _put(w, expense, {"category_id": w.living, "notes": "still fine", "debit": 51})
    assert db.transaction(expense)["notes"] == "still fine"
    assert db.balance(w.current) == D("-51.00")


@pytest.mark.expect_warnings(category_is_group=1)
def test_stored_split_categories_are_not_rechecked(world, db, split):
    """Same for splits: ids already under the row pass, even a group."""
    w = world
    db.execute("UPDATE transaction_splits SET category_id = %(g)s WHERE transaction_id = %(t)s "
               "AND category_id = %(c)s", g=w.living, t=split, c=w.utilities)
    _put(w, split, {"splits": f.split_parts([(w.groceries, 60), (w.living, 40)])})
    assert [s["category_id"] for s in db.splits(split)] == [w.groceries, w.living]


# -- refusals: splits ----------------------------------------------------------


def test_amount_only_edit_on_a_split_row_is_refused(world, db, split):
    w = world
    with db.unchanged():
        body = _put(w, split, {"debit": 90}, expect=400)
    assert detail(body) == (
        "Splits (credit 0.00, debit 100.00) do not add up to the transaction "
        "(credit 0.00, debit 90.00)"
    )


def test_unbalanced_new_splits_are_refused(world, db, split):
    w = world
    with db.unchanged():
        _put(w, split, {"splits": f.split_parts([(w.groceries, 60), (w.utilities, 30)])}, expect=400)
        _put(w, split, {"splits": []}, expect=400)
        _put(w, split, {"debit": 100, "splits": [
            {"category_id": w.groceries, "debit": 100, "credit": 0},
            {"category_id": w.utilities, "debit": 0, "credit": 5},
        ]}, expect=400)


def test_marking_a_row_split_without_splits_is_refused(world, db, expense):
    w = world
    with db.unchanged():
        body = _put(w, expense, {"is_split": True}, expect=400)
    assert detail(body) == "A split transaction needs at least one split"


def test_splits_for_a_row_that_stays_plain_are_refused(world, db, expense):
    w = world
    with db.unchanged():
        body = _put(w, expense, {"splits": f.split_parts([(w.groceries, 50)])}, expect=400)
        assert "splits were sent but the transaction is not split" in detail(body)
        _put(w, expense, {"is_split": False, "splits": f.split_parts([(w.groceries, 50)])}, expect=400)


@pytest.mark.parametrize(
    "body",
    [{"debit": 0}, {"credit": 30}, {"debit": 0.004}, {"credit": 0, "debit": 0}],
    ids=["zero", "both-sides-after-merge", "rounds-to-zero", "zero-both"],
)
def test_final_amounts_must_have_exactly_one_side(world, db, expense, body):
    w = world
    with db.unchanged():
        got = _put(w, expense, body, expect=400)
    assert "Exactly one of credit and debit must be greater than 0" in detail(got)


# -- refusals: schema ----------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"debit": -1},
        {"credit": -1},
        {"credit": 5, "debit": 5},
        {"splits": [{"category_id": None, "debit": -1}]},
        {"splits": [{"category_id": None, "debit": 5, "credit": 5}]},
        {"type": "transfer"},
        {"date": "yesterday"},
    ],
    ids=["negative-debit", "negative-credit", "both-sides", "negative-split", "two-sided-split",
         "bad-type", "bad-date"],
)
def test_malformed_updates_are_422(world, db, expense, body):
    with db.unchanged():
        _put(world, expense, body, expect=422)


# -- refusals: account and flags -------------------------------------------------


@pytest.mark.parametrize("which", ["other-ledger", "other-user", "missing"])
def test_new_account_must_be_in_the_same_ledger(world2, bob_world, db, which):
    w = world2
    tid = f.expense(w.api, w.uk, w.current, "50.00", w.groceries)["transaction_id"]
    account_id = {"other-ledger": w.inr, "other-user": bob_world.account, "missing": 99999}[which]
    with db.unchanged():
        body = _put(w, tid, {"account_id": account_id}, expect=400)
    assert detail(body) == (
        f"account_id {account_id} is not an account in this ledger. To move money to "
        "another ledger, use a transfer. Nothing was changed."
    )


def test_is_asset_transaction_cannot_be_changed(world, db, expense):
    w = world
    with db.unchanged():
        body = _put(w, expense, {"is_asset_transaction": True, "notes": "x"}, expect=400)
    assert "is_asset_transaction cannot be changed" in detail(body)
    _put(w, expense, {"is_asset_transaction": False, "notes": "same value is ignored"})
    assert db.transaction(expense)["is_asset_transaction"] is False


# -- refusals: categories ----------------------------------------------------------


@pytest.mark.parametrize("which", ["other-user", "missing", "group"])
@pytest.mark.parametrize("where", ["row", "split"])
def test_new_category_must_be_the_callers_and_not_a_group(world, bob_world, db, which, where):
    w = world
    category = {"other-user": bob_world.category, "missing": 99999, "group": w.living}[which]
    if where == "row":
        tid = f.expense(w.api, w.uk, w.current, "50.00", w.groceries)["transaction_id"]
        body = {"category_id": category}
    else:
        tid = f.split_expense(w.api, w.uk, w.current,
                              [(w.groceries, "60.00"), (w.utilities, "40.00")])["transaction_id"]
        body = {"splits": f.split_parts([(w.groceries, 60), (category, 40)])}
    with db.unchanged():
        got = _put(w, tid, body, expect=400)
    wanted = "is a group category" if which == "group" else "is not one of your categories"
    assert wanted in detail(got) and "Nothing was changed" in detail(got)

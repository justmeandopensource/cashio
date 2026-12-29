"""POST /ledger/{id}/transaction/income and /expense (items 2-post,
2-create-split, 2-category).

Rules under test: amounts are stored rounded to 2 decimals and the balance
moves by the stored amount; exactly one of credit/debit is positive; a split
row's splits add up to it on both sides; the account is in the path ledger;
link flags are refused; categories are the caller's own, non-group ones. All
checks run before any write.
"""

from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import D as money
from tests.support.api import detail

D = Decimal


# -- happy paths ---------------------------------------------------------------


@pytest.mark.parametrize(
    "account, kind, balance, net",
    [
        ("current", "income", "250.00", "1250.00"),
        ("current", "expense", "-250.00", "750.00"),
        ("card", "income", "-250.00", "-250.00"),
        ("card", "expense", "250.00", "250.00"),
    ],
    ids=["asset-income", "asset-expense", "liability-income", "liability-expense"],
)
def test_balance_moves_with_the_account_type(world, db, account, kind, balance, net):
    """An asset's balance is what you have; a liability's is what you owe."""
    w = world
    account_id = getattr(w, account)
    create = f.income if kind == "income" else f.expense
    category = w.salary if kind == "income" else w.groceries
    row = create(w.api, w.uk, account_id, "250.00", category)
    assert db.balances(account_id) == (D(balance), D(net))
    stored = db.transaction(row["transaction_id"])
    side, other = ("credit", "debit") if kind == "income" else ("debit", "credit")
    assert (stored[side], stored[other]) == (D("250.00"), D("0.00"))
    assert not any(stored[flag] for flag in
                   ("is_split", "is_transfer", "is_asset_transaction", "is_mf_transaction"))
    assert stored["transfer_id"] is None and stored["transfer_type"] is None


def test_response_and_get_show_the_row(world):
    w = world
    row = f.expense(w.api, w.uk, w.current, "12.34", w.groceries, date="2026-04-01T08:15:00",
                    notes="milk", store="Tesco", location="Rugby", tags=[{"name": "food"}])
    assert (money(row["debit"]), money(row["credit"])) == (D("12.34"), 0)
    assert (row["account_id"], row["category_id"], row["notes"]) == (w.current, w.groceries, "milk")
    assert row["transfer_id"] is None and row["is_transfer"] is False
    assert [t["name"] for t in row["tags"]] == ["food"]
    got = w.api.get(f"/ledger/{w.uk}/transaction/{row['transaction_id']}")
    assert (got["category_name"], got["store"], got["location"]) == ("Groceries", "Tesco", "Rugby")
    assert got["date"] == "2026-04-01T08:15:00"


def test_lists_give_a_null_transfer_id_unless_the_row_is_a_transfer(world):
    w = world
    row = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)
    transfer_id = f.transfer(w.api, w.uk, w.current, w.savings, "7.00")
    for path in (f"/ledger/{w.uk}/transactions", f"/ledger/{w.uk}/account/{w.current}/transactions"):
        listed = {t["transaction_id"]: t["transfer_id"] for t in w.api.get(path)["transactions"]}
        assert listed.pop(row["transaction_id"]) is None
        assert set(listed.values()) == {str(transfer_id)}


def test_minimal_body(world, db):
    """What an API client sends: no flags, no splits, no category."""
    w = world
    row = w.api.post(
        f"/ledger/{w.uk}/transaction/expense",
        {"account_id": w.current, "type": "expense", "debit": 9.99, "date": f.DAY},
    )
    stored = db.transaction(row["transaction_id"])
    assert (stored["debit"], stored["category_id"], stored["is_split"]) == (D("9.99"), None, False)
    assert db.balance(w.current) == D("-9.99")


def test_tags_are_created_once_per_user(world, db):
    w = world
    first = f.expense(w.api, w.uk, w.current, "1.00", w.groceries, tags=[{"name": "food"}, {"name": "weekly"}])
    second = f.expense(w.api, w.uk, w.current, "2.00", w.groceries, tags=[{"name": "food"}])
    assert db.tag_names(first["transaction_id"]) == ["food", "weekly"]
    assert db.tag_names(second["transaction_id"]) == ["food"]
    assert db.count("tags") == 2
    assert db.scalar("SELECT count(DISTINCT user_id) FROM tags") == 1


def test_store_and_location_reuse_the_existing_spelling(world, db):
    w = world
    f.expense(w.api, w.uk, w.current, "1.00", w.groceries, store="Tesco Extra", location="Rugby")
    row = f.expense(w.api, w.uk, w.current, "2.00", w.groceries, store="  tesco   extra ", location="RUGBY")
    stored = db.transaction(row["transaction_id"])
    assert (stored["store"], stored["location"]) == ("Tesco Extra", "Rugby")
    blank = f.expense(w.api, w.uk, w.current, "3.00", w.groceries, store="   ", location="")
    stored = db.transaction(blank["transaction_id"])
    assert (stored["store"], stored["location"]) == (None, None)
    stores = w.api.get(f"/ledger/{w.uk}/transaction/store/list")
    assert [(s["name"], s["count"]) for s in stores] == [("Tesco Extra", 2)]


def test_split_expense(world, db):
    w = world
    row = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "60.00"), (w.utilities, "40.00")])
    stored = db.transaction(row["transaction_id"])
    assert (stored["debit"], stored["is_split"], stored["category_id"]) == (D("100.00"), True, None)
    assert [(s["category_id"], s["debit"], s["credit"]) for s in db.splits(row["transaction_id"])] == [
        (w.groceries, D("60.00"), D("0.00")), (w.utilities, D("40.00"), D("0.00"))]
    assert db.balance(w.current) == D("-100.00")
    splits = w.api.get(f"/ledger/{w.uk}/transaction/{row['transaction_id']}/splits")
    assert [(s["category_name"], money(s["debit"])) for s in splits] == [
        ("Groceries", D("60.00")), ("Utilities", D("40.00"))]


def test_split_income(world, db):
    w = world
    bonus = f.category(w.api, "Bonus", type="income")["category_id"]
    row = f.split_income(w.api, w.uk, w.current, [(w.salary, "2000.00"), (bonus, "500.00")])
    assert db.transaction(row["transaction_id"])["credit"] == D("2500.00")
    assert [(s["category_id"], s["credit"]) for s in db.splits(row["transaction_id"])] == [
        (w.salary, D("2000.00")), (bonus, D("500.00"))]
    assert db.balance(w.current) == D("2500.00")


def test_empty_split_list_on_a_plain_row_is_fine(world, db):
    w = world
    for splits in ([], None):
        f.expense(w.api, w.uk, w.current, "5.00", w.groceries, is_split=False, splits=splits)
    assert db.count("transactions") == 2 and db.count("transaction_splits") == 0


def test_float_noise_is_rounded_away(world, db):
    w = world
    row = f.expense(w.api, w.uk, w.current, "1.00", w.groceries, debit=0.1 + 0.2)
    assert db.transaction(row["transaction_id"])["debit"] == D("0.30")
    assert db.balance(w.current) == D("-0.30")


def test_three_decimal_splits_are_rounded_one_by_one(world, db):
    """5.004 + 5.006 is stored as 5.00 + 5.01, which is the 10.01 total."""
    w = world
    row = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "5.004"), (w.utilities, "5.006")],
                          total="10.01")
    assert [s["debit"] for s in db.splits(row["transaction_id"])] == [D("5.00"), D("5.01")]
    assert db.balance(w.current) == D("-10.01")


def test_refund_is_income_against_an_expense_category(world, db):
    """There is deliberately no income/expense type rule for categories."""
    w = world
    f.expense(w.api, w.uk, w.card, "80.00", w.groceries)
    refund = f.income(w.api, w.uk, w.card, "30.00", w.groceries)
    assert db.transaction(refund["transaction_id"])["category_id"] == w.groceries
    assert db.balance(w.card) == D("50.00")


def test_half_cent_rounds_up_and_the_balance_follows_the_stored_amount(world, db):
    w = world
    f.income(w.api, w.uk, w.savings, "1.00", w.salary)
    row = f.expense(w.api, w.uk, w.savings, "0.995", w.groceries)
    assert db.transaction(row["transaction_id"])["debit"] == D("1.00")
    assert db.balances(w.savings) == (D("0.00"), D("0.00"))


# -- refusals: scope and flags -----------------------------------------------------


def test_ledger_must_be_the_callers(world, bob_world, db):
    w = world
    with db.unchanged():
        for api, ledger in ((bob_world.api, w.uk), (w.api, 99999), (w.api, bob_world.ledger)):
            body = f.expense(api, ledger, w.current, "5.00", expect=404)
            assert detail(body) == "Ledger not found"
            f.income(api, ledger, w.current, "5.00", expect=404)


@pytest.mark.parametrize("which", ["other-ledger", "other-user", "missing"])
def test_account_must_be_in_the_path_ledger(world2, bob_world, db, which):
    w = world2
    account_id = {"other-ledger": w.inr, "other-user": bob_world.account, "missing": 99999}[which]
    with db.unchanged():
        for create in (f.income, f.expense):
            body = create(w.api, w.uk, account_id, "5.00", expect=400)
            # One message for all three, so the id of someone else's account reveals nothing.
            assert detail(body) == (
                f"account_id {account_id} is not an account in this ledger. Nothing was changed."
            )


@pytest.mark.parametrize(
    "flags, message",
    [
        ({"is_transfer": True}, "is_transfer, transfer_id and transfer_type cannot be set"),
        ({"transfer_id": "00000000-0000-4000-8000-000000000000"}, "cannot be set"),
        ({"transfer_id": "not-a-uuid"}, "cannot be set"),
        ({"transfer_type": "source"}, "cannot be set"),
        ({"is_asset_transaction": True}, "is_asset_transaction cannot be set"),
    ],
    ids=["is_transfer", "transfer_id", "transfer_id-not-uuid", "transfer_type", "is_asset_transaction"],
)
def test_link_flags_are_refused(world, db, flags, message):
    w = world
    with db.unchanged():
        for create in (f.income, f.expense):
            body = create(w.api, w.uk, w.current, "5.00", w.groceries, expect=400, **flags)
            assert message in detail(body) and "Nothing was changed" in detail(body)


def test_false_and_null_flags_are_accepted(world, db):
    w = world
    f.expense(w.api, w.uk, w.current, "5.00", w.groceries, is_transfer=False, transfer_id=None,
              transfer_type=None, is_asset_transaction=False)
    assert db.count("transactions") == 1


def test_type_and_side_must_match_the_endpoint(world, db):
    w = world
    with db.unchanged():
        w.api.post(f"/ledger/{w.uk}/transaction/income",
                   {"account_id": w.current, "type": "expense", "debit": 5, "date": f.DAY}, expect=400)
        w.api.post(f"/ledger/{w.uk}/transaction/expense",
                   {"account_id": w.current, "type": "income", "credit": 5, "date": f.DAY}, expect=400)
        w.api.post(f"/ledger/{w.uk}/transaction/income",
                   {"account_id": w.current, "type": "income", "debit": 5, "date": f.DAY}, expect=400)
        w.api.post(f"/ledger/{w.uk}/transaction/expense",
                   {"account_id": w.current, "type": "expense", "credit": 5, "date": f.DAY}, expect=400)
        w.api.post(f"/ledger/{w.uk}/transaction/expense",
                   {"account_id": w.current, "type": "transfer", "debit": 5, "date": f.DAY}, expect=422)


# -- refusals: splits ----------------------------------------------------------------


@pytest.mark.parametrize("splits", [None, []], ids=["no-splits", "empty-list"])
def test_split_row_needs_splits(world, db, splits):
    w = world
    with db.unchanged():
        body = f.expense(w.api, w.uk, w.current, "10.00", expect=400, is_split=True, splits=splits)
    assert detail(body) == "A split transaction needs at least one split"


def test_splits_must_add_up_to_the_row(world, db):
    w = world
    with db.unchanged():
        body = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "60.00"), (w.utilities, "30.00")],
                               total="100.00", expect=400)
        assert detail(body) == (
            "Splits (credit 0.00, debit 90.00) do not add up to the transaction "
            "(credit 0.00, debit 100.00)"
        )
        f.split_income(w.api, w.uk, w.current, [(w.salary, "60.00")], total="100.00", expect=400)


def test_splits_must_add_up_on_the_other_side_too(world, db):
    """Debits add up, but one split also carries a credit the row does not have."""
    w = world
    splits = [
        {"category_id": w.groceries, "debit": 100, "credit": 0},
        {"category_id": w.utilities, "debit": 0, "credit": 10},
    ]
    with db.unchanged():
        body = f.expense(w.api, w.uk, w.current, "100.00", expect=400, is_split=True, splits=splits)
    assert "Splits (credit 10.00, debit 100.00)" in detail(body)


def test_splits_are_compared_after_rounding(world, db):
    """5.005 + 5.005 is 10.01 on paper, but is stored as 5.01 + 5.01 = 10.02."""
    w = world
    with db.unchanged():
        body = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "5.005"), (w.utilities, "5.005")],
                               total="10.01", expect=400)
    assert "debit 10.02" in detail(body) and "debit 10.01" in detail(body)


def test_splits_on_a_plain_row_are_refused_not_dropped(world, db):
    w = world
    with db.unchanged():
        body = f.expense(w.api, w.uk, w.current, "10.00", w.groceries, expect=400, is_split=False,
                         splits=f.split_parts([(w.groceries, "10.00")]))
    assert "splits were sent but the transaction is not split" in detail(body)


def test_zero_amounts_are_refused(world, db):
    w = world
    with db.unchanged():
        # A split row may arrive with 0/0 past the schema; the final-state check stops it.
        body = f.expense(w.api, w.uk, w.current, 0, expect=400, is_split=True,
                         splits=f.split_parts([(w.groceries, 0)]))
        assert "Exactly one of credit and debit must be greater than 0" in detail(body)
        # 0.004 is positive on the wire and 0.00 once stored.
        body = f.expense(w.api, w.uk, w.current, "0.004", w.groceries, expect=400)
        assert "Exactly one of credit and debit must be greater than 0" in detail(body)
        f.expense(w.api, w.uk, w.current, 0, w.groceries, expect=422)
        f.income(w.api, w.uk, w.current, 0, w.salary, expect=422)


# -- refusals: schema ------------------------------------------------------------------


@pytest.mark.parametrize(
    "amounts",
    [{"debit": -5}, {"credit": -5, "debit": 0}, {"credit": 5, "debit": 5}],
    ids=["negative-debit", "negative-credit", "both-sides"],
)
def test_bad_amount_shapes_are_422(world, db, amounts):
    w = world
    with db.unchanged():
        f.expense(w.api, w.uk, w.current, "5.00", w.groceries, expect=422, **amounts)
        f.expense(w.api, w.uk, w.current, "5.00", expect=422, is_split=True,
                  splits=[{"category_id": w.groceries, "credit": 0, "debit": 5, **amounts}])


# -- refusals: categories ----------------------------------------------------------------


@pytest.mark.parametrize("which", ["other-user", "missing", "group"])
@pytest.mark.parametrize("where", ["row", "split"])
def test_category_must_be_the_callers_and_not_a_group(world, bob_world, db, which, where):
    w = world
    category = {"other-user": bob_world.category, "missing": 99999, "group": w.living}[which]
    with db.unchanged():
        if where == "row":
            body = f.expense(w.api, w.uk, w.current, "10.00", category, expect=400)
        else:
            body = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "4.00"), (category, "6.00")],
                                   expect=400)
    if which == "group":
        assert detail(body) == (
            f"category_id {category} is a group category; use one of its sub-categories. "
            "Nothing was changed."
        )
    else:
        # Missing and someone else's read the same.
        assert detail(body) == (
            f"category_id {category} is not one of your categories. Nothing was changed."
        )


def test_no_category_is_allowed(world, db):
    w = world
    row = f.expense(w.api, w.uk, w.current, "10.00", None)
    assert db.transaction(row["transaction_id"])["category_id"] is None
    split = f.split_expense(w.api, w.uk, w.current, [(None, "4.00"), (w.groceries, "6.00")])
    assert [s["category_id"] for s in db.splits(split["transaction_id"])] == [None, w.groceries]


def test_tag_names_are_trimmed_and_repeats_count_once(world, db):
    w = world
    tags = [{"name": "food"}, {"name": " food "}]
    row = f.expense(w.api, w.uk, w.current, "1.00", w.groceries, tags=tags)
    assert db.tag_names(row["transaction_id"]) == ["food"]
    with db.unchanged():
        f.expense(w.api, w.uk, w.current, "1.00", w.groceries, tags=[{"name": "x" * 51}], expect=422)
        f.expense(w.api, w.uk, w.current, "1.00", w.groceries, tags=[{"name": " "}], expect=422)

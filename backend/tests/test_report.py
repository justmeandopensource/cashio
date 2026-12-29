"""GET /ledger/{id}/report, and the definition of income and expense behind it
(app/repositories/entries.py)."""

import pytest

from tests.support import factories as f
from tests.support.api import D, detail


def report(api, ledger, expect=200, **params):
    return api.get(f"/ledger/{ledger}/report", params=params, expect=expect)


def expenses(body, *labels):
    """{group value(s): expense} of the rows."""
    def key(row):
        values = tuple(row["group"][label] for label in labels)
        return values[0] if len(values) == 1 else values
    return {key(row): D(row["expense"]) for row in body["rows"]}


@pytest.fixture
def shops(world):
    """January to March: 100 + 30 - 10 (refund) at Tesco, 60 split, 5 without a store."""
    w = world
    common = {"location": "Rugby"}
    f.expense(w.api, w.uk, w.current, "100.00", w.groceries, date="2026-01-31T23:59:59", store="Tesco",
              tags=[{"name": "food"}, {"name": "week"}], **common)
    f.expense(w.api, w.uk, w.card, "30.00", w.groceries, date="2026-02-01T00:00:00", store="Tesco",
              tags=[{"name": "food"}], notes="party 50% off", **common)
    f.income(w.api, w.uk, w.current, "10.00", w.groceries, date="2026-02-10T10:00:00", store="Tesco")
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "40.00"), (w.bank_fees, "20.00")],
                    date="2026-03-05T10:00:00", store="Tesco Express", tags=[{"name": "week"}])
    f.expense(w.api, w.uk, w.current, "5.00", w.utilities, date="2026-03-06T10:00:00", store="  ")
    f.income(w.api, w.uk, w.current, "2000.00", w.salary, date="2026-03-07T10:00:00")
    return w


# -- what counts ---------------------------------------------------------------


def test_refunds_lower_the_expense_and_splits_count_by_category(shops):
    w = shops
    body = report(w.api, w.uk, group_by="category")
    assert expenses(body, "category") == {
        "Groceries": D("160"), "Bank fees": D("20"), "Utilities": D("5"), "Salary": D("0")}
    assert body["totals"] == {"expense": 185.0, "income": 2000.0, "entries": 7}
    assert body["uncategorised_entries"] == 0 and body["truncated"] is False


def test_transfers_and_trades_do_not_count_but_their_charges_do(full_world):
    w = full_world
    f.transfer(w.api, w.uk, w.current, w.savings, "100.00", fee="2.50", fee_category=w.bank_fees)
    f.transfer(w.api, w.uk, w.current, w.savings, "50.00")
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00")
    f.asset_buy(w.api, w.uk, w.gold, w.current, 1, "60.00")
    body = report(w.api, w.uk, group_by="category")
    assert expenses(body, "category") == {"Bank fees": D("2.50")}
    assert body["uncategorised_entries"] == 0


def test_rows_without_a_category_are_reported_not_hidden(world):
    w = world
    f.expense(w.api, w.uk, w.current, "9.00")
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "4.00"), (None, "6.00")])
    body = report(w.api, w.uk)
    assert body["totals"] == {"expense": 4.0, "income": 0.0, "entries": 1}
    assert body["uncategorised_entries"] == 2
    assert report(w.api, w.uk, category_id=w.groceries)["uncategorised_entries"] == 0


# -- groups --------------------------------------------------------------------


def test_months_run_forward_and_a_day_belongs_to_its_month(shops):
    w = shops
    body = report(w.api, w.uk, group_by="month")
    assert [(r["group"]["month"], r["expense"], r["income"]) for r in body["rows"]] == [
        ("2026-01", 100.0, 0.0), ("2026-02", 20.0, 0.0), ("2026-03", 65.0, 2000.0)]
    assert [r["group"] for r in report(w.api, w.uk, group_by="year")["rows"]] == [{"year": 2026}]


def test_two_groups_time_first_then_largest(shops):
    w = shops
    body = report(w.api, w.uk, group_by=["store", "month"], category_type="expense")
    assert [tuple(r["group"].values()) + (r["expense"],) for r in body["rows"]] == [
        ("Tesco", "2026-01", 100.0), ("Tesco", "2026-02", 20.0),
        ("Tesco Express", "2026-03", 60.0), (None, "2026-03", 5.0)]


def test_parent_category_account_and_owner(shops):
    w = shops
    body = report(w.api, w.uk, group_by="parent_category", category_type="expense")
    assert [r["group"] for r in body["rows"]] == [
        {"parent_category": "Living", "parent_category_id": w.living},
        {"parent_category": "Bank fees", "parent_category_id": w.bank_fees}]
    assert expenses(body, "parent_category") == {"Living": D("165"), "Bank fees": D("20")}
    assert expenses(report(w.api, w.uk, group_by="account"), "account_id") == {
        w.current: D("155"), w.card: D("30")}
    assert expenses(report(w.api, w.uk, group_by="owner"), "owner") == {None: D("185")}


def test_a_transaction_with_two_tags_is_in_both_rows_and_once_in_the_totals(shops):
    w = shops
    body = report(w.api, w.uk, group_by="tag", category_type="expense")
    assert expenses(body, "tag") == {"food": D("130"), "week": D("160"), None: D("-5")}
    assert body["totals"]["expense"] == 185.0


# -- filters -------------------------------------------------------------------


@pytest.mark.parametrize(
    "params, expense",
    [
        ({"store": "tesco"}, 120),  # exact, whatever the case
        ({"store": "tesco", "match": "contains"}, 180),
        ({"store": "Tes"}, 0),
        ({"store": "%", "match": "contains"}, 0),  # not a wildcard
        ({"location": "RUGBY"}, 130),
        ({"from_date": "2026-02-01"}, 85),
        ({"to_date": "2026-01-31"}, 100),  # the whole last day
        ({"from_date": "2026-02-01", "to_date": "2026-02-28"}, 20),
        ({"tags": ["food", "week"]}, 190),
        ({"tags": ["Food", "week"], "tags_match": "all"}, 100),
        ({"search_text": "50% OFF"}, 30),
        ({"category_type": "income"}, 0),
    ],
)
def test_filters(shops, params, expense):
    assert report(shops.api, shops.uk, **params)["totals"]["expense"] == expense


def test_a_category_filter_takes_only_its_splits_and_a_group_its_children(shops):
    w = shops
    assert report(w.api, w.uk, category_id=w.bank_fees)["totals"] == {"expense": 20.0, "income": 0.0, "entries": 1}
    assert report(w.api, w.uk, category_id=w.living)["totals"]["expense"] == 165.0
    assert report(w.api, w.uk, account_id=w.card)["totals"]["expense"] == 30.0


def test_search_text_finds_the_note_of_a_split(world, db):
    w = world
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "6.00"), (w.utilities, "4.00")], notes="weekly")
    db.execute("UPDATE transaction_splits SET notes = 'bulb' WHERE category_id = %(c)s", c=w.utilities)
    assert report(w.api, w.uk, search_text="bulb")["totals"]["expense"] == 4.0
    assert report(w.api, w.uk, search_text="weekly")["totals"]["expense"] == 10.0


def test_limit_cuts_the_rows_and_says_so_but_not_the_totals(shops):
    w = shops
    body = report(w.api, w.uk, group_by="category", limit=1)
    assert [r["group"]["category"] for r in body["rows"]] == ["Salary"]
    assert body["truncated"] is True and body["totals"]["expense"] == 185.0


# -- refusals and scope --------------------------------------------------------


@pytest.mark.parametrize(
    "params, status",
    [
        ({"group_by": "shop"}, 422),
        ({"group_by": ["year", "month", "store"]}, 422),
        ({"stores": "Tesco"}, 422),  # a misspelt filter
        ({"limit": 0}, 422),
        ({"from_date": "2026-02-01", "to_date": "2026-01-01"}, 400),
        ({"category_id": 99999}, 404),
        ({"account_id": 99999}, 404),
    ],
)
def test_bad_parameters_are_refused(shops, params, status):
    report(shops.api, shops.uk, expect=status, **params)


def test_nothing_of_another_user_or_ledger(shops, bob_world):
    w, bob = shops, bob_world
    f.expense(bob.api, bob.ledger, bob.account, "7.00", bob.category, store="Tesco", tags=[{"name": "food"}])
    assert detail(report(bob.api, w.uk, expect=404)) == "Ledger not found"
    assert detail(report(w.api, w.uk, expect=404, category_id=bob.category)) == "Category not found"
    assert detail(report(w.api, w.uk, expect=404, account_id=bob.account)) == "Account not found"
    assert report(bob.api, bob.ledger, store="tesco", tags="food")["totals"]["expense"] == 7.0
    assert report(w.api, w.uk, store="tesco")["totals"]["expense"] == 120.0


def test_an_api_token_can_read_it_and_nothing_is_written(shops, db):
    key = f.api_key_for(shops.api)
    with db.unchanged(ignore=("api_tokens",)):
        assert report(key, shops.uk, group_by="month")["totals"]["entries"] == 7


# -- agreement with the insights -----------------------------------------------


def test_same_numbers_as_the_insights(shops):
    w = shops
    f.transfer(w.api, w.uk, w.current, w.savings, "100.00", fee="2.50", fee_category=w.bank_fees,
               date="2026-03-20T10:00:00")
    months = {r["group"]["month"]: r for r in report(w.api, w.uk, group_by="month")["rows"]}
    trend = w.api.get(f"/ledger/{w.uk}/insights/income-expense-trend",
                      params={"period_type": "monthly_since_beginning"})["trend_data"]
    assert {t["period"]: (t["income"], t["expense"]) for t in trend} == {
        m: (r["income"], r["expense"]) for m, r in months.items()}
    overview = w.api.get(f"/ledger/{w.uk}/insights/current-month-overview", params={"month": "2026-03"})
    march = {"from_date": "2026-03-01", "to_date": "2026-03-31"}
    assert overview["total_expense"] == report(w.api, w.uk, **march)["totals"]["expense"] == 67.5
    by_parent = expenses(report(w.api, w.uk, group_by="parent_category", category_type="expense", **march),
                         "parent_category")
    assert {c["name"]: D(c["value"]) for c in overview["expense_categories_breakdown"]} == by_parent

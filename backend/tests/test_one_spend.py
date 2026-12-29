"""Budgets and insights add up money by the definition in
app/repositories/entries.py, so they agree with GET /ledger/{id}/report."""

from datetime import datetime, timedelta

import pytest

from tests.support import factories as f
from tests.support.api import D


def insight(w, name, expect=200, **params):
    return w.api.get(f"/ledger/{w.uk}/insights/{name}", params=params, expect=expect)


def report(w, **params):
    return w.api.get(f"/ledger/{w.uk}/report", params=params)


def amounts(rows, label, value="amount"):
    return {row[label]: D(row[value]) for row in rows}


@pytest.fixture
def year(mf_world):
    """2025: every kind of entry the old queries of these screens got wrong."""
    w = mf_world
    trip = [{"name": "trip"}]
    f.expense(w.api, w.uk, w.current, "100.00", w.groceries, date="2025-01-01T00:00:00",
              store="Tesco", location="Rugby", tags=trip)
    f.income(w.api, w.uk, w.current, "30.00", w.groceries, date="2025-01-01T18:00:00",
             store="Tesco ", location="Rugby", tags=trip)  # a refund
    f.income(w.api, w.uk, w.current, "8.00", w.utilities, date="2025-03-02T10:00:00",
             store="Power Co")  # a refund with nothing against it
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "40.00"), (w.utilities, "20.00")],
                    date="2025-06-10T10:00:00", store="Tesco", location="Leeds",
                    tags=[{"name": "trip"}, {"name": "party"}])
    f.transfer(w.api, w.uk, w.current, w.savings, "500.00", fee="2.50", fee_category=w.bank_fees,
               date="2025-07-01T10:00:00", tags=["trip"])
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, "100.00", charges="1.25",
             category_id=w.charges, date="2025-08-01T10:00:00")
    f.income(w.api, w.uk, w.current, "2000.00", w.salary, date="2025-09-01T10:00:00")
    f.expense(w.api, w.uk, w.card, "9.00", w.groceries, date="2025-12-31T23:30:00", store="Aldi")
    return w


# -- calendar ------------------------------------------------------------------


def test_the_calendar_has_refunds_fees_charges_and_the_last_evening(year):
    body = insight(year, "expense-calendar", year=2025)
    assert amounts(body["expenses"], "date") == {
        "2025-01-01": D("70"), "2025-03-02": D("-8"), "2025-06-10": D("60"),
        "2025-07-01": D("2.50"), "2025-08-01": D("1.25"), "2025-12-31": D("9")}
    assert body["total_expense"] == 134.75 == report(
        year, from_date="2025-01-01", to_date="2025-12-31")["totals"]["expense"]


def test_a_calendar_year_ends_at_midnight_and_can_be_empty(year):
    w = year
    f.expense(w.api, w.uk, w.current, "3.00", w.groceries, date="2026-01-01T00:00:00")
    assert insight(w, "expense-calendar", year=2025)["total_expense"] == 134.75
    assert amounts(insight(w, "expense-calendar", year=2026)["expenses"], "date") == {"2026-01-01": D("3")}
    assert insight(w, "expense-calendar", year=2020) == {"expenses": [], "total_expense": 0.0}


# -- tags ----------------------------------------------------------------------


def test_a_tag_counts_splits_refunds_and_transfer_fees(year):
    body = insight(year, "tag-trend", tag_names="trip")
    assert body["tag_breakdown"] == [{"tag": "trip", "amount": 132.5}]
    assert body["category_breakdown"] == [
        {"category": "Groceries", "amount": 110.0, "type": "expense"},
        {"category": "Utilities", "amount": 20.0, "type": "expense"},
        {"category": "Bank fees", "amount": 2.5, "type": "expense"}]
    assert body["summary"]["total_amount"] == 132.5 == report(year, tags="trip")["totals"]["expense"]


def test_a_transaction_with_two_selected_tags_is_once_in_the_total(year):
    body = insight(year, "tag-trend", tag_names=["trip", "party"])
    assert amounts(body["tag_breakdown"], "tag") == {"trip": D("132.5"), "party": D("60")}
    assert sum(amounts(body["category_breakdown"], "category").values()) == D("132.5")
    assert body["summary"]["total_amount"] == 132.5


def test_a_tag_with_only_refunds_or_only_income(year):
    w = year
    f.income(w.api, w.uk, w.current, "5.00", w.groceries, tags=[{"name": "back"}])
    f.income(w.api, w.uk, w.current, "50.00", w.salary, tags=[{"name": "bonus"}])
    back = insight(w, "tag-trend", tag_names="back")
    assert back == {"tag_breakdown": [{"tag": "back", "amount": 0.0}], "category_breakdown": [],
                    "summary": {"total_amount": 0.0}}
    bonus = insight(w, "tag-trend", tag_names="bonus")
    assert bonus["category_breakdown"] == [{"category": "Salary", "amount": 50.0, "type": "income"}]
    assert bonus["summary"]["total_amount"] == 50.0


# -- stores and locations ------------------------------------------------------


def test_stores_net_refunds_and_never_chart_a_negative_one(year):
    body = insight(year, "expense-by-store")
    assert amounts(body["store_data"], "store") == {"Tesco": D("130"), "Aldi": D("9")}
    assert body["total_expense"] == 131.0  # the 8 back from Power Co is in it


def test_a_store_and_its_categories_have_the_same_total(year):
    body = insight(year, "expense-by-store/categories", store_name="Tesco")
    assert amounts(body["category_data"], "category") == {"Groceries": D("110"), "Utilities": D("20")}
    assert body["total_expense"] == 130.0
    assert [round(c["percentage"], 1) for c in body["category_data"]] == [84.6, 15.4]
    place = insight(year, "expense-by-location/categories", location_name="Rugby")
    assert place["location"] == "Rugby" and place["total_expense"] == 70.0
    assert insight(year, "expense-by-store/categories", store_name="Nowhere")["category_data"] == []


def test_the_total_is_of_all_locations_not_of_the_ten_listed(world):
    w = world
    for number in range(1, 13):
        f.expense(w.api, w.uk, w.current, number, w.groceries, location=f"Town {number:02}")
    body = insight(w, "expense-by-location")
    assert [row["location"] for row in body["location_data"]] == [f"Town {n:02}" for n in range(12, 2, -1)]
    assert body["total_expense"] == 78.0
    assert body["location_data"][0]["percentage"] == pytest.approx(12 / 78 * 100)


def test_store_periods(world):
    w = world
    now = datetime.now()
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    for amount, day in ((1, first), (2, first - timedelta(seconds=1)), (4, now - timedelta(days=400))):
        f.expense(w.api, w.uk, w.current, amount, w.groceries, store="Aldi", date=day.isoformat())
    totals = {p: insight(w, "expense-by-store", period_type=p)["total_expense"]
              for p in ("this_month", "last_12_months", "all_time")}
    assert totals == {"this_month": 1.0, "last_12_months": 3.0, "all_time": 7.0}


# -- budgets -------------------------------------------------------------------


def test_a_budget_counts_refunds_splits_and_transfer_fees_of_its_period(world):
    w = world
    first = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    this, last = first.isoformat(), (first - timedelta(seconds=1)).isoformat()
    f.expense(w.api, w.uk, w.current, "50.00", w.groceries, date=this)
    f.income(w.api, w.uk, w.current, "15.00", w.groceries, date=this)
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, "5.00"), (w.utilities, "7.00")], date=this)
    f.expense(w.api, w.uk, w.current, "99.00", w.groceries, date=last)
    f.transfer(w.api, w.uk, w.current, w.savings, "100.00", fee="2.50", fee_category=w.bank_fees, date=this)
    made = [
        w.api.post(f"/ledger/{w.uk}/budgets", {"category_id": c, "period": "monthly", "amount": 100}, expect=201)
        for c in (w.groceries, w.bank_fees, w.charges)
    ]
    assert [b["actual_spend"] for b in made] == [40.0, 2.5, 0.0]
    body = w.api.get(f"/ledger/{w.uk}/budgets", params={"period": "monthly"})
    assert {b["category_id"]: b["actual_spend"] for b in body["budgets"]} == {
        w.groceries: 40.0, w.bank_fees: 2.5, w.charges: 0.0}
    assert body["total_spent"] == 42.5
    changed = w.api.put(f"/ledger/{w.uk}/budgets/{made[0]['budget_id']}", {"amount": 60})
    assert changed["actual_spend"] == 40.0
    assert w.api.get(f"/ledger/{w.uk}/budgets", params={"period": "yearly"})["budgets"] == []


# -- trends and the month overview ---------------------------------------------


def test_the_month_overview_by_group_and_category(year):
    w = year
    january = insight(w, "current-month-overview", month="2025-01")
    assert january["total_expense"] == 70.0 and january["prev_month_total_expense"] == 0.0
    june = insight(w, "current-month-overview", month="2025-06")
    assert june["income_categories_breakdown"] == []
    assert june["expense_categories_breakdown"] == [
        {"category_id": w.living, "name": "Living", "value": 60.0, "children": [
            {"category_id": w.groceries, "name": "Groceries", "value": 40.0, "children": None},
            {"category_id": w.utilities, "name": "Utilities", "value": 20.0, "children": None}]}]
    march = insight(w, "current-month-overview", month="2025-03")
    assert march["total_expense"] == -8.0 and march["expense_categories_breakdown"] == []
    october = insight(w, "current-month-overview", month="2025-10")
    assert october["total_income"] == 0.0 and october["prev_month_total_income"] == 2000.0
    december = insight(w, "current-month-overview", month="2025-12")
    assert december["total_expense"] == 9.0


def test_category_trend_of_a_group_and_of_an_income_category(year):
    w = year
    group = insight(w, "category-trend", category_id=w.living, period_type="yearly_since_beginning")
    assert group["is_group"] is True and group["trend_data"] == [
        {"period": "2025", "categories": [
            {"category_name": "Groceries", "amount": 119.0}, {"category_name": "Utilities", "amount": 12.0}]}]
    assert group["summary"] == {"total": 131, "highest": {"period": "2025", "amount": 131}, "average": 131}
    months = insight(w, "category-trend", category_id=w.groceries, period_type="monthly_since_beginning")
    assert [(p["period"], p["categories"][0]["amount"]) for p in months["trend_data"]] == [
        ("2025-01", 70.0), ("2025-06", 40.0), ("2025-12", 9.0)]
    assert months["summary"] == {"total": 119, "highest": {"period": "2025-01", "amount": 70}, "average": 40}
    salary = insight(w, "category-trend", category_id=w.salary, period_type="monthly_since_beginning")
    assert salary["category_type"] == "income" and salary["summary"]["total"] == 2000


def test_income_expense_trend_and_its_summary(year):
    body = insight(year, "income-expense-trend", period_type="monthly_since_beginning")
    assert {t["period"]: (t["income"], t["expense"]) for t in body["trend_data"]} == {
        "2025-01": (0.0, 70.0), "2025-03": (0.0, -8.0), "2025-06": (0.0, 60.0), "2025-07": (0.0, 2.5),
        "2025-08": (0.0, 1.25), "2025-09": (2000.0, 0.0), "2025-12": (0.0, 9.0)}
    assert body["summary"]["income"] == {
        "total": 2000.0, "highest": {"period": "2025-09", "amount": 2000.0}, "average": 2000.0}
    assert body["summary"]["expense"]["highest"] == {"period": "2025-01", "amount": 70.0}


def test_account_insights_are_of_that_account_only(world):
    w = world
    day = (datetime.now() - timedelta(days=40)).replace(microsecond=0).isoformat()
    month = day[:7]
    f.expense(w.api, w.uk, w.current, "50.00", w.groceries, date=day)
    f.income(w.api, w.uk, w.current, "20.00", w.groceries, date=day)
    f.income(w.api, w.uk, w.current, "5.00", w.utilities, date=day)
    f.income(w.api, w.uk, w.current, "100.00", w.salary, date=day)
    f.transfer(w.api, w.uk, w.current, w.savings, "300.00", fee="10.00", fee_category=w.bank_fees, date=day)
    f.expense(w.api, w.uk, w.card, "99.00", w.groceries, date=day)
    body = w.api.get(f"/ledger/{w.uk}/account/{w.current}/insights")
    assert body == {
        "trend_data": [{"period": month, "income": 100.0, "expense": 35.0}],
        "top_categories": [
            {"name": "Groceries", "amount": 30.0, "percentage": 75.0},
            {"name": "Bank fees", "amount": 10.0, "percentage": 25.0}],
        "summary": {"total_income": 100, "total_expense": 35, "avg_income": 100, "avg_expense": 35}}
    empty = w.api.get(f"/ledger/{w.uk}/account/{w.savings}/insights")
    assert empty["trend_data"] == [] and empty["top_categories"] == []


def test_a_ledger_without_entries(world):
    w = world
    assert insight(w, "income-expense-trend")["trend_data"] == []
    assert insight(w, "category-trend", category_id=w.living)["summary"] == {
        "total": 0, "highest": {"period": None, "amount": 0}, "average": 0}
    assert insight(w, "current-month-overview")["total_expense"] == 0.0
    assert insight(w, "expense-by-store")["store_data"] == []


def test_nothing_of_another_ledger_or_user(year, bob_world):
    bob = bob_world
    f.expense(bob.api, bob.ledger, bob.account, "7.00", bob.category, store="Tesco", tags=[{"name": "trip"}],
              date="2025-01-01T10:00:00")
    assert insight(year, "expense-by-store")["total_expense"] == 131.0
    assert insight(year, "tag-trend", tag_names="trip")["summary"]["total_amount"] == 132.5
    assert insight(year, "expense-calendar", year=2025)["total_expense"] == 134.75
    insight(year, "category-trend", expect=404, category_id=bob.category)

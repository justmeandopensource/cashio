"""Options of the list endpoints for API clients: ``include=splits``,
``with_xirr=false``, ``limit`` and ``offset``. Without them the web UI's
answers stay the same."""

from datetime import datetime, timedelta

from sqlalchemy import event

from app.database.connection import engine
from tests.support import factories as f


def _statements(call):
    """The SELECTs a request runs."""
    seen: list[str] = []

    def note(_conn, _cursor, statement, *_rest):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    try:
        call()
    finally:
        event.remove(engine, "before_cursor_execute", note)
    return len(seen)


# -- include=splits ------------------------------------------------------------


def test_include_splits_gives_the_lines_of_the_splits_endpoint(world):
    w = world
    split = f.split_expense(w.api, w.uk, w.current, [(w.groceries, "7.25"), (w.utilities, "2.75")])
    plain = f.expense(w.api, w.uk, w.current, "5.00", w.groceries)
    transfer = f.transfer(w.api, w.uk, w.current, w.savings, 100, fee="1.50", fee_category=w.bank_fees)

    rows = w.api.get(f"/ledger/{w.uk}/transactions", params={"include": "splits", "per_page": 50})["transactions"]
    by_id = {r["transaction_id"]: r for r in rows}
    assert by_id[plain["transaction_id"]]["splits"] is None

    source = next(r for r in rows if r["transfer_id"] == transfer and r["transfer_type"] == "source")
    for row in (by_id[split["transaction_id"]], source):
        assert row["splits"] == w.api.get(f"/ledger/{w.uk}/transaction/{row['transaction_id']}/splits")
    assert [s["category_name"] for s in by_id[split["transaction_id"]]["splits"]] == ["Groceries", "Utilities"]


def test_splits_are_left_out_unless_asked_for(world):
    w = world
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, 7), (w.utilities, 3)])
    row = w.api.get(f"/ledger/{w.uk}/transactions")["transactions"][0]
    assert row["splits"] is None and row["split_category_names"] == ["Groceries", "Utilities"]
    w.api.get(f"/ledger/{w.uk}/transactions", params={"include": "tags"}, expect=422)


def test_a_category_search_still_gives_every_line_of_the_split(world):
    w = world
    f.split_expense(w.api, w.uk, w.current, [(w.groceries, 7), (w.utilities, 3)])
    row = w.api.get(
        f"/ledger/{w.uk}/transactions", params={"include": "splits", "category_id": w.groceries}
    )["transactions"][0]
    assert len(row["splits"]) == 2 and row["filter_matched_split"]["debit"] == 7


def test_include_splits_costs_no_query_per_row(world):
    w = world

    def search():
        w.api.get(f"/ledger/{w.uk}/transactions", params={"include": "splits"})

    f.split_expense(w.api, w.uk, w.current, [(w.groceries, 7), (w.utilities, 3)])
    one = _statements(search)
    for _ in range(4):
        f.split_expense(w.api, w.uk, w.current, [(w.groceries, 7), (w.utilities, 3)])
    assert _statements(search) == one


# -- the fund list -------------------------------------------------------------


def test_the_fund_list_can_leave_out_xirr(mf_world):
    w = mf_world
    start = (datetime.now() - timedelta(days=730)).isoformat()
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 100, 1000, date=start)
    w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/update-nav", {"latest_nav": 12.1})

    full = w.api.get(f"/ledger/{w.uk}/mutual-funds")
    bought = next(x for x in full if x["mutual_fund_id"] == w.fund_a)
    unused = next(x for x in full if x["mutual_fund_id"] == w.fund_b)
    assert bought["holding_period_days"] == 730 and 9.5 < bought["xirr_percentage"] < 10.5
    assert unused["holding_period_days"] is None and unused["xirr_percentage"] is None

    quick = w.api.get(f"/ledger/{w.uk}/mutual-funds", params={"with_xirr": False})
    blank = {"xirr_percentage": None, "holding_period_days": None}
    assert quick == [{**x, **blank} for x in full]


def test_the_fund_list_costs_no_query_per_fund(mf_world):
    w = mf_world

    def funds():
        w.api.get(f"/ledger/{w.uk}/mutual-funds")

    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    before = _statements(funds)
    for n in range(3):
        extra = f.fund(w.api, w.uk, w.amc, f"Fund {n}")["mutual_fund_id"]
        f.mf_buy(w.api, w.uk, extra, w.broker, 10, 100)
    assert _statements(funds) == before


# -- fund history --------------------------------------------------------------


def test_fund_history_in_pages(mf_world):
    w = mf_world
    path = f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/transactions"
    # All on one day, so only the id gives them an order.
    ids = [f.mf_buy(w.api, w.uk, w.fund_a, w.broker, n, n * 10)["mf_transaction_id"] for n in range(1, 6)]
    newest_first = ids[::-1]

    def page(**params):
        return [r["mf_transaction_id"] for r in w.api.get(path, params=params)]

    assert page() == newest_first
    assert page(limit=2) == newest_first[:2]
    assert page(limit=2, offset=2) == newest_first[2:4]
    assert page(offset=4) == newest_first[4:]
    assert page(limit=2, offset=9) == []
    w.api.get(path, params={"limit": 0}, expect=422)
    w.api.get(path, params={"offset": -1}, expect=422)


def test_one_fund_transaction(mf_world):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 4, 40, 8, 40)
    for row in w.api.get(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/transactions"):
        assert w.api.get(f"/ledger/{w.uk}/mf-transaction/{row['mf_transaction_id']}") == row
    other = f.ledger(w.api, "Other")["ledger_id"]
    w.api.get(f"/ledger/{other}/mf-transaction/{row['mf_transaction_id']}", expect=404)
    w.api.get(f"/ledger/{w.uk}/mf-transaction/999999", expect=404)

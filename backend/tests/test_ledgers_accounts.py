"""Ledgers and accounts: creation, scoping, opening balances, and the
account transaction list (items 2-post companion, 2-scope)."""

from decimal import Decimal

import pytest

from tests.support import factories as f
from tests.support.api import D as money
from tests.support.api import detail

D = Decimal


# -- ledgers ---------------------------------------------------------------------


def test_first_ledger_becomes_the_default(client, db):
    api = f.create_user(client, "alice")
    assert api.get("/user/me")["default_ledger_id"] is None
    assert api.get("/ledger/list") == []
    uk = f.ledger(api, "UK")
    assert (uk["name"], uk["currency_symbol"], uk["nav_service_type"]) == ("UK", "£", "uk")
    assert api.get("/user/me")["default_ledger_id"] == uk["ledger_id"]
    india = f.ledger(api, "India", currency="₹", nav="india")
    assert api.get("/user/me")["default_ledger_id"] == uk["ledger_id"]
    assert sorted(l["name"] for l in api.get("/ledger/list")) == ["India", "UK"]
    api.put("/user/default-ledger", {"ledger_id": india["ledger_id"]})
    assert db.scalar("SELECT default_ledger_id FROM users") == india["ledger_id"]
    api.put("/user/default-ledger", {"ledger_id": None})
    assert db.scalar("SELECT default_ledger_id FROM users") is None


def test_ledger_names_are_unique_per_user(world, bob_world, db):
    with db.unchanged():
        assert detail(f.ledger(world.api, "UK", expect=400)) == "Ledger name already exists"
        f.ledger(world.api, "", expect=400)
        f.ledger(world.api, "No currency", currency="", expect=400)
    f.ledger(bob_world.api, "UK")  # another user may reuse the name


def test_unknown_nav_service_type_is_a_constraint_violation(world, db):
    """The column is varchar plus a CHECK (as in production), not an enum: an
    unknown value is refused by the database and answered with 409."""
    with db.unchanged():
        refused = f.ledger(world.api, "Mars", nav="mars", expect=409)
        assert refused == {"detail": "Database constraint violation."}
        world.api.put(f"/ledger/{world.uk}/update", {"nav_service_type": "mars"}, expect=409)
    assert db.scalar("SELECT nav_service_type FROM ledgers WHERE ledger_id = %(id)s", id=world.uk) == "uk"


def test_ledger_update(world2, db):
    w = world2
    updated = w.api.put(f"/ledger/{w.uk}/update", {"name": "United Kingdom", "notes": "main"})
    assert (updated["name"], updated["notes"], updated["currency_symbol"]) == ("United Kingdom", "main", "£")
    with db.unchanged():
        body = w.api.put(f"/ledger/{w.uk}/update", {"name": "India"}, expect=400)
    assert "already exists" in detail(body)


def test_ledgers_are_private(world, bob_world, db):
    w, bob = world, bob_world
    assert [l["ledger_id"] for l in bob.api.get("/ledger/list")] == [bob.ledger]
    with db.unchanged():
        bob.api.get(f"/ledger/{w.uk}", expect=404)
        bob.api.put(f"/ledger/{w.uk}/update", {"name": "Mine now"}, expect=404)
        bob.api.put("/user/default-ledger", {"ledger_id": w.uk}, expect=404)
        bob.api.get(f"/ledger/{w.uk}/accounts", expect=404)
        f.account(bob.api, w.uk, "Squatter", expect=404)
        w.api.get("/ledger/99999", expect=404)


# -- accounts --------------------------------------------------------------------


def test_opening_balance_counts_in_net_balance_only(world, db):
    w = world
    account = f.account(w.api, w.uk, "ISA", subtype="isa", opening="250.00")
    assert (money(account["opening_balance"]), money(account["balance"]), money(account["net_balance"])) == (
        D("250.00"), 0, D("250.00"))
    f.expense(w.api, w.uk, account["account_id"], "40.00", w.groceries)
    assert db.balances(account["account_id"]) == (D("-40.00"), D("210.00"))
    none = f.account(w.api, w.uk, "Wallet", subtype="cash")
    assert db.balances(none["account_id"]) == (D("0.00"), D("0.00"))


def test_editing_the_opening_balance_recomputes_net_balance(world, db):
    w = world
    f.expense(w.api, w.uk, w.current, "40.00", w.groceries)
    assert db.balances(w.current) == (D("-40.00"), D("960.00"))
    updated = w.api.put(f"/ledger/{w.uk}/account/{w.current}/update",
                        {"opening_balance": 1500, "name": "Main current", "owner": "Alice"})
    assert (updated["name"], updated["owner"]) == ("Main current", "Alice")
    assert db.balances(w.current) == (D("-40.00"), D("1460.00"))
    # Fields left out stay as they are.
    w.api.put(f"/ledger/{w.uk}/account/{w.current}/update", {"notes": "joint"})
    assert db.balances(w.current) == (D("-40.00"), D("1460.00"))


def test_account_names_are_unique_per_ledger(world2, db):
    w = world2
    with db.unchanged():
        assert detail(f.account(w.api, w.uk, "Current", expect=400)) == "Account already exists"
        f.account(w.api, w.uk, "Bad type", type="equity", expect=422)
        f.account(w.api, w.uk, "Bad subtype", subtype="piggy_bank", expect=422)
    f.account(w.api, w.india, "Current")  # another ledger may reuse the name


def test_account_list_filters(world):
    w = world
    names = lambda **params: [a["name"] for a in w.api.get(f"/ledger/{w.uk}/accounts", params=params)]
    assert names() == ["Card", "Current", "Savings"]
    assert names(type="liability") == ["Card"]
    assert names(type="asset", subtype="savings_account") == ["Savings"]
    assert names(subtype="isa") == []
    subtypes = w.api.get(f"/ledger/{w.uk}/accounts/subtypes")
    assert subtypes["credit_card"]["types"] == ["liability"]


@pytest.mark.parametrize("suffix", ["", "/transactions", "/summary"])
@pytest.mark.parametrize("case", ["other-ledger", "other-user", "missing", "foreign-ledger"])
def test_accounts_outside_the_path_ledger_are_404(world2, bob_world, db, case, suffix):
    w, bob = world2, bob_world
    ledger, account_id, message = {
        "other-ledger": (w.uk, w.inr, "Account not found"),
        "other-user": (w.uk, bob.account, "Account not found"),
        "missing": (w.uk, 99999, "Account not found"),
        "foreign-ledger": (bob.ledger, w.current, "Ledger not found"),
    }[case]
    with db.unchanged():
        body = w.api.get(f"/ledger/{ledger}/account/{account_id}{suffix}", expect=404)
        assert detail(body) == message
        w.api.put(f"/ledger/{ledger}/account/{account_id}/update", {"name": "Renamed"}, expect=404)


def test_account_transaction_list_pages(world):
    w = world
    path = f"/ledger/{w.uk}/account/{w.savings}/transactions"
    empty = w.api.get(path)
    assert (empty["transactions"], empty["total_transactions"], empty["total_pages"]) == ([], 0, 0)
    for day in (1, 2, 3):
        f.income(w.api, w.uk, w.savings, f"{day}.00", w.salary, date=f"2026-03-0{day}T12:00:00")
    f.income(w.api, w.uk, w.current, "99.00", w.salary)  # another account: not listed
    first = w.api.get(path, params={"per_page": 2})
    assert [money(t["credit"]) for t in first["transactions"]] == [D("3.00"), D("2.00")]  # newest first
    assert (first["total_transactions"], first["total_pages"], first["current_page"], first["per_page"]) == (
        3, 2, 1, 2)
    second = w.api.get(path, params={"per_page": 2, "page": 2})
    assert [money(t["credit"]) for t in second["transactions"]] == [D("1.00")]
    assert w.api.get(path, params={"per_page": 2, "page": 3})["transactions"] == []
    for bad in ({"per_page": 51}, {"per_page": 0}, {"page": 0}):
        w.api.get(path, params=bad, expect=422)


def test_account_summary_and_ledger_list_filters(world):
    w = world
    f.income(w.api, w.uk, w.current, "100.00", w.salary, date="2026-03-01T12:00:00", notes="pay")
    f.expense(w.api, w.uk, w.current, "30.00", w.groceries, date="2026-03-02T12:00:00", tags=[{"name": "food"}])
    f.expense(w.api, w.uk, w.card, "20.00", w.utilities, date="2026-03-03T12:00:00")
    summary = w.api.get(f"/ledger/{w.uk}/account/{w.current}/summary")
    assert (money(summary["total_credit"]), money(summary["total_debit"]), summary["transaction_count"]) == (
        D("100.00"), D("30.00"), 2)
    listed = lambda **params: w.api.get(f"/ledger/{w.uk}/transactions", params=params)
    assert listed()["total_transactions"] == 3
    assert listed(account_id=w.card)["total_transactions"] == 1
    assert listed(transaction_type="expense")["total_transactions"] == 2
    assert listed(category_id=w.groceries)["total_transactions"] == 1
    assert listed(tags="food")["total_transactions"] == 1
    assert listed(search_text="pay")["total_transactions"] == 1
    march_2 = listed(from_date="2026-03-02T00:00:00", to_date="2026-03-02T23:59:59")
    assert (march_2["total_transactions"], money(march_2["total_debit"]), money(march_2["net_amount"])) == (
        1, D("30.00"), D("-30.00"))

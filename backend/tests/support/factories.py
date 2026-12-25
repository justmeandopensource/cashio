"""Builders for test data. Everything is created through the HTTP API, the
way the web UI and API clients do it, and each builder returns the response
JSON. ``expect=`` lets a refusal test send the same body and get the error
body back instead.
"""

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Iterable

from fastapi.testclient import TestClient

from tests.support.api import Api
from tests.support.db import shared_db

PASSWORD = "correct-horse-battery"
DAY = "2026-01-15T10:00:00"


def _num(value: Any) -> float | None:
    """Amounts go out as JSON numbers, like the web UI sends them."""
    return None if value is None else float(Decimal(str(value)))


# -- users -------------------------------------------------------------------


def create_user(client: TestClient, name: str, *, password: str = PASSWORD) -> Api:
    """Register a user and return an Api authenticated with a JWT.

    The token is minted directly, not through /user/login: real login (and its
    rate limit) is exercised only in test_auth.py.
    """
    from app.security.user_security import create_access_token

    response = client.post(
        "/user/create",
        json={
            "full_name": name.title(),
            "username": name,
            "email": f"{name}@example.test",
            "password": password,
        },
    )
    assert response.status_code == 200, response.text
    user_id = shared_db().scalar(
        "SELECT user_id FROM users WHERE username = %(u)s", u=name
    )
    token = create_access_token(SimpleNamespace(username=name))
    return Api(client, {"Authorization": f"Bearer {token}"}, username=name, user_id=user_id)


def api_key_for(api: Api, name: str = "test key") -> Api:
    """The same user authenticated with a new API token (X-API-Key)."""
    created = api.post("/user/api-tokens", {"name": name})
    keyed = api.with_headers({"X-API-Key": created["token"]})
    keyed.token_id = created["id"]
    return keyed


# -- ledgers, accounts, categories --------------------------------------------


def ledger(api: Api, name: str, currency: str = "£", nav: str = "uk", expect: int = 200) -> dict:
    return api.post(
        "/ledger/create",
        {"name": name, "currency_symbol": currency, "nav_service_type": nav},
        expect=expect,
    )


def account(
    api: Api,
    ledger_id: int,
    name: str,
    type: str = "asset",
    subtype: str | None = None,
    opening: Any = None,
    expect: int = 200,
) -> dict:
    body = {
        "name": name,
        "type": type,
        "subtype": subtype or ("credit_card" if type == "liability" else "current_account"),
    }
    if opening is not None:
        body["opening_balance"] = _num(opening)
    return api.post(f"/ledger/{ledger_id}/account/create", body, expect=expect)


def category(
    api: Api,
    name: str,
    type: str = "expense",
    is_group: bool = False,
    parent: int | None = None,
    expect: int = 200,
) -> dict:
    return api.post(
        "/category/create",
        {"name": name, "type": type, "is_group": is_group, "parent_category_id": parent},
        expect=expect,
    )


# -- income, expense, splits ---------------------------------------------------


def _row(kind: str, account_id: int, amount: Any, category_id: int | None, date: str, extra: dict) -> dict:
    body = {
        "account_id": account_id,
        "type": kind,
        "credit": _num(amount) if kind == "income" else 0,
        "debit": _num(amount) if kind == "expense" else 0,
        "date": date,
        "category_id": category_id,
    }
    body.update(extra)
    return body


def income(
    api: Api,
    ledger_id: int,
    account_id: int,
    amount: Any,
    category_id: int | None = None,
    *,
    date: str = DAY,
    expect: int = 200,
    **extra,
) -> dict:
    body = _row("income", account_id, amount, category_id, date, extra)
    return api.post(f"/ledger/{ledger_id}/transaction/income", body, expect=expect)


def expense(
    api: Api,
    ledger_id: int,
    account_id: int,
    amount: Any,
    category_id: int | None = None,
    *,
    date: str = DAY,
    expect: int = 200,
    **extra,
) -> dict:
    body = _row("expense", account_id, amount, category_id, date, extra)
    return api.post(f"/ledger/{ledger_id}/transaction/expense", body, expect=expect)


def split_parts(parts: Iterable[tuple[int | None, Any]], side: str = "debit") -> list[dict]:
    """[(category_id, amount), ...] as the API's split list."""
    other = "credit" if side == "debit" else "debit"
    return [
        {"category_id": category_id, side: _num(amount), other: 0, "notes": None}
        for category_id, amount in parts
    ]


def split_expense(
    api: Api,
    ledger_id: int,
    account_id: int,
    parts: Iterable[tuple[int | None, Any]],
    *,
    total: Any = None,
    date: str = DAY,
    expect: int = 200,
    **extra,
) -> dict:
    parts = list(parts)
    if total is None:
        total = sum((Decimal(str(amount)) for _, amount in parts), Decimal("0"))
    return expense(
        api, ledger_id, account_id, total, None,
        date=date, expect=expect, is_split=True, splits=split_parts(parts), **extra,
    )


def split_income(
    api: Api,
    ledger_id: int,
    account_id: int,
    parts: Iterable[tuple[int | None, Any]],
    *,
    total: Any = None,
    date: str = DAY,
    expect: int = 200,
    **extra,
) -> dict:
    parts = list(parts)
    if total is None:
        total = sum((Decimal(str(amount)) for _, amount in parts), Decimal("0"))
    return income(
        api, ledger_id, account_id, total, None,
        date=date, expect=expect, is_split=True, splits=split_parts(parts, "credit"), **extra,
    )


# -- transfers -----------------------------------------------------------------


def transfer_body(
    source: int,
    destination: int,
    amount: Any,
    *,
    destination_amount: Any = None,
    fee: Any = None,
    fee_category: int | None = None,
    date: str = DAY,
    notes: str | None = None,
    tags: list[str] | None = None,
) -> dict:
    body: dict[str, Any] = {
        "source_account_id": source,
        "destination_account_id": destination,
        "source_amount": _num(amount),
        "date": date,
        "notes": notes,
    }
    if destination_amount is not None:
        body["destination_amount"] = _num(destination_amount)
    if fee is not None:
        body["fee_amount"] = _num(fee)
    if fee_category is not None:
        body["fee_category_id"] = fee_category
    if tags is not None:
        body["tags"] = [{"name": name} for name in tags]
    return body


def transfer(api: Api, ledger_id: int, source: int, destination: int, amount: Any, **kwargs) -> str:
    """Create a transfer and return its transfer_id.

    The POST answers with a message only, so the id is read back from the
    source account's newest transfer leg.
    """
    api.post(
        f"/ledger/{ledger_id}/transaction/transfer",
        transfer_body(source, destination, amount, **kwargs),
    )
    transfer_id = shared_db().scalar(
        "SELECT transfer_id::text FROM transactions "
        "WHERE account_id = %(a)s AND transfer_type = 'source' "
        "ORDER BY transaction_id DESC LIMIT 1",
        a=source,
    )
    assert transfer_id, "transfer was not created"
    return transfer_id


# -- mutual funds ----------------------------------------------------------------


def amc(api: Api, ledger_id: int, name: str = "Vanguard", expect: int = 200) -> dict:
    return api.post(f"/ledger/{ledger_id}/amc/create", {"name": name}, expect=expect)


def fund(api: Api, ledger_id: int, amc_id: int, name: str, expect: int = 200, **extra) -> dict:
    return api.post(
        f"/ledger/{ledger_id}/mutual-fund/create",
        {"name": name, "amc_id": amc_id, **extra},
        expect=expect,
    )


def _mf_trade(
    kind: str,
    api: Api,
    ledger_id: int,
    fund_id: int,
    account_id: int | None,
    units: Any,
    amount: Any,
    charges: Any,
    category_id: int | None,
    date: str,
    expect: int,
    extra: dict,
) -> dict:
    body: dict[str, Any] = {
        "mutual_fund_id": fund_id,
        "transaction_type": kind,
        "units": _num(units),
        "amount_excluding_charges": _num(amount),
        "other_charges": _num(charges),
        "transaction_date": date,
    }
    if account_id is not None:
        body["account_id"] = account_id
    if category_id is not None:
        body["expense_category_id"] = category_id
    body.update(extra)
    return api.post(f"/ledger/{ledger_id}/mf-transaction/{kind}", body, expect=expect)


def mf_buy(
    api: Api, ledger_id: int, fund_id: int, account_id: int | None, units: Any, amount: Any,
    *, charges: Any = 0, category_id: int | None = None, date: str = DAY, expect: int = 200, **extra,
) -> dict:
    return _mf_trade("buy", api, ledger_id, fund_id, account_id, units, amount, charges,
                     category_id, date, expect, extra)


def mf_sell(
    api: Api, ledger_id: int, fund_id: int, account_id: int | None, units: Any, amount: Any,
    *, charges: Any = 0, category_id: int | None = None, date: str = DAY, expect: int = 200, **extra,
) -> dict:
    return _mf_trade("sell", api, ledger_id, fund_id, account_id, units, amount, charges,
                     category_id, date, expect, extra)


def mf_switch(
    api: Api, ledger_id: int, source_fund: int, target_fund: int,
    source_units: Any, source_amount: Any, target_units: Any, target_amount: Any,
    *, date: str = DAY, expect: int = 200,
):
    """Switch units between funds. Returns [switch_out row, switch_in row]."""
    return api.post(
        f"/ledger/{ledger_id}/mf-transaction/switch",
        {
            "source_mutual_fund_id": source_fund,
            "target_mutual_fund_id": target_fund,
            "source_units": _num(source_units),
            "source_amount": _num(source_amount),
            "target_units": _num(target_units),
            "target_amount": _num(target_amount),
            "transaction_date": date,
        },
        expect=expect,
    )


# -- physical assets ---------------------------------------------------------------


def asset_type(api: Api, ledger_id: int, name: str = "Gold", expect: int = 200) -> dict:
    return api.post(
        f"/ledger/{ledger_id}/asset-type/create",
        {"name": name, "unit_name": "grams", "unit_symbol": "g"},
        expect=expect,
    )


def asset(api: Api, ledger_id: int, asset_type_id: int, name: str = "Gold coins", expect: int = 200) -> dict:
    return api.post(
        f"/ledger/{ledger_id}/physical-asset/create",
        {"name": name, "asset_type_id": asset_type_id},
        expect=expect,
    )


def _asset_trade(kind, api, ledger_id, asset_id, account_id, quantity, price, date, expect) -> dict:
    return api.post(
        f"/ledger/{ledger_id}/asset-transaction/{kind}",
        {
            "physical_asset_id": asset_id,
            "transaction_type": kind,
            "quantity": _num(quantity),
            "price_per_unit": _num(price),
            "account_id": account_id,
            "transaction_date": date,
        },
        expect=expect,
    )


def asset_buy(api: Api, ledger_id: int, asset_id: int, account_id: int, quantity: Any, price: Any,
              *, date: str = DAY, expect: int = 200) -> dict:
    return _asset_trade("buy", api, ledger_id, asset_id, account_id, quantity, price, date, expect)


def asset_sell(api: Api, ledger_id: int, asset_id: int, account_id: int, quantity: Any, price: Any,
               *, date: str = DAY, expect: int = 200) -> dict:
    return _asset_trade("sell", api, ledger_id, asset_id, account_id, quantity, price, date, expect)


# -- worlds ---------------------------------------------------------------------------


def build_world(client: TestClient, username: str = "alice") -> SimpleNamespace:
    """One user with a UK ledger, three accounts and the usual categories."""
    api = create_user(client, username)
    uk = ledger(api, "UK")["ledger_id"]
    living = category(api, "Living", is_group=True)["category_id"]
    return SimpleNamespace(
        api=api,
        uk=uk,
        current=account(api, uk, "Current", opening=1000)["account_id"],
        savings=account(api, uk, "Savings", subtype="savings_account")["account_id"],
        card=account(api, uk, "Card", type="liability")["account_id"],
        salary=category(api, "Salary", type="income")["category_id"],
        living=living,
        groceries=category(api, "Groceries", parent=living)["category_id"],
        utilities=category(api, "Utilities", parent=living)["category_id"],
        bank_fees=category(api, "Bank fees")["category_id"],
        charges=category(api, "Investment charges")["category_id"],
    )


def add_india(world: SimpleNamespace) -> SimpleNamespace:
    world.india = ledger(world.api, "India", currency="₹", nav="india")["ledger_id"]
    world.inr = account(world.api, world.india, "INR savings", subtype="savings_account")["account_id"]
    return world


def build_bob(client: TestClient) -> SimpleNamespace:
    """A second user, to prove one user's ids mean nothing to another."""
    api = create_user(client, "bob")
    lid = ledger(api, "Bob's ledger")["ledger_id"]
    return SimpleNamespace(
        api=api,
        ledger=lid,
        account=account(api, lid, "Bob current", opening=500)["account_id"],
        category=category(api, "Bob spending")["category_id"],
        income_category=category(api, "Bob pay", type="income")["category_id"],
    )


def add_funds(world: SimpleNamespace) -> SimpleNamespace:
    api, uk = world.api, world.uk
    world.broker = account(api, uk, "Broker cash", opening=5000)["account_id"]
    world.amc = amc(api, uk)["amc_id"]
    world.fund_a = fund(api, uk, world.amc, "Fund A")["mutual_fund_id"]
    world.fund_b = fund(api, uk, world.amc, "Fund B")["mutual_fund_id"]
    return world


def add_gold(world: SimpleNamespace) -> SimpleNamespace:
    world.gold_type = asset_type(world.api, world.uk)["asset_type_id"]
    world.gold = asset(world.api, world.uk, world.gold_type)["physical_asset_id"]
    return world

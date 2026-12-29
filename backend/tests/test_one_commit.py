"""Every request that moves money is one database transaction."""

import asyncio
from decimal import Decimal


from tests.support import factories as f
from tests.support.faults import commits


def _history(w, db):
    """One of everything to edit and delete."""
    api, uk = w.api, w.uk
    f.asset_buy(api, uk, w.gold, w.current, 1, 10)
    f.mf_buy(api, uk, w.fund_a, w.broker, 100, 1000)
    w.row = f.expense(api, uk, w.current, 10, w.groceries)["transaction_id"]
    w.transfer = f.transfer(api, uk, w.current, w.savings, 20)
    w.leg = db.transfer_legs(w.transfer)[1]["transaction_id"]
    w.mf = f.mf_buy(api, uk, w.fund_a, w.broker, 5, 50)["mf_transaction_id"]
    w.switch = f.mf_switch(api, uk, w.fund_a, w.fund_b, 2, 20, 4, 20)[0]["mf_transaction_id"]
    w.trade = f.asset_buy(api, uk, w.gold, w.current, 1, 10)["asset_transaction_id"]
    w.empty_fund = f.fund(api, uk, w.amc, "Empty")["mutual_fund_id"]
    w.empty_asset = f.asset(api, uk, w.gold_type, "Empty")["physical_asset_id"]


def _paths(w) -> str:
    return f"/ledger/{w.uk}"


WRITES = {
    "income": lambda w, api: f.income(api, w.uk, w.current, 5, w.salary),
    "expense": lambda w, api: f.expense(api, w.uk, w.current, 5, w.groceries, tags=[{"name": "t"}]),
    "split": lambda w, api: f.split_expense(api, w.uk, w.current, [(w.groceries, 3), (w.utilities, 4)]),
    "transaction update": lambda w, api: api.put(
        f"{_paths(w)}/transaction/{w.row}", {"debit": 11, "account_id": w.savings}),
    "transaction delete": lambda w, api: api.delete(f"{_paths(w)}/transaction/{w.row}"),
    "transfer": lambda w, api: api.post(
        f"{_paths(w)}/transaction/transfer",
        f.transfer_body(w.current, w.savings, 5, fee=1, fee_category=w.bank_fees, tags=["t"])),
    "transfer update": lambda w, api: api.put(
        f"{_paths(w)}/transfer/{w.transfer}", f.transfer_body(w.card, w.savings, 7)),
    "transfer delete": lambda w, api: api.delete(f"{_paths(w)}/transaction/{w.leg}"),
    "mf buy": lambda w, api: f.mf_buy(api, w.uk, w.fund_a, w.broker, 1, 10, charges=1,
                                      category_id=w.charges),
    "mf sell": lambda w, api: f.mf_sell(api, w.uk, w.fund_a, w.broker, 1, 10),
    "mf switch": lambda w, api: f.mf_switch(api, w.uk, w.fund_a, w.fund_b, 1, 10, 1, 10),
    "mf notes": lambda w, api: api.patch(f"{_paths(w)}/mf-transaction/{w.mf}", {"notes": "n"}),
    "mf delete": lambda w, api: api.delete(f"{_paths(w)}/mf-transaction/{w.mf}"),
    "mf switch delete": lambda w, api: api.delete(f"{_paths(w)}/mf-transaction/{w.switch}"),
    "fund nav": lambda w, api: api.put(
        f"{_paths(w)}/mutual-fund/{w.fund_a}/update-nav", {"latest_nav": 11}),
    "bulk nav": lambda w, api: api.put(
        f"{_paths(w)}/mutual-funds/bulk-update-nav",
        {"updates": [{"mutual_fund_id": x, "latest_nav": 12, "nav_date": "15-01-2026"}
                     for x in (w.fund_b, w.fund_a)]}),
    "fund delete": lambda w, api: api.delete(f"{_paths(w)}/mutual-fund/{w.empty_fund}"),
    "asset buy": lambda w, api: f.asset_buy(api, w.uk, w.gold, w.current, 1, 10),
    "asset sell": lambda w, api: f.asset_sell(api, w.uk, w.gold, w.current, 1, 10),
    "asset notes": lambda w, api: api.patch(
        f"{_paths(w)}/asset-transaction/{w.trade}", {"notes": "n"}),
    "asset trade delete": lambda w, api: api.delete(f"{_paths(w)}/asset-transaction/{w.trade}"),
    "asset price": lambda w, api: api.put(
        f"{_paths(w)}/physical-asset/{w.gold}/update-price", {"latest_price_per_unit": 12}),
    "asset delete": lambda w, api: api.delete(f"{_paths(w)}/physical-asset/{w.empty_asset}"),
    "account update": lambda w, api: api.put(
        f"{_paths(w)}/account/{w.current}/update", {"opening_balance": 1200}),
}


def test_every_money_write_commits_once(full_world, db):
    w = full_world
    _history(w, db)
    counts = {}
    for name, call in WRITES.items():
        with commits() as seen:
            call(w, w.api)
        counts[name] = len(seen)
    assert counts == {name: 1 for name in WRITES}


def test_an_api_key_adds_one_commit_for_its_last_used_time(full_world, db):
    """verify_api_token commits on its own, so the token row is not locked for
    the whole request and a refused request still counts as a use."""
    w = full_world
    keyed = f.api_key_for(w.api)
    with commits() as seen:
        f.expense(keyed, w.uk, w.current, 5, w.groceries)
    assert len(seen) == 2


def test_reads_and_refusals_do_not_commit(full_world, db):
    w = full_world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, 20)
    with commits() as seen, db.unchanged():
        w.api.get(f"/ledger/transfer/{tid}")  # puts strings on loaded rows
        w.api.get(f"/ledger/{w.uk}/mutual-funds")
        w.api.get(f"/ledger/{w.uk}/accounts")
        f.expense(w.api, w.uk, w.current, 5, w.living, expect=400)
    assert seen == []


def test_a_switch_is_one_transaction(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    out, into = f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 4, 50, 5, 50)
    assert out["linked_transaction_id"] == into["mf_transaction_id"]
    assert into["linked_transaction_id"] == out["mf_transaction_id"]
    writers = db.all(
        "SELECT xmin::text AS x FROM mf_transactions WHERE linked_transaction_id IS NOT NULL "
        "UNION SELECT xmin::text FROM mutual_funds WHERE mutual_fund_id IN (%(a)s, %(b)s)",
        a=w.fund_a, b=w.fund_b,
    )
    assert len(writers) == 1


def test_the_nightly_nav_update_is_saved(mf_world, db):
    """The job runs outside a request, so nothing commits for it. Called at
    service level because the endpoint only starts a background task."""
    from app.schemas.mutual_funds_schema import NavFetchResult
    from app.services.auto_nav_update_service import _load_ledgers_and_funds, _process_ledger
    from app.database.connection import SessionLocal

    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    w.api.put(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", {"code": "TEST.L"})

    async def fetcher(codes):
        return [NavFetchResult(scheme_code=code, nav_value=Decimal("12.5"),
                               nav_date="15-01-2026", success=True) for code in codes]

    with SessionLocal() as session:
        spec = _load_ledgers_and_funds(session)[0]
    result = asyncio.run(_process_ledger(*spec, fetcher_override=fetcher))
    assert (result.updated, result.failed) == (1, 0)
    assert db.fund(w.fund_a)["latest_nav"] == Decimal("12.5")
    assert db.fund(w.fund_a)["current_value"] == Decimal("125")

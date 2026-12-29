"""``/dry-run/<path>``: what a write would do, without saving it (app/database/dry_run.py)."""

import pytest

from tests.support import factories as f
from tests.support.api import Api, detail
from tests.support.faults import commits, failing
from tests.test_one_commit import WRITES, _history

FIGURES = {
    "accounts": ("account_id", "balance", "net_balance"),
    "mutual_funds": ("mutual_fund_id", "total_units", "average_cost_per_unit",
                     "total_invested_cash", "total_realized_gain"),
    "physical_assets": ("physical_asset_id", "total_quantity", "average_cost_per_unit"),
}


class _Dry(Api):
    """The same caller, with ``/dry-run`` in front of every path."""

    def request(self, method, path, **kwargs):
        return super().request(method, f"/dry-run{path}", **kwargs)


def _dry(api):
    return _Dry(api.client, api.headers, username=api.username, user_id=api.user_id)


def _figures(db):
    return {
        table: {
            row[pk]: {name: float(row[name]) for name in names}
            for row in db.all(f"SELECT * FROM {table}")
        }
        for table, (pk, *names) in FIGURES.items()
    }


def _reported(answer):
    return {
        table: {
            row[pk]: {name: (row[name]["before"], row[name]["after"]) for name in names}
            for row in answer[table]
        }
        for table, (pk, *names) in FIGURES.items()
    }


def _changed(before, after):
    out = {}
    for table, (_, *names) in FIGURES.items():
        out[table] = {}
        for row_id in before[table].keys() | after[table].keys():
            was, now = (side[table].get(row_id, dict.fromkeys(names)) for side in (before, after))
            if was != now:
                out[table][row_id] = {name: (was[name], now[name]) for name in names}
    return out


def _lasting(value):
    """An answer without what differs between two runs: new ids and times."""
    if isinstance(value, dict):
        return {k: _lasting(v) for k, v in value.items()
                if not k.endswith(("_id", "_at", "_update"))}
    if isinstance(value, list):
        return [_lasting(v) for v in value]
    return value


@pytest.mark.parametrize("name", WRITES)
def test_a_dry_run_says_what_the_write_then_does(full_world, db, name):
    w = full_world
    _history(w, db)
    call = WRITES[name]
    with db.unchanged(), commits() as seen:
        # Some factories unpack the answer, so take it from the response.
        answers = []
        dry = _dry(w.api)
        request = dry.request
        dry.request = lambda *a, **k: answers.append(request(*a, **k)) or answers[-1]["result"]
        call(w, dry)
    assert seen == []
    before = _figures(db)
    written = call(w, w.api)
    [answer] = answers
    assert answer["dry_run"] is True
    assert _reported(answer) == _changed(before, _figures(db))
    assert _lasting(answer["result"]) == _lasting(written)


def test_the_answer_names_the_account(world, db):
    w = world
    f.expense(w.api, w.uk, w.current, 1, w.groceries)
    answer = _dry(w.api).post(
        f"/ledger/{w.uk}/transaction/expense",
        {"account_id": w.current, "type": "expense", "credit": 0, "debit": 5,
         "date": f.DAY, "category_id": w.groceries})
    [account] = answer["accounts"]
    row = db.one("SELECT * FROM accounts WHERE account_id = %(id)s", id=w.current)
    ledger = db.one("SELECT * FROM ledgers WHERE ledger_id = %(id)s", id=w.uk)
    assert (account["name"], account["ledger_id"], account["currency_symbol"]) == (
        row["name"], w.uk, ledger["currency_symbol"])
    assert account["balance"]["after"] == account["balance"]["before"] - 5
    assert answer["mutual_funds"] == answer["physical_assets"] == []


def test_a_new_account_has_no_figures_before(world, db):
    with db.unchanged():
        answer = _dry(world.api).post(
            f"/ledger/{world.uk}/account/create",
            {"name": "New", "type": "asset", "subtype": "cash", "opening_balance": 50})
    [account] = answer["accounts"]
    assert account["net_balance"] == {"before": None, "after": 50}


REFUSED = {
    "bad field": lambda w, api: f.expense(api, w.uk, w.current, 0, w.groceries, expect=422),
    "group category": lambda w, api: f.expense(api, w.uk, w.current, 5, w.living, expect=400),
    "no such row": lambda w, api: api.delete(f"/ledger/{w.uk}/transaction/999", expect=404),
    "same account": lambda w, api: api.post(
        f"/ledger/{w.uk}/transaction/transfer",
        f.transfer_body(w.current, w.current, 5), expect=422),
    "more units than held": lambda w, api: f.mf_sell(
        api, w.uk, w.fund_a, w.broker, 999, 10, expect=400),
    "fund in use": lambda w, api: api.delete(
        f"/ledger/{w.uk}/mutual-fund/{w.fund_a}", expect=400),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_dry_run_is_refused_like_the_write(full_world, db, name):
    w = full_world
    _history(w, db)
    with db.unchanged():
        dry = REFUSED[name](w, _dry(w.api))
        real = REFUSED[name](w, w.api)
    assert dry == real and detail(dry)


@pytest.mark.parametrize("deferred", [False, True])
def test_a_constraint_is_checked_too(world, db, deferred):
    """Even one that only fails at commit."""
    w = world
    with failing(db, "transactions", deferred=deferred), db.unchanged():
        f.expense(_dry(w.api), w.uk, w.current, 5, w.groceries, expect=409)


def test_a_dry_run_leaves_the_key_unused(world, db):
    w = world
    api = w.api.with_headers({**w.api.headers, "Idempotency-Key": "k1"})
    body = {"account_id": w.current, "type": "expense", "credit": 0, "debit": 5,
            "date": f.DAY, "category_id": w.groceries}
    path = f"/ledger/{w.uk}/transaction/expense"
    with db.unchanged():
        _dry(api).post(path, body)
    first = api.post(path, body, raw=True)
    assert "Idempotency-Replayed" not in first.headers
    assert db.count("transactions") == 1
    with db.unchanged():
        assert _dry(api).post(path, body)["dry_run"] is True  # not the stored answer


def test_requests_without_a_dry_run_are_refused(world, db):
    w = world
    dry = _dry(w.api)
    with db.unchanged(), commits() as seen:
        for answer in (
            dry.put("/user/me", {"full_name": "X"}, expect=400),
            dry.get(f"/ledger/{w.uk}/accounts", expect=400),
            dry.post(f"/ledger/{w.uk}/mutual-funds/bulk-fetch-nav",
                     {"scheme_codes": ["1"]}, expect=400),
        ):
            assert detail(answer) == "This request has no dry run. Nothing was changed."
        dry.post("/nowhere", {}, expect=404)
        dry.post(f"/dry-run/ledger/{w.uk}/transaction/expense", {}, expect=404)
    assert seen == []


def test_a_dry_run_needs_a_login(world, db):
    w = world
    with db.unchanged():
        f.expense(_dry(w.api.with_headers({})), w.uk, w.current, 5, w.groceries, expect=401)

"""GET /resolve: which record a name means (app/repositories/resolve_crud.py)."""

import pytest

from app.repositories.resolve_crud import _Entry, _find
from app.schemas.resolve_schema import Candidate, Kind
from tests.support import factories as f
from tests.support.api import detail

ACCOUNTS = [
    ("Barclays", "Venkat"), ("Barclays (Shoba)", "Shoba"), ("Charter (Shoba)", None),
    ("HSBC", "Venkat"), ("HSBC Regular Saver", None), ("IOB NRE (30300)", "Venkat"),
    ("Marks & Spencers", None), ("Sainsburys", None), ("Tesco", None),
    ("Tesco Credit Card", "Venkat"), ("Trading 212", None), ("Trading 212 (Shoba)", "Shoba"),
]
FUNDS = [
    ("Franklin FTSE Korea UCITS", "Shoba"), ("Franklin Templeton FTSE Korea", "Nisha"),
    ("Invesco FTSE All-World", "Shoba"), ("Invesco FTSE All-World", "Nisha"),
    ("Axis Large & Mid Cap", "Shoba"),
]


def find(records, text, kind=Kind.account):
    entries = [
        _Entry(Candidate(id=None if kind is Kind.store else i, name=name, owner=owner), owner or "")
        for i, (name, owner) in enumerate(records, start=1)
    ]
    how, found = _find(entries, kind, text)
    return how, [e.candidate.id or e.candidate.name for e in found]


@pytest.mark.parametrize("text, how, ids", [
    ("4", "id", [4]),
    ("30300", None, []),  # digits are only an id, never a part of a name
    ("hsbc", "name", [4]),  # although three names contain it
    ("  trading   212 ", "name", [11]),
    ("Sainsbury's", "name", [8]),
    ("marks and spencers", "name", [7]),
    ("credit card", "partial", [10]),
    ("Barclays Shoba", "name", [2]),
    ("shoba 212", "partial", [12]),
    ("trad", "partial", [11, 12]),
    ("Shoba", "partial", [2, 3, 12]),  # the names with it, not all her accounts
    ("Venkat", None, []),  # an owner alone is not a name
    ("Shoba HSBC", "similar", None),  # she has none: never his
    ("Sansburys", "similar", [8]),
    ("Barclys", "similar", [1, 2]),
    ("zzzz", None, []),
    ("()", None, []),
])
def test_finding_an_account(text, how, ids):
    found_by, found = find(ACCOUNTS, text)
    assert found_by == how
    if ids is not None:
        assert found == ids


@pytest.mark.parametrize("text, how, ids", [
    ("Franklin Korea", "partial", [1, 2]),
    ("franklin korea nisha", "partial", [2]),
    ("Invesco FTSE All-World", "name", [3, 4]),
    ("invesco all world shoba", "partial", [3]),
    ("axis large mid", "partial", [5]),
])
def test_finding_a_fund(text, how, ids):
    assert find(FUNDS, text, Kind.fund) == (how, ids)


@pytest.mark.parametrize("text, how, names", [
    ("TESCO", "name", ["Tesco"]),
    ("tesco", "name", ["tesco"]),  # this exact spelling exists
    ("Tesco Extra Rugby", "similar", ["Tesco", "tesco"]),
    ("212", None, []),
])
def test_finding_a_store_takes_the_most_used_spelling(text, how, names):
    stores = [("Tesco", None), ("tesco", None), ("Aldi", None)]
    assert find(stores, text, Kind.store) == (how, names)


def resolve(api, kind, q, expect=200, **params):
    return api.get("/resolve", params={"kind": kind, "q": q, **params}, expect=expect)


def test_every_kind(full_world):
    w = full_world
    f.expense(w.api, w.uk, w.current, "5.00", w.groceries, store="Tesco", location="Rugby",
              tags=[{"name": "trip:india"}])
    for kind, q, pk in (
        ("account", w.current, w.current), ("fund", w.fund_a, w.fund_a),
        ("category", "groc", w.groceries), ("store", "tesco", None), ("location", "rugby", None),
    ):
        body = resolve(w.api, kind, str(q), ledger_id=w.uk)
        assert body["match"]["id"] == pk and body["candidates"] == [body["match"]], kind
        assert body["total"] == 1
    category = resolve(w.api, "category", "Groceries")["match"]
    assert category["type"] == "expense" and category["is_group"] is False
    assert resolve(w.api, "store", "tesco", ledger_id=w.uk)["match"]["count"] == 1
    assert resolve(w.api, "tag", "#trip:india")["match"]["name"] == "trip:india"


def test_a_category_is_found_by_its_type_and_group(world):
    w = world
    away = f.category(w.api, "Away", "expense", is_group=True)["category_id"]
    f.category(w.api, "Gifts", "expense", parent=away)
    f.category(w.api, "Gifts In", "income")
    body = resolve(w.api, "category", "gifts away")
    assert body["match"]["name"] == "Gifts" and body["match"]["parent"] == "Away"
    assert resolve(w.api, "category", "gifts income")["match"]["name"] == "Gifts In"


def test_several_are_listed_and_similar_ones_are_only_suggested(world):
    w = world
    for i in range(25):
        f.account(w.api, w.uk, f"Pot {i:02}")
    body = resolve(w.api, "account", "pot", ledger_id=w.uk)
    assert body["match"] is None and body["found_by"] == "partial"
    assert len(body["candidates"]) == 20 and body["total"] == 25
    body = resolve(w.api, "category", "Grocceries")
    assert body["match"] is None and body["found_by"] == "similar"
    assert body["candidates"][0]["name"] == "Groceries"


def test_only_the_callers_own_records(world, client):
    w, bob = world, f.build_bob(client)
    f.expense(w.api, w.uk, w.current, "5.00", w.groceries, tags=[{"name": "secret"}])
    assert resolve(bob.api, "tag", "secret")["candidates"] == []
    assert resolve(bob.api, "category", str(w.groceries))["match"] is None
    resolve(bob.api, "account", "current", ledger_id=w.uk, expect=404)
    w.api.with_headers({}).get("/resolve", params={"kind": "tag", "q": "x"}, expect=401)


def test_bad_requests(world):
    w = world
    assert "ledger_id" in detail(resolve(w.api, "store", "x", expect=422))
    resolve(w.api, "person", "x", expect=422)
    resolve(w.api, "tag", "", expect=422)

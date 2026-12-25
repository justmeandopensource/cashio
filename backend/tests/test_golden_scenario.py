"""One long, hand-calculated history (tests/support/golden.py), built once
through the API. Every test here only reads.

If a change to the write code moves any balance or counter, one of these
comparisons names it.
"""

import pytest

from tests.support.api import D
from tests.support.golden import EXPECTED, build_golden
from tests.support.integrity import assert_integrity_clean

pytestmark = pytest.mark.shared_db


@pytest.fixture(scope="module")
def golden(client, db):
    db.reset()
    return build_golden(client)


@pytest.mark.parametrize("name", sorted(EXPECTED.accounts))
def test_account_balances(golden, db, name):
    balance, net_balance = EXPECTED.accounts[name]
    assert db.balances(getattr(golden.w, name)) == (balance, net_balance)


def test_account_api_reports_the_same_balances(golden):
    accounts = {a["name"]: a for a in golden.alice.get(f"/ledger/{golden.w.uk}/accounts")}
    assert D(accounts["Current"]["balance"]) == EXPECTED.accounts["current"][0]
    assert D(accounts["Current"]["net_balance"]) == EXPECTED.accounts["current"][1]
    assert D(accounts["Card"]["balance"]) == EXPECTED.accounts["card"][0]
    assert D(accounts["Broker cash"]["net_balance"]) == EXPECTED.accounts["broker"][1]


def test_transfer_get_splits_amount_and_fee(golden, db):
    api, w, ids = golden.alice, golden.w, golden.ids

    fee = api.get(f"/ledger/transfer/{ids.transfer_fee}")
    assert D(fee["transfer_amount"]) == D("100.00")
    assert D(fee["fee_amount"]) == D("2.50")
    assert fee["fee_category_id"] == w.bank_fees
    assert fee["fee_category_name"] == "Bank fees"
    assert D(fee["transfer_amount"]) + D(fee["fee_amount"]) == D(fee["source_transaction"]["debit"])
    assert D(fee["destination_transaction"]["credit"]) == D("100.00")

    plain = api.get(f"/ledger/transfer/{ids.transfer_plain}")
    assert D(plain["transfer_amount"]) == D("450.00")
    assert D(plain["fee_amount"]) == 0
    assert plain["fee_category_id"] is None and plain["fee_category_name"] is None

    cross = api.get(f"/ledger/transfer/{ids.transfer_cross}")
    assert (cross["source_ledger_id"], cross["destination_ledger_id"]) == (w.uk, w.india)
    assert D(cross["transfer_amount"]) == D("200.00")
    assert D(cross["fee_amount"]) == D("2.00")
    assert D(cross["source_transaction"]["debit"]) == D("202.00")
    assert D(cross["destination_transaction"]["credit"]) == D("21000.00")


def test_fund_counters(golden, db):
    for fund_id, expected in ((golden.w.fund_a, EXPECTED.fund_a), (golden.w.fund_b, EXPECTED.fund_b)):
        row = db.fund(fund_id)
        assert {key: row[key] for key in expected} == expected


def test_fund_rows_carry_basis_and_gain(golden, db):
    sell = db.mf_row(golden.ids.sell_a)
    assert (sell["total_amount"], sell["cost_basis_of_units_sold"], sell["realized_gain"]) == (
        D("385.00"), D("300.00"), D("90.00"))
    out, into = db.mf_row(golden.ids.switch_out), db.mf_row(golden.ids.switch_in)
    assert (out["cost_basis_of_units_sold"], out["realized_gain"]) == (D("400.00"), D("80.00"))
    assert into["cost_basis_of_units_sold"] == D("480.00")
    assert (out["linked_transaction_id"], into["linked_transaction_id"]) == (
        into["mf_transaction_id"], out["mf_transaction_id"])


def test_asset_counters(golden, db):
    row = db.asset(golden.w.gold)
    assert {key: row[key] for key in EXPECTED.gold} == EXPECTED.gold


def test_integrity_is_clean_on_both_ledgers(golden):
    uk = assert_integrity_clean(golden.alice, golden.w.uk)
    assert uk["summary"]["checked"] == EXPECTED.checked_uk
    assert uk["summary"]["truncated"] is False and uk["findings"] == []
    india = assert_integrity_clean(golden.alice, golden.w.india)
    assert india["summary"]["checked"] == EXPECTED.checked_india
    assert_integrity_clean(golden.bob.api, golden.bob.ledger)


def test_ledger_transaction_list_totals(golden):
    page = golden.alice.get(f"/ledger/{golden.w.uk}/transactions", params={"per_page": 50})
    assert page["total_transactions"] == 16 and len(page["transactions"]) == 16
    assert D(page["total_credit"]) == EXPECTED.uk_total_credit
    assert D(page["total_debit"]) == EXPECTED.uk_total_debit
    assert D(page["net_amount"]) == EXPECTED.uk_total_credit - EXPECTED.uk_total_debit
    # The same net, from the balances: assets up, the card's debt down.
    balances = EXPECTED.accounts
    assert D(page["net_amount"]) == (
        balances["current"][0] + balances["savings"][0] + balances["broker"][0] - balances["card"][0]
    )


def test_edited_and_moved_rows(golden, db):
    w, ids = golden.w, golden.ids
    groceries = db.transaction(ids.groceries)
    assert (groceries["debit"], groceries["store"], groceries["location"]) == (D("50.00"), "Tesco", "Rugby")
    assert db.tag_names(ids.groceries) == ["food"]
    assert db.transaction(ids.moved)["account_id"] == w.card
    assert [(s["category_id"], s["debit"]) for s in db.splits(ids.split)] == [
        (w.groceries, D("60.00")), (w.utilities, D("40.00"))]


def test_bob_sees_nothing_of_alices(golden):
    bob, w, ids = golden.bob.api, golden.w, golden.ids
    assert [l["ledger_id"] for l in bob.get("/ledger/list")] == [golden.bob.ledger]
    assert {c["name"] for c in bob.get("/category/list")} == {"Bob spending", "Bob pay"}
    for path in (
        f"/ledger/{w.uk}",
        f"/ledger/{w.uk}/accounts",
        f"/ledger/{w.uk}/transactions",
        f"/ledger/{w.uk}/transaction/{ids.salary}",
        f"/ledger/{w.uk}/account/{w.current}",
        f"/ledger/{w.uk}/mutual-funds",
        f"/ledger/{w.uk}/mf-transactions",
        f"/ledger/{w.uk}/physical-assets",
        f"/ledger/{w.uk}/integrity",
        f"/ledger/{w.uk}/net-worth",
        f"/ledger/transfer/{ids.transfer_plain}",
        # Alice's rows asked for through Bob's own ledger
        f"/ledger/{golden.bob.ledger}/transaction/{ids.salary}",
        f"/ledger/{golden.bob.ledger}/account/{w.current}",
        f"/ledger/{golden.bob.ledger}/mutual-fund/{w.fund_a}",
        f"/ledger/{golden.bob.ledger}/physical-assets/{w.gold}",
    ):
        bob.get(path, expect=404)
    assert bob.get("/search", params={"q": "Tesco"})["total_count"] == 0
    assert bob.get("/tags/search", params={"query": "o"}) == []


def test_reads_write_nothing(golden, db):
    api, w, ids = golden.alice, golden.w, golden.ids
    with db.unchanged():
        api.get("/ledger/list")
        api.get(f"/ledger/{w.uk}")
        api.get(f"/ledger/{w.uk}/accounts")
        api.get(f"/ledger/{w.uk}/account/{w.current}")
        api.get(f"/ledger/{w.uk}/account/{w.current}/transactions")
        api.get(f"/ledger/{w.uk}/account/{w.current}/summary")
        api.get(f"/ledger/{w.uk}/transactions")
        api.get(f"/ledger/{w.uk}/transaction/{ids.split}")
        api.get(f"/ledger/{w.uk}/transaction/{ids.split}/splits")
        api.get(f"/ledger/transfer/{ids.transfer_fee}")
        api.get(f"/ledger/{w.uk}/mutual-funds")
        api.get(f"/ledger/{w.uk}/mutual-fund/{w.fund_a}/transactions")
        api.get(f"/ledger/{w.uk}/mf-transactions")
        api.get(f"/ledger/{w.uk}/physical-assets")
        api.get(f"/ledger/{w.uk}/asset-transactions")
        api.get(f"/ledger/{w.uk}/net-worth")
        api.get(f"/ledger/{w.uk}/integrity")
        api.get("/category/list")
        api.get("/search", params={"q": "Tesco"})

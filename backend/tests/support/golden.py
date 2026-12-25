"""The golden dataset: one 20-step history covering every kind of write,
with every resulting number worked out by hand.

It is built once per module, entirely through the API, and the tests that use
it only read. If a refactor of the write code changes any stored balance or
counter, the comparison against EXPECTED says which one.

Step   Action                                                       Effect
 1     Income 3000.00 to A1 (Salary, tag work)                      A1 3000.00
 2     Expense 45.50 on A1 (Groceries, store, location, tag)        A1 2954.50
 3     Split expense 100.00 on A1 (Groceries 60 + Utilities 40)     A1 2854.50
 4     Expense 120.00 on A3 (Utilities)                             A3 120.00
 5     Refund: income 20.00 on A3 against Groceries                 A3 100.00
 6     Transfer A1 -> A2 500.00                                     A1 2354.50, A2 500.00
 7     Transfer A1 -> A3 100.00 + fee 1.50 (Bank fees)              A1 2253.00, A3 0.00
 8     Cross-ledger A1 -> B1: 200.00 -> 21000.00, fee 2.00          A1 2051.00, B1 21000.00
 9     PUT transfer 6: amount 450.00                                A1 2101.00, A2 450.00
10     PUT transfer 7: amount 100.00, fee 2.50                      A1 2100.00
11     Expense 10.00 created and deleted; transfer A2 -> A1 50.00
       created and deleted                                          no change
12     PUT expense 2 to 50.00; new expense 30.00 on A1 moved to A3  A1 2095.50, A3 30.00
13     MF buy F1: 100 units for 1000.00 from A4                     A4 -1000.00
14     MF buy F2: 50 units for 1000.00 + charges 5.00               A4 -2005.00
15     MF sell F1: 30 units for 390.00, charges 5.00
       (cost basis 300.00, gain 90.00)                              A4 -1620.00
16     Switch F1 -> F2: 40 units / 480.00 -> 20 units / 480.00
       (cost basis 400.00, gain 80.00)                              no cash
17     MF buy F1 10 units for 110.00, then deleted                  no change
18     Asset buy 10 g at 60.00 from A1                              A1 1495.50
19     Asset sell 4 g at 65.00 into A1                              A1 1755.50
20     Asset buy 1 g at 70.00, then deleted                         no change

A1 Current (asset, opening 1000), A2 Savings (asset), A3 Card (liability),
A4 Broker cash (asset, opening 5000) are in the UK ledger L1; B1 is in the
India ledger L2. Bob has his own ledger, account and category.
"""

from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

from fastapi.testclient import TestClient

from tests.support import factories as f
from tests.support.api import Api

D = Decimal

EXPECTED = SimpleNamespace(
    # account key -> (balance, net_balance)
    accounts={
        "current": (D("1755.50"), D("2755.50")),
        "savings": (D("450.00"), D("450.00")),
        "card": (D("30.00"), D("30.00")),
        "broker": (D("-1620.00"), D("3380.00")),
        "inr": (D("21000.00"), D("21000.00")),
    },
    fund_a={
        "total_units": D("30.000"),
        "average_cost_per_unit": D("10.0000"),
        "total_invested_cash": D("300.0000"),
        "external_cash_invested": D("700.0000"),
        "total_realized_gain": D("170.0000"),
    },
    fund_b={
        "total_units": D("70.000"),
        "average_cost_per_unit": D("21.1429"),
        "total_invested_cash": D("1480.0000"),
        "external_cash_invested": D("1000.0000"),
        "total_realized_gain": D("0.0000"),
    },
    gold={
        "total_quantity": D("6"),
        "average_cost_per_unit": D("60.00"),
        "latest_price_per_unit": D("65.00"),
        "current_value": D("390.00"),
    },
    checked_uk={
        "accounts": 4,
        "transactions": 16,
        "split_parents": 5,
        "transfers": 3,
        "mf_transactions": 5,
        "mutual_funds": 2,
        "asset_transactions": 2,
        "physical_assets": 1,
    },
    checked_india={
        "accounts": 1,
        "transactions": 1,
        "split_parents": 0,
        "transfers": 1,
        "mf_transactions": 0,
        "mutual_funds": 0,
        "asset_transactions": 0,
        "physical_assets": 0,
    },
    # GET /ledger/{uk}/transactions totals over the 16 rows
    uk_total_credit=D("4215.00"),
    uk_total_debit=D("3659.50"),
)


@dataclass
class Golden:
    alice: Api
    bob: SimpleNamespace
    w: SimpleNamespace  # ids: uk, india, current, savings, card, broker, inr, categories, funds, gold
    ids: SimpleNamespace  # rows worth looking at again


def build_golden(client: TestClient) -> Golden:
    w = f.add_gold(f.add_funds(f.add_india(f.build_world(client))))
    bob = f.build_bob(client)
    api, uk = w.api, w.uk
    ids = SimpleNamespace()

    # 1-5: income, expenses, a split, a liability account, a refund
    ids.salary = f.income(api, uk, w.current, "3000.00", w.salary,
                          date="2026-01-05T09:00:00", tags=[{"name": "work"}])["transaction_id"]
    ids.groceries = f.expense(api, uk, w.current, "45.50", w.groceries,
                              date="2026-01-06T12:00:00", store="Tesco", location="Rugby",
                              tags=[{"name": "food"}])["transaction_id"]
    ids.split = f.split_expense(api, uk, w.current, [(w.groceries, "60.00"), (w.utilities, "40.00")],
                                date="2026-01-07T12:00:00")["transaction_id"]
    ids.card_expense = f.expense(api, uk, w.card, "120.00", w.utilities,
                                 date="2026-01-08T12:00:00")["transaction_id"]
    ids.refund = f.income(api, uk, w.card, "20.00", w.groceries,
                          date="2026-01-09T12:00:00", notes="refund")["transaction_id"]

    # 6-8: transfers (plain, with a fee to a liability account, cross-ledger with a fee)
    ids.transfer_plain = f.transfer(api, uk, w.current, w.savings, "500.00", date="2026-01-10T12:00:00")
    ids.transfer_fee = f.transfer(api, uk, w.current, w.card, "100.00", fee="1.50",
                                  fee_category=w.bank_fees, date="2026-01-11T12:00:00")
    ids.transfer_cross = f.transfer(api, uk, w.current, w.inr, "200.00", destination_amount="21000.00",
                                    fee="2.00", fee_category=w.bank_fees, date="2026-01-12T12:00:00")

    # 9-10: transfer edits
    api.put(f"/ledger/{uk}/transfer/{ids.transfer_plain}",
            f.transfer_body(w.current, w.savings, "450.00", date="2026-01-10T12:00:00"))
    api.put(f"/ledger/{uk}/transfer/{ids.transfer_fee}",
            f.transfer_body(w.current, w.card, "100.00", fee="2.50", fee_category=w.bank_fees,
                            date="2026-01-11T12:00:00"))

    # 11: create and delete
    doomed = f.expense(api, uk, w.current, "10.00", w.groceries, date="2026-01-13T12:00:00")
    api.delete(f"/ledger/{uk}/transaction/{doomed['transaction_id']}")
    doomed_transfer = f.transfer(api, uk, w.savings, w.current, "50.00", date="2026-01-13T12:00:00")
    leg = api.get(f"/ledger/transfer/{doomed_transfer}")["source_transaction"]["transaction_id"]
    api.delete(f"/ledger/{uk}/transaction/{leg}")

    # 12: edits
    api.put(f"/ledger/{uk}/transaction/{ids.groceries}", {"debit": 50.00})
    ids.moved = f.expense(api, uk, w.current, "30.00", w.utilities,
                          date="2026-01-14T12:00:00")["transaction_id"]
    api.put(f"/ledger/{uk}/transaction/{ids.moved}", {"account_id": w.card})

    # 13-17: mutual funds
    ids.buy_a = f.mf_buy(api, uk, w.fund_a, w.broker, 100, "1000.00",
                         date="2026-01-15T12:00:00")["mf_transaction_id"]
    ids.buy_b = f.mf_buy(api, uk, w.fund_b, w.broker, 50, "1000.00", charges="5.00",
                         category_id=w.charges, date="2026-01-16T12:00:00")["mf_transaction_id"]
    ids.sell_a = f.mf_sell(api, uk, w.fund_a, w.broker, 30, "390.00", charges="5.00",
                           category_id=w.charges, date="2026-01-17T12:00:00")["mf_transaction_id"]
    switch = f.mf_switch(api, uk, w.fund_a, w.fund_b, 40, "480.00", 20, "480.00",
                         date="2026-01-18T12:00:00")
    ids.switch_out, ids.switch_in = (row["mf_transaction_id"] for row in switch)
    doomed_buy = f.mf_buy(api, uk, w.fund_a, w.broker, 10, "110.00", date="2026-01-19T12:00:00")
    api.delete(f"/ledger/{uk}/mf-transaction/{doomed_buy['mf_transaction_id']}")

    # 18-20: physical assets
    ids.gold_buy = f.asset_buy(api, uk, w.gold, w.current, 10, "60.00",
                               date="2026-01-20T12:00:00")["asset_transaction_id"]
    ids.gold_sell = f.asset_sell(api, uk, w.gold, w.current, 4, "65.00",
                                 date="2026-01-21T12:00:00")["asset_transaction_id"]
    doomed_gold = f.asset_buy(api, uk, w.gold, w.current, 1, "70.00", date="2026-01-22T12:00:00")
    api.delete(f"/ledger/{uk}/asset-transaction/{doomed_gold['asset_transaction_id']}")

    return Golden(alice=api, bob=bob, w=w, ids=ids)

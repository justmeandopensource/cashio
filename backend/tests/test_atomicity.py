"""A write that fails partway leaves nothing behind.

Each test plants a trigger that makes one of the request's later row writes
fail, and checks that no table changed.
"""

import pytest

from tests.support import factories as f
from tests.support.faults import failing


def _refused(db, call, table, on="INSERT", when=None, deferred=False):
    with failing(db, table, on, when, deferred), db.unchanged():
        call()


# -- transfers and plain transactions ---------------------------------------


def _transfer(w, **extra):
    w.api.post(
        f"/ledger/{w.uk}/transaction/transfer",
        f.transfer_body(w.current, w.savings, 100, **extra),
        expect=409,
    )


def test_transfer_create_second_leg_fails(world, db):
    _refused(db, lambda: _transfer(world), "transactions",
             when="NEW.transfer_type = 'destination'")


def test_transfer_create_fee_splits_fail(world, db):
    _refused(db, lambda: _transfer(world, fee=2, fee_category=world.bank_fees),
             "transaction_splits")


def test_transfer_update_fails(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, 100)
    body = f.transfer_body(w.current, w.card, 60, tags=["new tag"])
    _refused(db, lambda: w.api.put(f"/ledger/{w.uk}/transfer/{tid}", body, expect=409),
             "accounts", "UPDATE", f"NEW.account_id = {w.card}")


def test_transfer_delete_fails(world, db):
    w = world
    tid = f.transfer(w.api, w.uk, w.current, w.savings, 100)
    leg = db.transfer_legs(tid)[0]["transaction_id"]
    _refused(db, lambda: w.api.delete(f"/ledger/{w.uk}/transaction/{leg}", expect=409),
             "accounts", "UPDATE", f"NEW.account_id = {w.savings}")


def test_expense_with_tags_fails(world, db):
    w = world
    _refused(db, lambda: f.expense(w.api, w.uk, w.current, 10, w.groceries,
                                   tags=[{"name": "weekly"}], expect=409),
             "transaction_tags")


def test_transaction_update_fails(world, db):
    w = world
    row = f.expense(w.api, w.uk, w.current, 10, w.groceries)
    path = f"/ledger/{w.uk}/transaction/{row['transaction_id']}"
    _refused(db, lambda: w.api.put(path, {"account_id": w.savings, "debit": 12}, expect=409),
             "accounts", "UPDATE", f"NEW.account_id = {w.savings}")


# -- mutual funds --------------------------------------------------------------


def test_mf_buy_record_fails(mf_world, db):
    w = mf_world
    _refused(db, lambda: f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100, expect=409),
             "mf_transactions")


def test_mf_buy_charges_fail(mf_world, db):
    w = mf_world
    _refused(db, lambda: f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100, charges=2,
                                  category_id=w.charges, expect=409),
             "transaction_splits")


def test_mf_sell_fund_update_fails(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    _refused(db, lambda: f.mf_sell(w.api, w.uk, w.fund_a, w.broker, 4, 50, expect=409),
             "mutual_funds", "UPDATE")


def test_mf_switch_second_side_fails(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    _refused(db, lambda: f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 4, 50, 5, 50, expect=409),
             "mf_transactions", when="NEW.transaction_type = 'switch_in'")


def test_mf_switch_link_fails(mf_world, db):
    w = mf_world
    f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    _refused(db, lambda: f.mf_switch(w.api, w.uk, w.fund_a, w.fund_b, 4, 50, 5, 50, expect=409),
             "mf_transactions", "UPDATE")


def test_mf_delete_fails(mf_world, db):
    w = mf_world
    row = f.mf_buy(w.api, w.uk, w.fund_a, w.broker, 10, 100)
    path = f"/ledger/{w.uk}/mf-transaction/{row['mf_transaction_id']}"
    _refused(db, lambda: w.api.delete(path, expect=409), "accounts", "UPDATE")


def test_bulk_nav_fails(mf_world, db):
    w = mf_world
    body = {"updates": [
        {"mutual_fund_id": fund, "latest_nav": 12, "nav_date": "15-01-2026"}
        for fund in (w.fund_a, w.fund_b)
    ]}
    _refused(db, lambda: w.api.put(f"/ledger/{w.uk}/mutual-funds/bulk-update-nav", body, expect=409),
             "mutual_funds", "UPDATE", f"NEW.mutual_fund_id = {w.fund_b}")


# -- physical assets -------------------------------------------------------------


def test_asset_buy_record_fails(asset_world, db):
    w = asset_world
    _refused(db, lambda: f.asset_buy(w.api, w.uk, w.gold, w.current, 2, 50, expect=409),
             "asset_transactions")


def test_asset_sell_counters_fail(asset_world, db):
    w = asset_world
    f.asset_buy(w.api, w.uk, w.gold, w.current, 2, 50)
    _refused(db, lambda: f.asset_sell(w.api, w.uk, w.gold, w.current, 1, 60, expect=409),
             "physical_assets", "UPDATE")


def test_asset_delete_fails(asset_world, db):
    w = asset_world
    row = f.asset_buy(w.api, w.uk, w.gold, w.current, 2, 50)
    path = f"/ledger/{w.uk}/asset-transaction/{row['asset_transaction_id']}"
    _refused(db, lambda: w.api.delete(path, expect=409), "accounts", "UPDATE")


# -- simple records and logins ------------------------------------------------------


def test_ledger_create_fails_with_the_default_ledger(client, db):
    api = f.create_user(client, "alice")
    _refused(db, lambda: f.ledger(api, "UK", expect=409), "users", "UPDATE")
    # The next attempt is not "already exists", and does set the default.
    ledger_id = f.ledger(api, "UK")["ledger_id"]
    assert db.scalar("SELECT default_ledger_id FROM users") == ledger_id


def test_password_change_fails_when_sessions_cannot_be_revoked(world, client, db):
    login = {"username": "alice", "password": f.PASSWORD}
    assert client.post("/user/login", data=login).status_code == 200
    body = {"current_password": f.PASSWORD, "new_password": "a-new-passphrase"}
    _refused(db, lambda: world.api.put("/user/change-password", body, expect=409),
             "refresh_tokens", "DELETE")


def test_a_refused_duplicate_leaves_nothing_behind(mf_world, db):
    """The unique constraint fails at the flush, inside the request's transaction."""
    w = mf_world
    with db.unchanged():
        f.amc(w.api, w.uk, "Vanguard", expect=400)


# -- when the commit happens --------------------------------------------------------


def test_a_failed_commit_is_never_reported_as_success(world, db):
    """The commit runs before the response is sent. A FastAPI upgrade that
    moved it after the send would answer 200 here."""
    w = world
    _refused(db, lambda: f.expense(w.api, w.uk, w.current, 10, w.groceries, expect=409),
             "transactions", deferred=True)


def test_a_response_that_cannot_be_built_writes_nothing(world, db, monkeypatch):
    import fastapi.routing

    async def broken(**kwargs):
        raise RuntimeError("cannot build the response")

    monkeypatch.setattr(fastapi.routing, "serialize_response", broken)
    w = world
    with db.unchanged(), pytest.raises(RuntimeError, match="cannot build the response"):
        f.expense(w.api, w.uk, w.current, 10, w.groceries, expect=None)

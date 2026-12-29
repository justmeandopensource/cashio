"""Row locks for writes that change balances, units or quantities.

A balance is changed by reading it, adding to it and writing it back. Two
requests doing that at the same time would lose one of the changes, so every
such write first locks the rows it will change and reads them again.

Rules:
- Take every lock before the first write and before reading any value the
  write depends on. The helpers reload the rows they lock.
- Lock order, everywhere: mf_transactions, asset_transactions, transactions,
  accounts, mutual_funds, physical_assets; ascending id within a table. Two
  requests then never wait for each other. Going back in the order raises.
- A record that is about to be edited or deleted is locked too. If it is
  missing from the result, another request deleted it first: answer 404.
- Code that changes a counter calls ``require_locked`` on the row.

Locks are held until the request's transaction ends (``unit_of_work``).
"""

from collections.abc import Iterable
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.orm import Session, object_session

from app.models.model import (
    Account,
    AssetTransaction,
    MfTransaction,
    MutualFund,
    PhysicalAsset,
    Transaction,
)

_ORDER = (MfTransaction, AssetTransaction, Transaction, Account, MutualFund, PhysicalAsset)
_RANK = {model: rank for rank, model in enumerate(_ORDER)}
_INFO_KEY = "cashio_row_locks"


class _Held:
    """What the session's current transaction has locked."""

    def __init__(self, transaction: Any) -> None:
        self.transaction = transaction
        self.rows: dict[tuple[type, int], bool] = {}  # (model, id) -> locked for delete
        self.rank = -1


class Locked(NamedTuple):
    accounts: dict[int, Account]
    funds: dict[int, MutualFund]
    assets: dict[int, PhysicalAsset]


def _held(db: Session) -> _Held:
    held = db.info.get(_INFO_KEY)
    current = db.get_transaction()
    if held is None or current is None or held.transaction is not current:
        if current is None:
            current = db.begin()
        held = db.info[_INFO_KEY] = _Held(current)
    return held


def _primary_key(model: type):
    return model.__mapper__.primary_key[0]  # type: ignore[attr-defined]


def _lock(db: Session, model: type, ids: Iterable[int | None], for_delete: bool) -> dict[int, Any]:
    wanted = sorted({int(i) for i in ids if i is not None})
    if not wanted:
        return {}
    held = _held(db)
    # Not locked yet, or locked for an edit and now wanted for a delete.
    new = [
        i for i in wanted
        if (model, i) not in held.rows or (for_delete and not held.rows[(model, i)])
    ]
    if new:
        if _RANK[model] <= held.rank:
            raise RuntimeError(
                f"{model.__name__} {new} must be locked before or together with the rows "
                "already locked by this request (see app/repositories/locks.py)"
            )
        if db.new or db.dirty or db.deleted:
            raise RuntimeError("Take every lock before the first write: there are unsaved changes")
        pk = _primary_key(model)
        # FOR NO KEY UPDATE is what a balance UPDATE takes anyway; it does not
        # block other requests' foreign-key checks on the row.
        rows = (
            db.query(model)
            .filter(pk.in_(new))
            .order_by(pk)
            .populate_existing()
            .with_for_update(key_share=not for_delete)
            .all()
        )
        held.rank = _RANK[model]
        for row in rows:
            held.rows[(model, getattr(row, pk.key))] = for_delete
    found = {i: db.get(model, i) for i in wanted if (model, i) in held.rows}
    return {i: row for i, row in found.items() if row is not None}


def lock_counters(
    db: Session,
    *,
    account_ids: Iterable[int | None] = (),
    fund_ids: Iterable[int | None] = (),
    asset_ids: Iterable[int | None] = (),
    for_delete: bool = False,
) -> Locked:
    """Lock and reload the rows whose balance, units or quantity will change.

    Ids that do not exist are missing from the result. Name every row of the
    operation in one call; asking again for rows already locked is free.
    """
    return Locked(
        accounts=_lock(db, Account, account_ids, for_delete),
        funds=_lock(db, MutualFund, fund_ids, for_delete),
        assets=_lock(db, PhysicalAsset, asset_ids, for_delete),
    )


def lock_transactions(
    db: Session, transaction_ids: Iterable[int | None], *, for_delete: bool = False
) -> dict[int, Transaction]:
    return _lock(db, Transaction, transaction_ids, for_delete)


def lock_transfer_legs(
    db: Session, transfer_id: UUID | str, *, for_delete: bool = False
) -> list[Transaction]:
    """Both legs of a transfer, locked and reloaded, lowest id first."""
    ids = [
        row.transaction_id
        for row in db.query(Transaction.transaction_id).filter(Transaction.transfer_id == transfer_id)
    ]
    return list(lock_transactions(db, ids, for_delete=for_delete).values())


def lock_mf_transactions(
    db: Session, mf_transaction_ids: Iterable[int | None], *, for_delete: bool = False
) -> dict[int, MfTransaction]:
    return _lock(db, MfTransaction, mf_transaction_ids, for_delete)


def lock_asset_transactions(
    db: Session, asset_transaction_ids: Iterable[int | None], *, for_delete: bool = False
) -> dict[int, AssetTransaction]:
    return _lock(db, AssetTransaction, asset_transaction_ids, for_delete)


def require_locked(row: Account | MutualFund | PhysicalAsset) -> None:
    """Raise unless this request holds the row's lock. A programming error,
    never a user's: it means a write path forgot ``lock_counters``."""
    db = object_session(row)
    model = type(row)
    if db is not None:
        held = db.info.get(_INFO_KEY)
        key = (model, getattr(row, _primary_key(model).key))
        if held is not None and held.transaction is db.get_transaction() and key in held.rows:
            return
    raise RuntimeError(f"{model.__name__} changed without its row lock (lock_counters)")

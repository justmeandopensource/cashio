from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import List, Optional
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, contains_eager, joinedload

from app.models.model import (Account, AssetTransaction, Category, Ledger,
                              MfTransaction, Tag, Transaction,
                              TransactionSplit, TransactionTag)
from app.database.unit_of_work import flush_and_expire
from app.repositories.locks import (lock_counters, lock_transactions,
                                    lock_transfer_legs, require_locked)
from app.schemas.transaction_schema import (TransactionCreate,
                                            TransactionSplitResponse,
                                            TransactionUpdate, TransferCreate,
                                            TransferUpdate)


def get_transactions_for_account_id(
    db: Session, account_id: int, offset: Optional[int] = 0, limit: Optional[int] = 50
):
    # Window function to get total count in the same query
    total_count = func.count(Transaction.transaction_id).over().label("total_count")

    rows = (
        db.query(Transaction, total_count)
        .options(joinedload(Transaction.category), joinedload(Transaction.tags))
        .filter(Transaction.account_id == account_id)
        .order_by(Transaction.date.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    if not rows:
        return [], 0

    transactions = [row[0] for row in rows]
    total = rows[0][1]

    # Batch-detect cross-ledger transfers
    transfer_ids = [
        t.transfer_id for t in transactions if t.is_transfer and t.transfer_id
    ]
    cross_ledger_transfer_ids: set = set()
    if transfer_ids:
        # Get both sides of each transfer with their account's ledger_id
        transfer_rows = (
            db.query(
                Transaction.transfer_id,
                Account.ledger_id,
            )
            .join(Account, Transaction.account_id == Account.account_id)
            .filter(Transaction.transfer_id.in_(transfer_ids))
            .all()
        )
        ledgers_by_transfer: dict = {}
        for row in transfer_rows:
            ledgers_by_transfer.setdefault(row.transfer_id, set()).add(row.ledger_id)
        cross_ledger_transfer_ids = {
            tid for tid, ledger_ids in ledgers_by_transfer.items() if len(ledger_ids) > 1
        }

    # Format the response to include category name
    formatted_transactions = []
    for transaction in transactions:
        formatted_transaction = {
            "transaction_id": transaction.transaction_id,
            "account_id": transaction.account_id,
            "category_id": transaction.category_id,
            "category_name": (
                transaction.category.name if transaction.category else None
            ),  # Include category name
            "credit": transaction.credit,
            "debit": transaction.debit,
            "date": transaction.date,
            "notes": transaction.notes,
            "store": transaction.store,
            "location": transaction.location,
            "is_split": transaction.is_split,
            "is_transfer": transaction.is_transfer,
            "is_cross_ledger_transfer": transaction.transfer_id in cross_ledger_transfer_ids,
            "is_asset_transaction": transaction.is_asset_transaction,
            "is_mf_transaction": transaction.is_mf_transaction,
            "transfer_id": (
                str(transaction.transfer_id) if transaction.transfer_id else None
            ),
            "transfer_type": transaction.transfer_type,
            "created_at": transaction.created_at,
            "tags": [
                {"tag_id": tag.tag_id, "user_id": tag.user_id, "name": tag.name}
                for tag in transaction.tags
            ],
        }
        formatted_transactions.append(formatted_transaction)

    return formatted_transactions, total


TRANSACTION_NOT_IN_LEDGER = "Transaction not found in this ledger"


def _query_transaction_in_ledger(
    db: Session, transaction_id: int, ledger_id: int, user_id: int
):
    return (
        db.query(Transaction)
        .join(Account, Transaction.account_id == Account.account_id)
        .join(Ledger, Account.ledger_id == Ledger.ledger_id)
        .filter(
            Transaction.transaction_id == transaction_id,
            Account.ledger_id == ledger_id,
            Ledger.user_id == user_id,
        )
    )


def get_transaction_in_ledger(
    db: Session, transaction_id: int, ledger_id: int, user_id: int
) -> Transaction:
    """The transaction if its account is in this ledger and the ledger is the
    user's, else 404.

    Missing, other-ledger and other-user rows get the same answer, so an id
    from elsewhere reveals nothing.
    """
    transaction = _query_transaction_in_ledger(
        db, transaction_id, ledger_id, user_id
    ).first()
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=TRANSACTION_NOT_IN_LEDGER
        )
    return transaction


def get_transaction_by_id(
    db: Session, transaction_id: int, ledger_id: int, user_id: int
):
    """The transaction with category and tags loaded, or None when it is not
    in this ledger of this user."""
    return (
        _query_transaction_in_ledger(db, transaction_id, ledger_id, user_id)
        .options(joinedload(Transaction.category), joinedload(Transaction.tags))
        .first()
    )


def _mf_transaction_id_for_leg(db: Session, transaction_id: int) -> Optional[int]:
    row = (
        db.query(MfTransaction.mf_transaction_id)
        .filter(
            (MfTransaction.financial_transaction_id == transaction_id)
            | (MfTransaction.linked_charge_transaction_id == transaction_id)
        )
        .first()
    )
    return row[0] if row else None


def _asset_transaction_id_for_leg(db: Session, transaction_id: int) -> Optional[int]:
    row = (
        db.query(AssetTransaction.asset_transaction_id)
        .filter(AssetTransaction.financial_transaction_id == transaction_id)
        .first()
    )
    return row[0] if row else None


def _refuse_fund_or_asset_leg(
    db: Session, transaction: Transaction, ledger_id: int, action: str
) -> None:
    """400 for a mutual-fund or physical-asset leg: its amount, account and
    date mirror the fund or asset record, which only its own endpoints keep
    in step."""
    tid = transaction.transaction_id
    if transaction.is_mf_transaction:
        mf_id = _mf_transaction_id_for_leg(db, tid)
        target = (
            f"/ledger/{ledger_id}/mf-transaction/{mf_id}"
            if mf_id is not None
            else f"/ledger/{ledger_id}/mf-transaction/{{mf_transaction_id}}"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Transaction {tid} belongs to a mutual fund transaction and "
                f"cannot be {action} on its own. Use PATCH {target} for notes, "
                f"or DELETE {target} and enter it again. Nothing was changed."
            ),
        )
    if transaction.is_asset_transaction:
        asset_id = _asset_transaction_id_for_leg(db, tid)
        target = (
            f"/ledger/{ledger_id}/asset-transaction/{asset_id}"
            if asset_id is not None
            else f"/ledger/{ledger_id}/asset-transaction/{{asset_transaction_id}}"
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Transaction {tid} belongs to a physical asset transaction and "
                f"cannot be {action} on its own. Use PATCH {target} for notes, "
                f"or DELETE {target} and enter it again. Nothing was changed."
            ),
        )


def _refuse_linked_leg(db: Session, transaction: Transaction, ledger_id: int) -> None:
    """400 for any leg the generic update must not touch: transfer, mutual
    fund or physical asset. Editing one leg alone leaves its partner rows
    (the other leg, fee splits, fund or asset record) out of step."""
    if transaction.is_transfer or transaction.transfer_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Transaction {transaction.transaction_id} is one leg of a "
                "transfer and cannot be edited on its own. Use PUT "
                f"/ledger/{ledger_id}/transfer/{transaction.transfer_id} so both "
                "legs change together. Nothing was changed."
            ),
        )
    _refuse_fund_or_asset_leg(db, transaction, ledger_id, "edited")


def create_income_or_expense(
    db: Session, transaction: TransactionCreate, ledger: Ledger
) -> Transaction:
    """Create a plain income or expense row in an account of this ledger.

    The link flags (transfer, physical asset) are refused: only the transfer
    and asset endpoints may set them, because they create the partner rows
    that go with them. The caller has already checked that the ledger is the
    user's, so an account in it is the user's too. Every non-null category id
    (row and splits) must be one of the user's non-group categories. All
    checks run before any write.
    """
    lid = ledger.ledger_id
    if (
        transaction.is_transfer
        or transaction.transfer_id is not None
        or transaction.transfer_type is not None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "is_transfer, transfer_id and transfer_type cannot be set on an "
                "income or expense transaction; they are set by transfers. Use "
                f"POST /ledger/{lid}/transaction/transfer. Nothing was changed."
            ),
        )
    if transaction.is_asset_transaction:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "is_asset_transaction cannot be set on an income or expense "
                "transaction; it is set by physical asset buy and sell. Use POST "
                f"/ledger/{lid}/asset-transaction/buy or /sell. Nothing was changed."
            ),
        )
    in_ledger = (
        db.query(Account.account_id)
        .filter(
            Account.account_id == transaction.account_id,
            Account.ledger_id == lid,
        )
        .first()
    )
    if in_ledger is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"account_id {transaction.account_id} is not an account in this "
                "ledger. Nothing was changed."
            ),
        )
    _check_create_final_state(transaction)
    _refuse_bad_categories(
        db,
        ledger.user_id,
        [transaction.category_id, *(s.category_id for s in transaction.splits or [])],
    )
    return create_transaction(db, transaction)


_CENT = Decimal("0.01")


def _money(value) -> Decimal:
    """Quantise an amount to the 2 decimals the Numeric(15, 2) columns hold."""
    return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)


def _get_or_create_tag(db: Session, user_id: int, name: str) -> int:
    """The id of the user's tag with this name, created if missing.

    Two requests may add the same new tag at once: the second waits for the
    first to commit and then uses its row.
    """
    created = db.execute(
        insert(Tag)
        .values(user_id=user_id, name=name)
        .on_conflict_do_nothing(index_elements=[Tag.user_id, Tag.name])
        .returning(Tag.tag_id)
    ).scalar()
    if created is not None:
        return created
    return db.execute(select(Tag.tag_id).where(Tag.user_id == user_id, Tag.name == name)).scalar_one()


def _set_tags(db: Session, user_id: int, transaction_ids: list[int], tags) -> None:
    """Replace the tags of these transactions with ``tags`` (a repeated name counts once)."""
    db.query(TransactionTag).filter(TransactionTag.transaction_id.in_(transaction_ids)).delete()
    # Sorted, so two requests that add the same new tags do not deadlock
    for name in sorted({tag.name for tag in tags}):
        tag_id = _get_or_create_tag(db, user_id, name)
        db.add_all(TransactionTag(transaction_id=tid, tag_id=tag_id) for tid in transaction_ids)


def book_on_account(
    account: Account, credit: Decimal, debit: Decimal, reverse: bool = False
) -> None:
    """Move an account's balance by one cash row, or take that row back out.

    An asset account's balance is what you have (a credit raises it); a
    liability account's is what you owe (a debit raises it). The caller holds
    the account's lock (``lock_counters``).
    """
    require_locked(account)
    change = credit - debit
    if account.type == "liability":  # type: ignore[reportGeneralTypeIssues]
        change = -change
    if reverse:
        change = -change
    account.balance += change  # type: ignore
    account.net_balance = account.opening_balance + account.balance  # type: ignore
    account.updated_at = datetime.now()  # type: ignore


SPLITS_ON_UNSPLIT = (
    "splits were sent but the transaction is not split; send is_split=true with them"
)


def _refuse_bad_categories(db: Session, user_id: int, category_ids) -> None:
    """400 unless every non-null id is one of the user's categories and not a group.

    Missing and other-user ids get the same message. There is deliberately no
    income/expense type rule: a refund is booked as income against the
    expense category, and the insights net it against that category's spend.
    Writes nothing.
    """
    ids = {cid for cid in category_ids if cid is not None}
    if not ids:
        return
    is_group = dict(
        db.query(Category.category_id, Category.is_group)
        .filter(Category.category_id.in_(ids), Category.user_id == user_id)
        .all()
    )
    unknown = sorted(ids - is_group.keys())
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"category_id {', '.join(map(str, unknown))} is not one of your "
                "categories. Nothing was changed."
            ),
        )
    groups = sorted(cid for cid, grp in is_group.items() if grp)
    if groups:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"category_id {', '.join(map(str, groups))} is a group category; "
                "use one of its sub-categories. Nothing was changed."
            ),
        )


def _refuse_bad_amounts(credit: Decimal, debit: Decimal) -> None:
    """400 unless exactly one side is > 0 (both already rounded)."""
    if not ((credit > 0 and debit == 0) or (debit > 0 and credit == 0)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Exactly one of credit and debit must be greater than 0 "
                f"(credit {credit}, debit {debit})"
            ),
        )


def _refuse_bad_split_sums(
    credit: Decimal, debit: Decimal, count: int, split_credit, split_debit
) -> None:
    """400 unless a split parent has splits whose sums equal it on both sides.

    Balances use the parent amount while reports use the splits, so the two
    must agree to the cent.
    """
    if count == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A split transaction needs at least one split",
        )
    split_credit, split_debit = _money(split_credit), _money(split_debit)
    if split_credit != credit or split_debit != debit:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Splits (credit {split_credit}, debit {split_debit}) "
                f"do not add up to the transaction (credit {credit}, debit {debit})"
            ),
        )


def _check_create_final_state(transaction: TransactionCreate) -> None:
    """The update rule, applied to a new income or expense row. Writes nothing.

    Amounts are compared as they will be stored (2 decimals): exactly one of
    credit/debit > 0; a split row needs splits adding up to it on both sides;
    splits on a non-split row are refused rather than dropped.
    """
    credit = _money(transaction.credit or 0)
    debit = _money(transaction.debit or 0)
    _refuse_bad_amounts(credit, debit)
    splits = transaction.splits or []
    if not transaction.is_split:
        if splits:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=SPLITS_ON_UNSPLIT
            )
        return
    _refuse_bad_split_sums(
        credit,
        debit,
        len(splits),
        sum((_money(s.credit or 0) for s in splits), Decimal("0.00")),
        sum((_money(s.debit or 0) for s in splits), Decimal("0.00")),
    )


def create_transaction(db: Session, transaction: TransactionCreate):
    """Low-level insert used by income/expense, transfers and asset trades.

    Writes the link flags as given; API callers must go through
    create_income_or_expense (or the transfer/asset code), never here.
    """
    # Locked here for a plain row; transfers and asset trades already hold it.
    account = lock_counters(db, account_ids=[transaction.account_id]).accounts.get(
        transaction.account_id
    )
    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Account not found"
        )
    # Round once, up front, so the stored row, its splits and the balance
    # change all use the same 2-decimal amount.
    credit = _money(transaction.credit or 0)
    debit = _money(transaction.debit or 0)

    # Validate splits up-front before any DB writes. (A transfer with a fee
    # passes is_split=True with no splits and adds its split rows itself.)
    if transaction.is_split and transaction.splits:
        _refuse_bad_split_sums(
            credit,
            debit,
            len(transaction.splits),
            sum((_money(s.credit or 0) for s in transaction.splits), Decimal("0.00")),
            sum((_money(s.debit or 0) for s in transaction.splits), Decimal("0.00")),
        )

    # Reuse the ledger's existing spelling of store/location rather than
    # creating case/whitespace variants of them.
    store = canonicalize_label(db, account.ledger_id, Transaction.store, transaction.store)
    location = canonicalize_label(
        db, account.ledger_id, Transaction.location, transaction.location
    )

    # Create the main transaction
    db_transaction = Transaction(
        account_id=transaction.account_id,
        category_id=transaction.category_id,
        credit=credit,
        debit=debit,
        date=transaction.date,
        notes=transaction.notes,
        store=store,
        location=location,
        is_split=transaction.is_split,
        is_transfer=transaction.is_transfer,
        is_asset_transaction=transaction.is_asset_transaction,
        transfer_id=transaction.transfer_id,
        transfer_type=transaction.transfer_type,
        created_at=datetime.now(),
    )
    db.add(db_transaction)
    db.flush()

    # Update account balance based on account type
    if "asset" in account.type:
        if "income" in transaction.type:
            account.balance += credit  # type: ignore
        elif "expense" in transaction.type:
            account.balance -= debit  # type: ignore
    elif "liability" in account.type:
        if "income" in transaction.type:
            account.balance -= credit  # type: ignore
        elif "expense" in transaction.type:
            account.balance += debit  # type: ignore

    account.net_balance = account.opening_balance + account.balance  # type: ignore
    account.updated_at = datetime.now()  # type: ignore

    # Create splits
    if transaction.is_split and transaction.splits:
        for split in transaction.splits:
            split_credit = _money(split.credit or 0)
            split_debit = _money(split.debit or 0)
            db_split = TransactionSplit(
                transaction_id=db_transaction.transaction_id,
                category_id=split.category_id,
                credit=split_credit,
                debit=split_debit,
                notes=split.notes,
            )
            db.add(db_split)

    # Create/link tags
    if transaction.tags:
        _set_tags(db, account.ledger.user_id, [db_transaction.transaction_id], transaction.tags)

    flush_and_expire(db)

    return db_transaction


def get_transfer_fee_parts(db: Session, source_tx: Transaction) -> dict:
    """Split a transfer's source leg into the bare transfer amount and its fee.

    A transfer with a fee is stored as a split source leg: a "Transfer amount"
    split with no category and a "Transfer fee" split with the fee category.
    The fee is the sum of the splits that carry a category; the transfer
    amount is the remainder, so transfer_amount + fee_amount == debit.
    """
    debit = Decimal(str(source_tx.debit))
    parts = {
        "transfer_amount": debit,
        "fee_amount": Decimal("0.00"),
        "fee_category_id": None,
        "fee_category_name": None,
    }
    if not source_tx.is_split:
        return parts
    fee_splits = (
        db.query(TransactionSplit)
        .options(joinedload(TransactionSplit.category))
        .filter(
            TransactionSplit.transaction_id == source_tx.transaction_id,
            TransactionSplit.category_id.isnot(None),
        )
        .order_by(TransactionSplit.split_id)
        .all()
    )
    fee = sum((Decimal(str(s.debit)) for s in fee_splits), Decimal("0.00"))
    if fee <= 0:
        return parts
    first = fee_splits[0]
    return {
        "transfer_amount": debit - fee,
        "fee_amount": fee,
        "fee_category_id": first.category_id,
        "fee_category_name": first.category.name if first.category else None,
    }


def _validate_fee_category(db: Session, category_id: int, user_id: int) -> None:
    category = db.query(Category).filter(Category.category_id == category_id).first()
    if (
        not category
        or category.user_id != user_id
        or category.type != "expense"
        or category.is_group
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="fee_category_id must be one of your expense categories (not a group)",
        )


def create_transfer_transaction(db: Session, transfer: TransferCreate, user_id: int):
    # Fetch source and destination accounts
    source_account = (
        db.query(Account)
        .filter(Account.account_id == transfer.source_account_id)
        .first()
    )
    destination_account = (
        db.query(Account)
        .filter(Account.account_id == transfer.destination_account_id)
        .first()
    )

    # Ensure the source and destination accounts exist
    if not source_account or not destination_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source or destination account not found",
        )

    # Ensure they are not the same accounts
    if source_account == destination_account:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transferring to same account not allowed",
        )

    # Ensure accounts belong to the users
    if (
        source_account.ledger.user_id != user_id
        or destination_account.ledger.user_id != user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Source or destination account does not belong to the user",
        )

    # Check if the accounts are in the same ledger
    if source_account.ledger_id == destination_account.ledger_id:  # type: ignore
        # Same ledger, same currency
        if transfer.destination_amount is not None:
            raise ValueError(
                "Destination amount should not be provided for same ledger transfers"
            )
        destination_amount = transfer.source_amount
    else:
        # Different ledgers, different currencies
        if transfer.destination_amount is None:
            raise ValueError(
                "Destination amount is required for cross-ledger transfers"
            )
        destination_amount = transfer.destination_amount

    source_amount = _money(transfer.source_amount)
    destination_amount = _money(destination_amount)

    # Ensure amounts are non-zero
    if source_amount <= 0 or destination_amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transfer amount is not valid",
        )

    # Generate a unique transfer_id
    transfer_id = uuid4()

    fee_amount = _money(transfer.fee_amount or 0)
    total_source_debit = source_amount + fee_amount
    has_fee = fee_amount > 0

    if has_fee and not transfer.fee_category_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="fee_category_id is required when fee_amount is provided",
        )
    if has_fee:
        _validate_fee_category(db, transfer.fee_category_id, user_id)  # type: ignore[arg-type]

    lock_counters(
        db, account_ids=[transfer.source_account_id, transfer.destination_account_id]
    )

    # Create expense transaction on source account
    transferOut = TransactionCreate(
        account_id=transfer.source_account_id,
        category_id=None,
        type="expense",
        credit=0.00,
        debit=total_source_debit,
        date=transfer.date,
        notes=transfer.notes,
        is_split=has_fee,
        is_transfer=True,
        transfer_id=str(transfer_id),
        transfer_type="source",
        tags=transfer.tags,
    )
    source_tx = create_transaction(db=db, transaction=transferOut)

    if has_fee:
        db.add(TransactionSplit(
            transaction_id=source_tx.transaction_id,
            category_id=None,
            debit=source_amount,
            credit=Decimal("0.00"),
            notes="Transfer amount",
        ))
        db.add(TransactionSplit(
            transaction_id=source_tx.transaction_id,
            category_id=transfer.fee_category_id,
            debit=fee_amount,
            credit=Decimal("0.00"),
            notes="Transfer fee",
        ))
        db.flush()

    # Create income transaction on destination account
    transferIn = TransactionCreate(
        account_id=transfer.destination_account_id,
        category_id=None,
        type="income",
        credit=destination_amount,
        debit=0.00,
        date=transfer.date,
        notes=transfer.notes,
        is_split=False,
        is_transfer=True,
        transfer_id=str(transfer_id),
        transfer_type="destination",
        tags=transfer.tags,
    )
    destination_tx = create_transaction(db=db, transaction=transferIn)

    return {
        "message": "Transfer completed successfully",
        "transfer_id": str(transfer_id),
        "source_transaction_id": source_tx.transaction_id,
        "destination_transaction_id": destination_tx.transaction_id,
    }


def get_split_transactions(
    db: Session, transaction_id: int
) -> List[TransactionSplitResponse]:
    # Fetch the splits for the transaction and join with the Category table to get the category name
    splits = (
        db.query(
            TransactionSplit.split_id,
            TransactionSplit.transaction_id,
            TransactionSplit.category_id,
            Category.name.label("category_name"),  # Include category name
            TransactionSplit.credit,
            TransactionSplit.debit,
            TransactionSplit.notes,
        )
        .join(
            Category, TransactionSplit.category_id == Category.category_id, isouter=True
        )
        .filter(TransactionSplit.transaction_id == transaction_id)
        .all()
    )

    if not splits:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No splits found for the given transaction ID",
        )

    # Format the response using the TransactionSplitResponse schema
    formatted_splits = []
    for split in splits:
        formatted_splits.append(
            {
                "split_id": split.split_id,
                "transaction_id": split.transaction_id,
                "category_id": split.category_id,
                "category_name": split.category_name,
                "credit": split.credit,
                "debit": split.debit,
                "notes": split.notes,
            }
        )

    return formatted_splits


def get_transfer_transactions(db: Session, transfer_id: str):
    # Fetch both transactions (source and destination) for the given transfer_id
    transactions = (
        db.query(Transaction).filter(Transaction.transfer_id == transfer_id).all()
    )

    if not transactions or len(transactions) != 2:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transfer transactions not found or incomplete",
        )

    # Identify source and destination transactions
    source_transaction = next(
        (t for t in transactions if t.transfer_type == "source"), None  # type: ignore[reportGeneralTypeIssues]
    )
    destination_transaction = next(
        (t for t in transactions if t.transfer_type == "destination"), None  # type: ignore
    )

    if not source_transaction or not destination_transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source or destination transaction not found",
        )

    # Fetch account and ledger details for the source transaction
    source_account = (
        db.query(Account)
        .filter(Account.account_id == source_transaction.account_id)
        .first()
    )
    source_ledger = (
        db.query(Ledger).filter(Ledger.ledger_id == source_account.ledger_id).first()  # type: ignore[reportOptionalMemberAccess]
    )

    # Fetch account and ledger details for the destination transaction
    destination_account = (
        db.query(Account)
        .filter(Account.account_id == destination_transaction.account_id)
        .first()
    )
    destination_ledger = (
        db.query(Ledger)
        .filter(Ledger.ledger_id == destination_account.ledger_id)  # type: ignore[reportOptionalMemberAccess]  # type: ignore[reportOptionalMemberAccess]
        .first()  # type: ignore[reportOptionalMemberAccess]
    )

    if (
        not source_account
        or not destination_account
        or not source_ledger
        or not destination_ledger
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account or ledger details not found",
        )

    source_transaction.transfer_id = str(source_transaction.transfer_id)  # type: ignore
    destination_transaction.transfer_id = str(destination_transaction.transfer_id)  # type: ignore

    return {
        "source_transaction": source_transaction,
        "destination_transaction": destination_transaction,
        "source_account_name": source_account.name,
        "destination_account_name": destination_account.name,
        "source_ledger_name": source_ledger.name,
        "destination_ledger_name": destination_ledger.name,
        "source_ledger_id": source_ledger.ledger_id,
        "destination_ledger_id": destination_ledger.ledger_id,
        **get_transfer_fee_parts(db, source_transaction),
    }


def update_transfer_transaction(
    db: Session, transfer_id: str, transfer_update: TransferUpdate, user_id: int
):
    # Fetch both transactions by transfer_id
    transactions = (
        db.query(Transaction)
        .filter(Transaction.transfer_id == transfer_id)
        .all()
    )
    if not transactions or len(transactions) != 2:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transfer transactions not found or incomplete",
        )

    source_tx = next(
        (t for t in transactions if t.transfer_type == "source"), None
    )
    destination_tx = next(
        (t for t in transactions if t.transfer_type == "destination"), None
    )
    if not source_tx or not destination_tx:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source or destination transaction not found",
        )

    # The transfer being edited must be the caller's (the checks below only
    # cover the new accounts).
    for tx in (source_tx, destination_tx):
        account = db.query(Account).filter(Account.account_id == tx.account_id).first()
        if not account or account.ledger.user_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Transfer transactions not found or incomplete",
            )

    # Fetch and validate new accounts
    new_source_account = (
        db.query(Account)
        .filter(Account.account_id == transfer_update.source_account_id)
        .first()
    )
    new_destination_account = (
        db.query(Account)
        .filter(Account.account_id == transfer_update.destination_account_id)
        .first()
    )

    if not new_source_account or not new_destination_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Source or destination account not found",
        )

    if new_source_account == new_destination_account:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transferring to same account not allowed",
        )

    if (
        new_source_account.ledger.user_id != user_id
        or new_destination_account.ledger.user_id != user_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Source or destination account does not belong to the user",
        )

    # Lock both legs, then the accounts they are on now and will move to.
    if len(lock_transfer_legs(db, transfer_id)) != 2:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transfer transactions not found or incomplete",
        )
    lock_counters(
        db,
        account_ids=[
            source_tx.account_id,
            destination_tx.account_id,
            transfer_update.source_account_id,
            transfer_update.destination_account_id,
        ],
    )

    existing = get_transfer_fee_parts(db, source_tx)

    # A transfer with a fee can only be updated by a request that states the
    # fee. Clients that predate the fee fields send source_amount = amount +
    # fee and no fee_amount; accepting that would drop the fee and over-credit
    # the destination, so it is refused instead.
    if existing["fee_amount"] > 0 and "fee_amount" not in transfer_update.model_fields_set:
        amount, fee = existing["transfer_amount"], existing["fee_amount"]
        cat = existing["fee_category_id"]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This transfer has a fee: amount {amount} + fee {fee} (category {cat}) "
                f"= {source_tx.debit} debited. The request did not state fee_amount, so "
                f"nothing was changed. To keep the fee send source_amount={amount} "
                f"(excluding the fee) with fee_amount={fee} and fee_category_id={cat}; "
                "to remove it send fee_amount=0."
            ),
        )

    source_amount = _money(transfer_update.source_amount)
    fee_amount = _money(transfer_update.fee_amount or 0)
    has_fee = fee_amount > 0

    # Determine destination amount
    if new_source_account.ledger_id == new_destination_account.ledger_id:
        destination_amount = source_amount
    else:
        if transfer_update.destination_amount is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Destination amount is required for cross-ledger transfers",
            )
        destination_amount = _money(transfer_update.destination_amount)

    if source_amount <= 0 or destination_amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transfer amount is not valid",
        )

    if has_fee and not transfer_update.fee_category_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="fee_category_id is required when fee_amount is provided",
        )
    if has_fee and transfer_update.fee_category_id != existing["fee_category_id"]:
        _validate_fee_category(db, transfer_update.fee_category_id, user_id)  # type: ignore[arg-type]

    total_source_debit = source_amount + fee_amount

    # Reverse balances on old transactions
    update_account_balance(db, source_tx, reverse=True)
    update_account_balance(db, destination_tx, reverse=True)

    # Update source transaction
    source_tx.account_id = transfer_update.source_account_id
    source_tx.debit = total_source_debit
    source_tx.credit = Decimal("0.00")
    source_tx.date = transfer_update.date
    source_tx.notes = transfer_update.notes
    source_tx.is_split = has_fee

    # Update destination transaction
    destination_tx.account_id = transfer_update.destination_account_id
    destination_tx.credit = destination_amount
    destination_tx.debit = Decimal("0.00")
    destination_tx.date = transfer_update.date
    destination_tx.notes = transfer_update.notes

    # Handle splits on source transaction
    db.query(TransactionSplit).filter(
        TransactionSplit.transaction_id == source_tx.transaction_id
    ).delete()

    if has_fee:
        db.add(TransactionSplit(
            transaction_id=source_tx.transaction_id,
            category_id=None,
            debit=source_amount,
            credit=Decimal("0.00"),
            notes="Transfer amount",
        ))
        db.add(TransactionSplit(
            transaction_id=source_tx.transaction_id,
            category_id=transfer_update.fee_category_id,
            debit=fee_amount,
            credit=Decimal("0.00"),
            notes="Transfer fee",
        ))

    # Handle tags on both transactions
    if transfer_update.tags is not None:
        _set_tags(
            db,
            user_id,
            [source_tx.transaction_id, destination_tx.transaction_id],
            transfer_update.tags,
        )

    # Apply new balances
    update_account_balance(db, source_tx)
    update_account_balance(db, destination_tx)

    db.flush()

    return {"message": "Transfer updated successfully"}


def delete_transaction(
    db: Session, transaction_id: int, user_id: int, ledger_id: int
):
    transaction = get_transaction_in_ledger(db, transaction_id, ledger_id, user_id)
    # Fund and asset legs used to fail on the foreign key with an opaque 409.
    if not transaction.is_transfer:
        _refuse_fund_or_asset_leg(db, transaction, ledger_id, "deleted")

    # If it's a transfer transaction, fetch the associated transaction
    if transaction.is_transfer is True:
        transfer_transactions = lock_transfer_legs(
            db, transaction.transfer_id, for_delete=True
        )
        if not transfer_transactions:  # another request deleted it first
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=TRANSACTION_NOT_IN_LEDGER
            )
        if len(transfer_transactions) != 2:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid transfer transaction",
            )

        lock_counters(db, account_ids=[t.account_id for t in transfer_transactions])

        # Delete both transactions
        for trans in transfer_transactions:
            # Update account balance
            update_account_balance(db, trans, reverse=True)
            db.delete(trans)
    else:
        if not lock_transactions(db, [transaction_id], for_delete=True):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=TRANSACTION_NOT_IN_LEDGER
            )
        lock_counters(db, account_ids=[transaction.account_id])
        # Update account balance
        update_account_balance(db, transaction, reverse=True)
        db.delete(transaction)

    db.flush()

    return {"message": "Transaction deleted successfully"}


def update_account_balance(
    db: Session, transaction: Transaction, reverse: bool = False
):
    account = (
        db.query(Account).filter(Account.account_id == transaction.account_id).first()
    )
    if not account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Account not found"
        )
    require_locked(account)

    # Determine the transaction type based on credit and debit values
    # type: ignore
    # type: ignore
    if transaction.credit > 0 and transaction.debit == 0:  # type: ignore[reportGeneralTypeIssues]
        # This is an income transaction
        if "asset" in account.type:
            if reverse:
                account.balance -= transaction.credit  # type: ignore
            else:
                account.balance += transaction.credit  # type: ignore
        elif "liability" in account.type:
            if reverse:
                account.balance += transaction.credit  # type: ignore
            else:
                account.balance -= transaction.credit  # type: ignore
    # type: ignore
    # type: ignore
    # type: ignore
    # type: ignore
    elif transaction.debit > 0 and transaction.credit == 0:  # type: ignore[reportGeneralTypeIssues]
        # This is an expense transaction
        if "asset" in account.type:
            if reverse:
                account.balance += transaction.debit  # type: ignore
            else:
                account.balance -= transaction.debit  # type: ignore
        elif "liability" in account.type:
            if reverse:
                account.balance -= transaction.debit  # type: ignore
            else:
                account.balance += transaction.debit  # type: ignore
    else:
        # Handle cases where both credit and debit are non-zero (if applicable)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid transaction: both credit and debit are non-zero",
        )

    account.net_balance = account.opening_balance + account.balance  # type: ignore
    account.updated_at = datetime.now()  # type: ignore


def get_transaction_notes_suggestions(
    db: Session, ledger_id: int, search_text: str, limit: int = 5
) -> List[str]:
    suggestions = (
        db.query(Transaction.notes)
        .filter(Transaction.notes.ilike(f"%{search_text}%"))
        .filter(
            Transaction.account_id.in_(
                db.query(Account.account_id).filter(Account.ledger_id == ledger_id)
            )
        )
        .order_by(Transaction.date.desc())
        .limit(limit)
        .all()
    )

    return [suggestion[0] for suggestion in suggestions]


def get_transaction_store_suggestions(
    db: Session, ledger_id: int, search_text: str, limit: int = 5
) -> List[str]:
    # One row per distinct value (most recently used first); without the
    # grouping the newest N rows are often N copies of the same value.
    suggestions = (
        db.query(Transaction.store)
        .filter(Transaction.store.ilike(f"%{search_text}%"))
        .filter(
            Transaction.account_id.in_(
                db.query(Account.account_id).filter(Account.ledger_id == ledger_id)
            )
        )
        .group_by(Transaction.store)
        .order_by(func.max(Transaction.date).desc())
        .limit(limit)
        .all()
    )

    return [suggestion[0] for suggestion in suggestions]


def get_transaction_location_suggestions(
    db: Session, ledger_id: int, search_text: str, limit: int = 5
) -> List[str]:
    # One row per distinct value (most recently used first); without the
    # grouping the newest N rows are often N copies of the same value.
    suggestions = (
        db.query(Transaction.location)
        .filter(Transaction.location.ilike(f"%{search_text}%"))
        .filter(
            Transaction.account_id.in_(
                db.query(Account.account_id).filter(Account.ledger_id == ledger_id)
            )
        )
        .group_by(Transaction.location)
        .order_by(func.max(Transaction.date).desc())
        .limit(limit)
        .all()
    )

    return [suggestion[0] for suggestion in suggestions]

def _clean_label(value: Optional[str]) -> Optional[str]:
    """Trim and collapse internal whitespace; empty becomes None."""
    if value is None:
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def get_distinct_label_usage(
    db: Session,
    ledger_id: int,
    column,
    search_text: Optional[str] = None,
    limit: Optional[int] = None,
):
    """Distinct values of a free-text transaction column (store/location).

    Grouped by the raw value, so spelling variants that differ only in case
    come back as separate rows. Most-used first, then most recently used.
    """
    query = (
        db.query(column, func.count().label("count"), func.max(Transaction.date).label("last_used"))
        .filter(column.isnot(None), column != "")
        .filter(
            Transaction.account_id.in_(
                db.query(Account.account_id).filter(Account.ledger_id == ledger_id)
            )
        )
    )
    if search_text:
        query = query.filter(column.ilike(f"%{search_text}%"))
    query = query.group_by(column).order_by(
        func.count().desc(), func.max(Transaction.date).desc(), column
    )
    if limit:
        query = query.limit(limit)
    return [
        {"name": name, "count": count, "last_used": last_used}
        for name, count, last_used in query.all()
    ]


def get_distinct_stores(db: Session, ledger_id: int, search_text: Optional[str] = None,
                        limit: Optional[int] = None):
    return get_distinct_label_usage(db, ledger_id, Transaction.store, search_text, limit)


def get_distinct_locations(db: Session, ledger_id: int, search_text: Optional[str] = None,
                           limit: Optional[int] = None):
    return get_distinct_label_usage(db, ledger_id, Transaction.location, search_text, limit)


def canonicalize_label(db: Session, ledger_id: int, column, value: Optional[str]) -> Optional[str]:
    """Reuse the existing spelling of a store/location instead of creating a variant.

    Whitespace is normalised, then the value is matched case-insensitively
    against what the ledger already holds; the most-used existing spelling wins.
    With no match the cleaned value is returned unchanged (a genuinely new label).
    """
    cleaned = _clean_label(value)
    if cleaned is None:
        return None
    existing = (
        db.query(column, func.count().label("count"), func.max(Transaction.date).label("last_used"))
        .filter(func.lower(func.trim(column)) == cleaned.lower())
        .filter(
            Transaction.account_id.in_(
                db.query(Account.account_id).filter(Account.ledger_id == ledger_id)
            )
        )
        .group_by(column)
        .order_by(func.count().desc(), func.max(Transaction.date).desc())
        .first()
    )
    return existing[0] if existing else cleaned


def get_transactions_for_ledger_id(
    db: Session,
    ledger_id: int,
    account_id: Optional[int] = None,
    offset: Optional[int] = 0,
    limit: Optional[int] = 50,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    category_id: Optional[int] = None,
    tags: Optional[List[str]] = None,
    tags_match: Optional[str] = "any",
    search_text: Optional[str] = None,
    transaction_type: Optional[str] = None,
    store: Optional[str] = None,
    location: Optional[str] = None,
    include_splits: bool = False,
):
    query = (
        db.query(Transaction)
        .join(Account, Transaction.account_id == Account.account_id)
        .filter(Account.ledger_id == ledger_id)
        .options(
            contains_eager(Transaction.account),
            joinedload(Transaction.category),
            joinedload(Transaction.tags),
        )
    )

    if from_date:
        query = query.filter(Transaction.date >= from_date)
    if to_date:
        query = query.filter(Transaction.date <= to_date)
    if category_id:
        split_with_category = (
            db.query(TransactionSplit.transaction_id)
            .filter(TransactionSplit.category_id == category_id)
            .subquery()
        )
        query = query.filter(
            (Transaction.category_id == category_id) |
            Transaction.transaction_id.in_(split_with_category)
        )
    if tags:
        if tags_match == "all":
            for tag in tags:
                query = query.filter(Transaction.tags.any(Tag.name == tag))
        else:
            query = query.filter(Transaction.tags.any(Tag.name.in_(tags)))
    if search_text:
        query = query.outerjoin(TransactionSplit, Transaction.transaction_id == TransactionSplit.transaction_id)
        query = query.filter(
            (Transaction.notes.ilike(f"%{search_text}%")) |
            (TransactionSplit.notes.ilike(f"%{search_text}%"))
        )
        query = query.group_by(Transaction.transaction_id, Account.account_id)
    if transaction_type:
        if transaction_type == "income":
            query = query.filter(Transaction.credit > 0, Transaction.is_transfer == False)
        elif transaction_type == "expense":
            query = query.filter(Transaction.debit > 0, Transaction.is_transfer == False)
        elif transaction_type == "transfer":
            query = query.filter(Transaction.is_transfer == True)
    if account_id:  # Add this filter
        query = query.filter(Transaction.account_id == account_id)
    if store:
        query = query.filter(Transaction.store.ilike(f"%{store}%"))
    if location:
        query = query.filter(Transaction.location.ilike(f"%{location}%"))

    transactions = query.order_by(Transaction.date.desc(), Transaction.transaction_id.desc()).offset(offset).limit(limit).all()

    # When filtering by category, find split-matched transactions and attach the matching split
    split_by_tx: dict = {}
    if category_id:
        split_matched_tx_ids = [
            t.transaction_id for t in transactions
            if t.category_id != category_id
        ]
        if split_matched_tx_ids:
            matching_splits = (
                db.query(
                    TransactionSplit.transaction_id,
                    TransactionSplit.split_id,
                    TransactionSplit.category_id,
                    TransactionSplit.debit,
                    TransactionSplit.credit,
                    TransactionSplit.notes,
                    Category.name.label("category_name"),
                )
                .join(Category, TransactionSplit.category_id == Category.category_id)
                .filter(
                    TransactionSplit.transaction_id.in_(split_matched_tx_ids),
                    TransactionSplit.category_id == category_id,
                )
                .all()
            )
            # Aggregate matching splits per transaction (multiple splits may share the same category)
            splits_by_tx_raw: dict = {}
            for row in matching_splits:
                tx_id = row.transaction_id
                if tx_id not in splits_by_tx_raw:
                    splits_by_tx_raw[tx_id] = {
                        "split_id": row.split_id,
                        "category_id": row.category_id,
                        "category_name": row.category_name,
                        "debit": float(row.debit),
                        "credit": float(row.credit),
                        "notes": row.notes,
                    }
                else:
                    splits_by_tx_raw[tx_id]["debit"] += float(row.debit)
                    splits_by_tx_raw[tx_id]["credit"] += float(row.credit)
                    splits_by_tx_raw[tx_id]["notes"] = None
            split_by_tx = splits_by_tx_raw

    # Batch-fetch the splits of split transactions
    split_tx_ids = [t.transaction_id for t in transactions if t.is_split]
    splits_by_id: dict = {}
    split_categories_by_tx: dict = {}
    if split_tx_ids:
        for split, category_name in (
            db.query(TransactionSplit, Category.name)
            .outerjoin(Category, TransactionSplit.category_id == Category.category_id)
            .filter(TransactionSplit.transaction_id.in_(split_tx_ids))
            .order_by(TransactionSplit.split_id)
        ):
            names = split_categories_by_tx.setdefault(split.transaction_id, [])
            if category_name and category_name not in names:
                names.append(category_name)
            splits_by_id.setdefault(split.transaction_id, []).append({
                "split_id": split.split_id,
                "transaction_id": split.transaction_id,
                "category_id": split.category_id,
                "category_name": category_name,
                "credit": split.credit,
                "debit": split.debit,
                "notes": split.notes,
            })

    # Batch-detect cross-ledger transfers and collect paired account names
    transfer_ids = [
        t.transfer_id for t in transactions if t.is_transfer and t.transfer_id
    ]
    cross_ledger_transfer_ids: set = set()
    transfer_accounts: dict = {}
    if transfer_ids:
        transfer_rows = (
            db.query(
                Transaction.transfer_id,
                Transaction.transfer_type,
                Account.ledger_id,
                Account.name.label("account_name"),
            )
            .join(Account, Transaction.account_id == Account.account_id)
            .filter(Transaction.transfer_id.in_(transfer_ids))
            .all()
        )
        ledgers_by_transfer: dict = {}
        for row in transfer_rows:
            ledgers_by_transfer.setdefault(row.transfer_id, set()).add(row.ledger_id)
            transfer_accounts.setdefault(row.transfer_id, {})
            if row.transfer_type == "source":
                transfer_accounts[row.transfer_id]["source"] = row.account_name
            elif row.transfer_type == "destination":
                transfer_accounts[row.transfer_id]["destination"] = row.account_name
        cross_ledger_transfer_ids = {
            tid for tid, ledger_ids in ledgers_by_transfer.items() if len(ledger_ids) > 1
        }

    formatted_transactions = []
    for transaction in transactions:
        matched_split = split_by_tx.get(transaction.transaction_id)
        formatted_transaction = {
            "transaction_id": transaction.transaction_id,
            "account_id": transaction.account_id,
            "account_name": transaction.account.name,  # Include account name
            "category_id": transaction.category_id,
            "category_name": transaction.category.name if transaction.category else None,
            "credit": transaction.credit,
            "debit": transaction.debit,
            "date": transaction.date,
            "notes": transaction.notes,
            "store": transaction.store,
            "location": transaction.location,
            "is_split": transaction.is_split,
            "is_transfer": transaction.is_transfer,
            "is_cross_ledger_transfer": transaction.transfer_id in cross_ledger_transfer_ids,
            "is_asset_transaction": transaction.is_asset_transaction,
            "is_mf_transaction": transaction.is_mf_transaction,
            "transfer_id": (
                str(transaction.transfer_id) if transaction.transfer_id else None
            ),
            "transfer_type": transaction.transfer_type,
            "created_at": transaction.created_at,
            "tags": [
                {"tag_id": tag.tag_id, "user_id": tag.user_id, "name": tag.name}
                for tag in transaction.tags
            ],
            "filter_matched_split": matched_split,
            "split_category_names": split_categories_by_tx.get(transaction.transaction_id),
            "splits": splits_by_id.get(transaction.transaction_id) if include_splits else None,
            "transfer_source_account_name": transfer_accounts.get(
                transaction.transfer_id, {}
            ).get("source") if transaction.is_transfer else None,
            "transfer_destination_account_name": transfer_accounts.get(
                transaction.transfer_id, {}
            ).get("destination") if transaction.is_transfer else None,
        }
        formatted_transactions.append(formatted_transaction)

    return formatted_transactions


def get_transactions_count_for_ledger_id(
    db: Session,
    ledger_id: int,
    account_id: Optional[int] = None,  # Add this parameter
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    category_id: Optional[int] = None,
    tags: Optional[List[str]] = None,
    tags_match: Optional[str] = "any",
    search_text: Optional[str] = None,
    transaction_type: Optional[str] = None,
    store: Optional[str] = None,
    location: Optional[str] = None,
):
    query = (
        db.query(Transaction)
        .join(Account, Transaction.account_id == Account.account_id)
        .filter(Account.ledger_id == ledger_id)
    )

    if from_date:
        query = query.filter(Transaction.date >= from_date)
    if to_date:
        query = query.filter(Transaction.date <= to_date)
    if category_id:
        split_with_category = (
            db.query(TransactionSplit.transaction_id)
            .filter(TransactionSplit.category_id == category_id)
            .subquery()
        )
        query = query.filter(
            (Transaction.category_id == category_id) |
            Transaction.transaction_id.in_(split_with_category)
        )
    if tags:
        if tags_match == "all":
            for tag in tags:
                query = query.filter(Transaction.tags.any(Tag.name == tag))
        else:
            query = query.filter(Transaction.tags.any(Tag.name.in_(tags)))
    if search_text:
        query = query.outerjoin(TransactionSplit, Transaction.transaction_id == TransactionSplit.transaction_id)
        query = query.filter(
            (Transaction.notes.ilike(f"%{search_text}%")) |
            (TransactionSplit.notes.ilike(f"%{search_text}%"))
        )
        query = query.distinct(Transaction.transaction_id)
    if transaction_type:
        if transaction_type == "income":
            query = query.filter(Transaction.credit > 0, Transaction.is_transfer == False)
        elif transaction_type == "expense":
            query = query.filter(Transaction.debit > 0, Transaction.is_transfer == False)
        elif transaction_type == "transfer":
            query = query.filter(Transaction.is_transfer == True)
    if account_id:  # Add this filter
        query = query.filter(Transaction.account_id == account_id)
    if store:
        query = query.filter(Transaction.store.ilike(f"%{store}%"))
    if location:
        query = query.filter(Transaction.location.ilike(f"%{location}%"))

    return query.count()


def get_transactions_stats_for_ledger_id(
    db: Session,
    ledger_id: int,
    account_id: Optional[int] = None,
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    category_id: Optional[int] = None,
    tags: Optional[List[str]] = None,
    tags_match: Optional[str] = "any",
    search_text: Optional[str] = None,
    transaction_type: Optional[str] = None,
    store: Optional[str] = None,
    location: Optional[str] = None,
):
    query = (
        db.query(Transaction)
        .join(Account, Transaction.account_id == Account.account_id)
        .filter(Account.ledger_id == ledger_id)
    )

    if from_date:
        query = query.filter(Transaction.date >= from_date)
    if to_date:
        query = query.filter(Transaction.date <= to_date)
    if category_id:
        split_with_category = (
            db.query(TransactionSplit.transaction_id)
            .filter(TransactionSplit.category_id == category_id)
            .subquery()
        )
        query = query.filter(
            (Transaction.category_id == category_id) |
            Transaction.transaction_id.in_(split_with_category)
        )
    if tags:
        if tags_match == "all":
            for tag in tags:
                query = query.filter(Transaction.tags.any(Tag.name == tag))
        else:
            query = query.filter(Transaction.tags.any(Tag.name.in_(tags)))
    if search_text:
        query = query.outerjoin(TransactionSplit, Transaction.transaction_id == TransactionSplit.transaction_id)
        query = query.filter(
            (Transaction.notes.ilike(f"%{search_text}%")) |
            (TransactionSplit.notes.ilike(f"%{search_text}%"))
        )
        query = query.distinct(Transaction.transaction_id)
    if transaction_type:
        if transaction_type == "income":
            query = query.filter(Transaction.credit > 0, Transaction.is_transfer == False)
        elif transaction_type == "expense":
            query = query.filter(Transaction.debit > 0, Transaction.is_transfer == False)
        elif transaction_type == "transfer":
            query = query.filter(Transaction.is_transfer == True)
    if account_id:
        query = query.filter(Transaction.account_id == account_id)
    if store:
        query = query.filter(Transaction.store.ilike(f"%{store}%"))
    if location:
        query = query.filter(Transaction.location.ilike(f"%{location}%"))

    # Use a subquery to get the filtered transaction IDs, then aggregate
    filtered_ids = query.with_entities(Transaction.transaction_id).subquery()
    result = db.query(
        func.count(Transaction.transaction_id).label("total_transactions"),
        func.coalesce(func.sum(Transaction.credit), 0).label("total_credit"),
        func.coalesce(func.sum(Transaction.debit), 0).label("total_debit"),
    ).filter(Transaction.transaction_id.in_(select(filtered_ids.c.transaction_id))).one()

    return {
        "total_transactions": result.total_transactions,
        "total_credit": float(result.total_credit),
        "total_debit": float(result.total_debit),
    }


_SPLIT_FIELDS = ("credit", "debit", "is_split", "splits")


def _check_update_final_state(
    db: Session,
    tx: Transaction,
    update_data: dict,
    new_splits: Optional[List[dict]],
) -> Optional[List[dict]]:
    """Refuse an update whose result would be inconsistent. Writes nothing.

    Checks the transaction as it would be after the update: incoming fields
    over the stored row, incoming splits or else the stored ones. A split
    transaction's splits must add up to its amount on both sides, because
    balances use the parent amount while reports use the splits.

    Returns the splits to write: None leaves the stored rows alone, an empty
    list deletes them.
    """
    credit = _money(update_data.get("credit", tx.credit))
    debit = _money(update_data.get("debit", tx.debit))
    is_split = update_data.get("is_split", tx.is_split)

    _refuse_bad_amounts(credit, debit)
    # Transfer and mutual-fund legs have their own split shape and writers.
    if tx.is_transfer or tx.is_mf_transaction:
        return new_splits
    # A request that touches none of these cannot change the split invariant,
    # so edits such as notes or tags keep working on any stored row.
    if not any(key in update_data for key in _SPLIT_FIELDS):
        return new_splits

    if not is_split:
        if new_splits:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=SPLITS_ON_UNSPLIT
            )
        # Un-splitting drops the stored rows, which search would still match.
        return [] if "is_split" in update_data else new_splits

    if new_splits is not None:
        count = len(new_splits)
        split_credit = sum((s["credit"] for s in new_splits), Decimal("0.00"))
        split_debit = sum((s["debit"] for s in new_splits), Decimal("0.00"))
    else:
        count, split_credit, split_debit = (
            db.query(
                func.count(TransactionSplit.split_id),
                func.coalesce(func.sum(TransactionSplit.credit), 0),
                func.coalesce(func.sum(TransactionSplit.debit), 0),
            )
            .filter(TransactionSplit.transaction_id == tx.transaction_id)
            .one()
        )
    _refuse_bad_split_sums(credit, debit, count, split_credit, split_debit)
    return new_splits


def update_transaction(
    db: Session,
    transaction_id: int,
    transaction_update: TransactionUpdate,
    user_id: int,
    ledger_id: int,
):
    """Update an income or expense transaction in this ledger.

    Every check runs before any write, including the balance reversal:
    - the transaction must be in the path ledger of this user (else 404);
    - transfer, mutual-fund and physical-asset legs are refused (400), since
      their partner rows would fall out of step; they have their own endpoints;
    - `is_asset_transaction` cannot be changed (400; the same value is ignored);
    - a new `account_id` must be an account in the same ledger (400);
    - the final state must pass `_check_update_final_state`;
    - a category id not already on the row or its stored splits must be one
      of the user's non-group categories (400). Ids already stored are not
      re-checked, because the web edit form resends them on every save.
    """
    db_transaction = get_transaction_in_ledger(db, transaction_id, ledger_id, user_id)
    _refuse_linked_leg(db, db_transaction, ledger_id)
    # Lock the row, then its account and the one it may move to. Everything
    # below reads the reloaded values. An account outside the ledger is
    # refused further down, so it is not locked.
    if not lock_transactions(db, [transaction_id]):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=TRANSACTION_NOT_IN_LEDGER
        )
    moving_to = (
        db.query(Account.account_id)
        .filter(
            Account.account_id == transaction_update.account_id,
            Account.ledger_id == ledger_id,
        )
        .scalar()
    )
    lock_counters(db, account_ids=[db_transaction.account_id, moving_to])
    account = db_transaction.account

    update_data = transaction_update.model_dump(exclude_unset=True)
    # Not a column: the side comes from credit/debit.
    update_data.pop("type", None)
    # An explicit null on a NOT NULL column means "leave unchanged".
    for key in ("account_id", "credit", "debit", "date", "is_split", "is_asset_transaction"):
        if key in update_data and update_data[key] is None:
            del update_data[key]
    for key in ("credit", "debit"):
        if key in update_data:
            update_data[key] = _money(update_data[key])

    # Set only by physical-asset buy and sell; never written here.
    if update_data.pop("is_asset_transaction", db_transaction.is_asset_transaction) != (
        db_transaction.is_asset_transaction
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "is_asset_transaction cannot be changed; it is set by physical "
                "asset buy and sell. Nothing was changed."
            ),
        )

    # Moves stay inside the ledger: ledgers have their own currency and
    # store/location spellings, and money between ledgers is a transfer.
    target_account = account
    if update_data.get("account_id") == account.account_id:
        del update_data["account_id"]
    elif "account_id" in update_data:
        target_account = (
            db.query(Account)
            .filter(
                Account.account_id == update_data["account_id"],
                Account.ledger_id == ledger_id,
            )
            .first()
        )
        if target_account is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"account_id {update_data['account_id']} is not an account in "
                    "this ledger. To move money to another ledger, use a transfer. "
                    "Nothing was changed."
                ),
            )

    new_splits = None  # None: leave the stored splits alone
    if transaction_update.splits is not None:
        new_splits = [
            {
                "category_id": s.category_id,
                "credit": _money(s.credit or 0),
                "debit": _money(s.debit or 0),
                "notes": s.notes,
            }
            for s in transaction_update.splits
        ]
    # Validate before any change, including the balance reversal below.
    new_splits = _check_update_final_state(db, db_transaction, update_data, new_splits)
    incoming = {update_data.get("category_id")} | {
        s["category_id"] for s in new_splits or []
    }
    incoming -= {None, db_transaction.category_id}
    if incoming and db_transaction.is_split:
        incoming -= {
            cid
            for (cid,) in db.query(TransactionSplit.category_id).filter(
                TransactionSplit.transaction_id == transaction_id
            )
        }
    _refuse_bad_categories(db, user_id, incoming)

    # Store the original transaction values (not as a Transaction object)
    original_credit = db_transaction.credit
    original_debit = db_transaction.debit
    original_account_id = db_transaction.account_id

    # Reverse the impact of the original transaction on the account balance
    # Create a temporary transaction-like object for reversal
    class TempTransaction:
        def __init__(self, credit, debit, account_id):
            self.credit = credit
            self.debit = debit
            self.account_id = account_id
    
    temp_original = TempTransaction(original_credit, original_debit, original_account_id)
    update_account_balance(db, temp_original, reverse=True)  # type: ignore[arg-type]  # type: ignore

    # Update transaction fields
    # Reuse the ledger's existing spelling of store/location (see create_transaction).
    if "store" in update_data:
        update_data["store"] = canonicalize_label(
            db, target_account.ledger_id, Transaction.store, update_data["store"]
        )
    if "location" in update_data:
        update_data["location"] = canonicalize_label(
            db, target_account.ledger_id, Transaction.location, update_data["location"]
        )
    for key, value in update_data.items():
        if key == "splits":
            # Handle splits separately
            continue
        if key == "tags":
            # Handle tags separately
            continue
        setattr(db_transaction, key, value)

    # Handle splits (already validated and quantised above)
    if new_splits is not None:
        db.query(TransactionSplit).filter(
            TransactionSplit.transaction_id == transaction_id
        ).delete()
        for part in new_splits:
            split = TransactionSplit(transaction_id=transaction_id, **part)
            db.add(split)

    # Handle tags
    if "tags" in update_data and transaction_update.tags is not None:
        _set_tags(db, user_id, [transaction_id], transaction_update.tags)

    # Apply the impact of the updated transaction on the account balance
    update_account_balance(db, db_transaction)

    flush_and_expire(db)

    return db_transaction

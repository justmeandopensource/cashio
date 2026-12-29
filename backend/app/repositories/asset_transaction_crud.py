from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import List, Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session, joinedload

from app.models.model import AssetTransaction, PhysicalAsset, Account, Transaction
from app.database.unit_of_work import flush_and_expire
from app.repositories.locks import (lock_asset_transactions, lock_counters,
                                    lock_transactions)
from app.repositories.transaction_crud import _money, book_on_account
from app.schemas.physical_assets_schema import AssetTransactionCreate, AssetTransactionUpdate


_MILLIONTH = Decimal("0.000001")


def _round_trade(quantity, price_per_unit) -> tuple[Decimal, Decimal]:
    """A trade's quantity and total as they are stored; 400 when either rounds to 0."""
    quantity = Decimal(str(quantity)).quantize(_MILLIONTH, rounding=ROUND_HALF_UP)
    if quantity <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Quantity must be greater than 0 after rounding to 6 decimals. Nothing was changed.",
        )
    total = _money(quantity * Decimal(str(price_per_unit)))
    if total <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Total must be greater than 0 after rounding to 2 decimals. Nothing was changed.",
        )
    return quantity, total


def _replay(trades: List[AssetTransaction]) -> Optional[tuple[Decimal, Decimal]]:
    """Quantity and average cost after these trades; None if more is sold than held."""
    quantity = cost = average = Decimal("0")
    for tx in trades:
        if tx.transaction_type == "buy":
            quantity += tx.quantity
            cost += tx.total_amount
            average = cost / quantity
        else:
            if tx.quantity > quantity:
                return None
            quantity -= tx.quantity
            cost -= tx.quantity * average  # a sale keeps the average cost
            if quantity == 0:
                cost = average = Decimal("0")
    return quantity, average


def create_asset_transaction(db: Session, ledger_id: int, transaction_data: AssetTransactionCreate) -> AssetTransaction:
    """Create a new asset transaction (buy or sell)."""
    quantity, total_amount = _round_trade(transaction_data.quantity, transaction_data.price_per_unit)

    # Validate physical asset exists and belongs to the ledger
    physical_asset = (
        db.query(PhysicalAsset)
        .filter(
            PhysicalAsset.physical_asset_id == transaction_data.physical_asset_id,
            PhysicalAsset.ledger_id == ledger_id
        )
        .first()
    )

    if not physical_asset:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid physical_asset_id: Physical asset not found or doesn't belong to this ledger"
        )

    # Validate account exists and belongs to the ledger
    account = (
        db.query(Account)
        .filter(Account.account_id == transaction_data.account_id, Account.ledger_id == ledger_id)
        .first()
    )

    if not account:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid account_id: Account not found or doesn't belong to this ledger"
        )

    # The checks below need the current balance and quantity.
    locked = lock_counters(
        db,
        account_ids=[transaction_data.account_id],
        asset_ids=[transaction_data.physical_asset_id],
    )
    if not locked.assets:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid physical_asset_id: Physical asset not found or doesn't belong to this ledger"
        )

    # For sell transactions, validate sufficient quantity
    if transaction_data.transaction_type == "sell":
        if physical_asset.total_quantity < quantity:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient asset quantity. Available: {physical_asset.total_quantity}, Requested: {quantity}"
            )

    # For buy transactions, validate sufficient account balance
    if transaction_data.transaction_type == "buy":
        if account.net_balance < total_amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient account balance. Available: {account.net_balance}, Required: {total_amount}"
            )

    # Create corresponding financial transaction first
    financial_transaction = _create_financial_transaction(
        db=db,
        account=account,
        physical_asset=physical_asset,
        transaction_type=transaction_data.transaction_type,
        quantity=quantity,
        price_per_unit=Decimal(str(transaction_data.price_per_unit)),
        total_amount=total_amount,
        transaction_date=transaction_data.transaction_date
    )

    # Create asset transaction record
    db_transaction = AssetTransaction(
        ledger_id=ledger_id,
        physical_asset_id=transaction_data.physical_asset_id,
        transaction_type=transaction_data.transaction_type,
        quantity=quantity,
        price_per_unit=Decimal(str(transaction_data.price_per_unit)),
        total_amount=total_amount,
        account_id=transaction_data.account_id,
        financial_transaction_id=financial_transaction.transaction_id,
        transaction_date=transaction_data.transaction_date,
        notes=transaction_data.notes,
        created_at=datetime.now(timezone.utc),
    )

    db.add(db_transaction)
    db.flush()  # Flush to get the asset_transaction_id

    # Update physical asset quantities and costs
    from app.repositories.physical_asset_crud import update_asset_quantities_and_costs

    quantity_change = quantity if transaction_data.transaction_type == "buy" else -quantity
    cost_for_update = total_amount if transaction_data.transaction_type == "buy" else Decimal('0')

    update_asset_quantities_and_costs(
        db=db,
        physical_asset_id=transaction_data.physical_asset_id,
        quantity_change=quantity_change,
        total_cost=cost_for_update,
        price_per_unit=Decimal(str(transaction_data.price_per_unit))
    )

    flush_and_expire(db)
    return db_transaction


def _create_financial_transaction(db: Session, account: Account, physical_asset: PhysicalAsset, transaction_type: str, quantity: Decimal, price_per_unit: Decimal, total_amount: Decimal, transaction_date: datetime):
    """Create the corresponding financial transaction for the asset transaction."""
    from app.repositories.transaction_crud import create_transaction
    from app.schemas.transaction_schema import TransactionCreate

    # Determine transaction type and category
    if transaction_type == "buy":
        # Buy transaction: Debit asset account (expense)
        financial_transaction_type = "debit"
        type_literal = "expense"
        # For now, we'll use a generic category or create one if needed
        # This might need to be configurable in the future
        category_id = None  # Could be a "Physical Assets" category
    else:
        # Sell transaction: Credit asset account (income)
        financial_transaction_type = "credit"
        type_literal = "income"
        category_id = None  # Could be a "Physical Assets" category

    # Create detailed notes with asset information
    asset_name = physical_asset.name
    unit_symbol = physical_asset.asset_type.unit_symbol if physical_asset.asset_type else ""

    # Create the financial transaction
    transaction_data = TransactionCreate(
        account_id=account.account_id,
        category_id=category_id,
        type=type_literal,
        credit=float(total_amount) if financial_transaction_type == "credit" else 0.0,
        debit=float(total_amount) if financial_transaction_type == "debit" else 0.0,
        date=transaction_date,
        notes=f"Physical Asset {transaction_type.title()}: {asset_name} {quantity:.4f}{unit_symbol} at {price_per_unit:.2f}/{unit_symbol}",
        is_transfer=False,
        transfer_id=None,
        transfer_type=None,
        is_split=False,
        is_asset_transaction=True,
        splits=None,
        tags=None,
    )

    return create_transaction(db=db, transaction=transaction_data)


def get_asset_transactions_by_ledger_id(db: Session, ledger_id: int) -> List[AssetTransaction]:
    """Get all asset transactions for a specific ledger."""
    return (
        db.query(AssetTransaction)
        .options(joinedload(AssetTransaction.account), joinedload(AssetTransaction.physical_asset))
        .filter(AssetTransaction.ledger_id == ledger_id)
        .order_by(AssetTransaction.transaction_date.desc())
        .all()
    )


def get_asset_transactions_by_asset_id(db: Session, physical_asset_id: int) -> List[AssetTransaction]:
    """Get all transactions for a specific physical asset."""
    return (
        db.query(AssetTransaction)
        .options(joinedload(AssetTransaction.account), joinedload(AssetTransaction.physical_asset))
        .filter(AssetTransaction.physical_asset_id == physical_asset_id)
        .order_by(AssetTransaction.transaction_date.desc())
        .all()
    )


def get_asset_transaction_by_id(db: Session, asset_transaction_id: int) -> Optional[AssetTransaction]:
    """Get a specific asset transaction by ID."""
    return db.query(AssetTransaction).filter(AssetTransaction.asset_transaction_id == asset_transaction_id).first()


def update_asset_transaction(db: Session, asset_transaction_id: int, update_data: AssetTransactionUpdate) -> AssetTransaction:
    """Update an asset transaction."""
    db_transaction = lock_asset_transactions(db, [asset_transaction_id]).get(asset_transaction_id)

    if not db_transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Asset transaction not found"
        )

    # Update only the notes field for now
    if update_data.notes is not None:
        db_transaction.notes = update_data.notes

    flush_and_expire(db)
    return db_transaction


def delete_asset_transaction(db: Session, asset_transaction_id: int) -> bool:
    """
    Delete an asset transaction and its linked financial transaction.
    This function recalculates the asset's state from scratch to ensure consistency.
    """
    db_transaction = lock_asset_transactions(db, [asset_transaction_id], for_delete=True).get(
        asset_transaction_id
    )

    if not db_transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Asset transaction not found"
        )

    physical_asset_id = db_transaction.physical_asset_id
    financial_transaction_id = db_transaction.financial_transaction_id
    lock_transactions(db, [financial_transaction_id], for_delete=True)
    locked = lock_counters(
        db, account_ids=[db_transaction.account_id], asset_ids=[physical_asset_id]
    )
    account = locked.accounts.get(db_transaction.account_id)

    # --- Step 1: Delete the transactions ---
    # Delete the linked financial transaction first to avoid FK constraints
    financial_transaction = db.query(Transaction).filter(Transaction.transaction_id == financial_transaction_id).first()
    if financial_transaction:
        db.delete(financial_transaction)

    # Delete the asset transaction itself
    db.delete(db_transaction)
    db.flush()  # Ensure deletion is processed before recalculation

    # --- Step 2: Recalculate the asset's state from remaining transactions ---
    physical_asset = db.query(PhysicalAsset).filter(PhysicalAsset.physical_asset_id == physical_asset_id).first()
    if not physical_asset:
        # This should not happen if the transaction existed
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated physical asset not found")

    remaining_transactions = (
        db.query(AssetTransaction)
        .filter(AssetTransaction.physical_asset_id == physical_asset_id)
        .order_by(AssetTransaction.transaction_date.asc(), AssetTransaction.created_at.asc())
        .all()
    )

    # Date order, unless a sale is dated before the buy it was entered after
    state = _replay(remaining_transactions) or _replay(
        sorted(remaining_transactions, key=lambda tx: tx.asset_transaction_id)
    )
    if state is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This purchase was sold later: without it, more would be sold than was "
                "held. Delete the later sale first. Nothing was changed."
            ),
        )
    new_total_quantity, new_average_cost = state

    # --- Step 3: Update the asset with the recalculated state ---
    physical_asset.total_quantity = new_total_quantity
    physical_asset.average_cost_per_unit = new_average_cost

    # Update latest price based on the last remaining transaction
    if remaining_transactions:
        last_tx = remaining_transactions[-1]
        physical_asset.latest_price_per_unit = last_tx.price_per_unit
        physical_asset.last_price_update = last_tx.transaction_date
    else:
        # No transactions left, reset price and value
        physical_asset.latest_price_per_unit = Decimal('0')
        physical_asset.last_price_update = None

    # Recalculate current value
    physical_asset.current_value = physical_asset.total_quantity * physical_asset.latest_price_per_unit
    physical_asset.updated_at = datetime.now(timezone.utc)

    # --- Step 4: Reverse account balance ---
    if account:
        total = db_transaction.total_amount
        bought = db_transaction.transaction_type == "buy"
        book_on_account(
            account,
            credit=Decimal("0") if bought else total,
            debit=total if bought else Decimal("0"),
            reverse=True,
        )

    db.flush()
    return True

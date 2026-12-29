from datetime import datetime
from typing import List, Literal, Optional
from uuid import UUID

from fastapi import Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.database.idempotency import idempotent_router
from app.dependencies import get_validated_ledger
from app.models.model import Account, Ledger
from app.repositories import account_crud, ledger_crud, transaction_crud
from app.schemas import transaction_schema, user_schema
from app.security.user_security import get_current_user

transaction_router = idempotent_router(prefix="/ledger")


@transaction_router.get(
    "/{ledger_id}/account/{account_id}/transactions",
    response_model=transaction_schema.PaginatedTransactionResponse,
    tags=["transactions"],
)
def get_transactions_by_account(
    ledger_id: int,
    account_id: int,
    page: int = Query(default=1, ge=1, description="Page number (starting from 1)"),
    per_page: int = Query(
        default=15, ge=1, le=50, description="Number of transactions per page (max 50)"
    ),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    # 404 unless the account is in the path ledger (already checked as the caller's).
    account_crud.get_account_in_ledger(db=db, account_id=account_id, ledger_id=ledger_id)
    offset = (page - 1) * per_page

    transactions, total_transactions = transaction_crud.get_transactions_for_account_id(
        db=db, account_id=account_id, offset=offset, limit=per_page
    )

    total_pages = (total_transactions + per_page - 1) // per_page

    return {
        "transactions": transactions,
        "total_transactions": total_transactions,
        "total_pages": total_pages,
        "current_page": page,
        "per_page": per_page,
    }


@transaction_router.get(
    "/{ledger_id}/transaction/{transaction_id}",
    response_model=transaction_schema.Transaction,
    tags=["transactions"],
)
def get_transaction_by_id(
    ledger_id: int,
    transaction_id: int,
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    transaction = transaction_crud.get_transaction_by_id(
        db=db,
        transaction_id=transaction_id,
        ledger_id=ledger_id,
        user_id=ledger.user_id,
    )
    if transaction is None:
        raise HTTPException(
            status_code=404, detail=transaction_crud.TRANSACTION_NOT_IN_LEDGER
        )

    return {
        "transaction_id": transaction.transaction_id,
        "account_id": transaction.account_id,
        "category_id": transaction.category_id,
        "category_name": (
            transaction.category.name if transaction.category else None
        ),
        "credit": transaction.credit,
        "debit": transaction.debit,
        "date": transaction.date,
        "notes": transaction.notes,
        "store": transaction.store,
        "location": transaction.location,
        "is_split": transaction.is_split,
        "is_transfer": transaction.is_transfer,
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


@transaction_router.post(
    "/{ledger_id}/transaction/income",
    response_model=transaction_schema.Transaction,
    tags=["transactions"],
)
def add_income_transaction(
    ledger_id: int,
    transaction: transaction_schema.TransactionCreate,
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    # Ensure the transaction type is "income"
    if transaction.type != "income":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transaction type must be 'income' for this endpoint",
        )

    # Ensure credit is positive and debit is zero for income transactions
    if transaction.credit <= 0 or transaction.debit != 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="For income transactions, credit must be positive and debit must be zero",
        )

    return transaction_crud.create_income_or_expense(db, transaction, ledger)


@transaction_router.post(
    "/{ledger_id}/transaction/expense",
    response_model=transaction_schema.Transaction,
    tags=["transactions"],
)
def add_expense_transaction(
    ledger_id: int,
    transaction: transaction_schema.TransactionCreate,
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    # Ensure the transaction type is "expense"
    if transaction.type != "expense":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Transaction type must be 'expense' for this endpoint",
        )

    # Ensure credit is zero for expense transactions
    if transaction.credit != 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="For expense transactions, credit must be zero",
        )

    return transaction_crud.create_income_or_expense(db, transaction, ledger)


@transaction_router.post(
    "/{ledger_id}/transaction/transfer", response_model=dict, tags=["transactions"]
)
def add_transfer_transaction(
    transfer: transaction_schema.TransferCreate,
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return transaction_crud.create_transfer_transaction(
        db=db, transfer=transfer, user_id=user.user_id
    )



@transaction_router.get(
    "/{ledger_id}/transaction/{transaction_id}/splits",
    response_model=List[transaction_schema.TransactionSplitResponse],
    tags=["transactions"],
)
def get_split_transactions(
    ledger_id: int,
    transaction_id: int,
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    transaction_crud.get_transaction_in_ledger(
        db=db,
        transaction_id=transaction_id,
        ledger_id=ledger_id,
        user_id=ledger.user_id,
    )
    splits = transaction_crud.get_split_transactions(
        db=db, transaction_id=transaction_id
    )

    return splits


@transaction_router.get(
    "/transfer/{transfer_id}",
    response_model=transaction_schema.TransferTransactionResponse,
    tags=["transactions"],
)
def get_transfer_transactions(
    transfer_id: str,
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Both legs of a transfer, plus its amount and fee as separate fields.

    `transfer_amount` excludes the fee, and `transfer_amount + fee_amount` equals
    the source leg's debit. `fee_amount` is 0 and the fee category fields are
    null when the transfer has no fee. To update a transfer, send
    `transfer_amount` as `source_amount` with `fee_amount` and `fee_category_id`.
    """
    try:
        # Validate that the transfer_id is a valid UUID
        UUID(transfer_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid transfer_id. It must be a valid UUID.",
        )
    # Fetch the transfer transactions
    transfer_details = transaction_crud.get_transfer_transactions(
        db=db, transfer_id=transfer_id
    )

    # Ensure the user has access to the source or destination ledger
    source_ledger_id = (
        db.query(Account.ledger_id)
        .filter(Account.account_id == transfer_details["source_transaction"].account_id)
        .first()
    )
    destination_ledger_id = (
        db.query(Account.ledger_id)
        .filter(
            Account.account_id == transfer_details["destination_transaction"].account_id
        )
        .first()
    )

    if not source_ledger_id or not destination_ledger_id:
        raise HTTPException(status_code=404, detail="Ledger not found")

    source_ledger = ledger_crud.get_ledger_by_id(db=db, ledger_id=source_ledger_id[0])
    destination_ledger = ledger_crud.get_ledger_by_id(
        db=db, ledger_id=destination_ledger_id[0]
    )

    if (
        source_ledger is None
        or destination_ledger is None
        or source_ledger.user_id != user.user_id
        or destination_ledger.user_id != user.user_id
    ):  # type: ignore
        raise HTTPException(status_code=404, detail="Ledger not found or access denied")

    return transfer_details


@transaction_router.put(
    "/{ledger_id}/transfer/{transfer_id}",
    response_model=dict,
    tags=["transactions"],
)
def update_transfer_transaction(
    ledger_id: int,
    transfer_id: str,
    transfer_update: transaction_schema.TransferUpdate,
    ledger: Ledger = Depends(get_validated_ledger),
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Replace a transfer (whole-object update).

    `source_amount` excludes the fee; the source is debited source_amount +
    fee_amount. `fee_amount` > 0 sets the fee and needs `fee_category_id` (one
    of your expense categories, not a group); null or 0 removes the fee. If
    the transfer has a fee and the request leaves `fee_amount` out, the update
    is refused with 400 and nothing changes. Same-ledger transfers ignore
    `destination_amount`; cross-ledger transfers require it. Amounts are
    rounded to 2 decimals.
    """
    try:
        UUID(transfer_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid transfer_id. It must be a valid UUID.",
        )

    return transaction_crud.update_transfer_transaction(
        db=db,
        transfer_id=transfer_id,
        transfer_update=transfer_update,
        user_id=user.user_id,
    )


@transaction_router.delete(
    "/{ledger_id}/transaction/{transaction_id}",
    response_model=dict,
    tags=["transactions"],
)
def delete_transaction(
    ledger_id: int,
    transaction_id: int,
    ledger: Ledger = Depends(get_validated_ledger),
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    transaction_crud.delete_transaction(
        db=db,
        transaction_id=transaction_id,
        user_id=user.user_id,
        ledger_id=ledger_id,
    )

    return {"message": "Transaction deleted successfully"}


@transaction_router.put(
    "/{ledger_id}/transaction/{transaction_id}",
    response_model=transaction_schema.Transaction,
    tags=["transactions"],
)
def update_transaction(
    ledger_id: int,
    transaction_id: int,
    transaction_update: transaction_schema.TransactionUpdate,
    ledger: Ledger = Depends(get_validated_ledger),
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return transaction_crud.update_transaction(
        db=db,
        transaction_id=transaction_id,
        transaction_update=transaction_update,
        user_id=user.user_id,
        ledger_id=ledger_id,
    )


@transaction_router.get(
    "/{ledger_id}/transaction/notes/suggestions",
    response_model=List[str],
    tags=["transactions"],
)
def get_note_suggestions(
    ledger_id: int,
    search_text: str = Query(
        ..., min_length=3, description="Text to search for in transaction notes"
    ),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    # Fetch the suggestions
    suggestions = transaction_crud.get_transaction_notes_suggestions(
        db=db, ledger_id=ledger_id, search_text=search_text
    )

    return suggestions


@transaction_router.get(
    "/{ledger_id}/transaction/store/suggestions",
    response_model=List[str],
    tags=["transactions"],
)
def get_store_suggestions(
    ledger_id: int,
    search_text: str = Query(
        ..., min_length=3, description="Text to search for in transaction store"
    ),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    # Fetch the suggestions
    suggestions = transaction_crud.get_transaction_store_suggestions(
        db=db, ledger_id=ledger_id, search_text=search_text
    )

    return suggestions


@transaction_router.get(
    "/{ledger_id}/transaction/location/suggestions",
    response_model=List[str],
    tags=["transactions"],
)
def get_location_suggestions(
    ledger_id: int,
    search_text: str = Query(
        ..., min_length=3, description="Text to search for in transaction location"
    ),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    # Fetch the suggestions
    suggestions = transaction_crud.get_transaction_location_suggestions(
        db=db, ledger_id=ledger_id, search_text=search_text
    )

    return suggestions


@transaction_router.get(
    "/{ledger_id}/transaction/store/list",
    response_model=List[transaction_schema.LabelUsage],
    tags=["transactions"],
)
def list_stores(
    ledger_id: int,
    search_text: Optional[str] = Query(
        None, description="Only stores containing this text (case-insensitive)"
    ),
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Max rows"),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    """Distinct stores in the ledger with usage counts. Case variants are listed separately."""
    return transaction_crud.get_distinct_stores(
        db=db, ledger_id=ledger_id, search_text=search_text, limit=limit
    )


@transaction_router.get(
    "/{ledger_id}/transaction/location/list",
    response_model=List[transaction_schema.LabelUsage],
    tags=["transactions"],
)
def list_locations(
    ledger_id: int,
    search_text: Optional[str] = Query(
        None, description="Only locations containing this text (case-insensitive)"
    ),
    limit: Optional[int] = Query(None, ge=1, le=1000, description="Max rows"),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    """Distinct locations in the ledger with usage counts. Case variants are listed separately."""
    return transaction_crud.get_distinct_locations(
        db=db, ledger_id=ledger_id, search_text=search_text, limit=limit
    )


@transaction_router.get(
    "/{ledger_id}/transactions",
    response_model=transaction_schema.LedgerTransactionsResponse,
    tags=["transactions"],
)
def get_transactions_by_ledger(
    ledger_id: int,
    account_id: Optional[int] = Query(
        None, description="Filter transactions by account ID"
    ),
    page: int = Query(default=1, ge=1, description="Page number (starting from 1)"),
    per_page: int = Query(
        default=15, ge=1, le=50, description="Number of transactions per page (max 50)"
    ),
    from_date: Optional[datetime] = Query(
        None, description="Filter transactions from this date"
    ),
    to_date: Optional[datetime] = Query(
        None, description="Filter transactions up to this date"
    ),
    category_id: Optional[int] = Query(
        None, description="Filter transactions by category ID"
    ),
    tags: Optional[List[str]] = Query(None, description="Filter transactions by tags"),
    tags_match: Optional[str] = Query(
        "any", description="Filter transactions by tags match type (any/all)"
    ),
    search_text: Optional[str] = Query(
        None, description="Filter transactions by search text in notes"
    ),
    transaction_type: Optional[str] = Query(
        None, description="Filter transactions by type (income/expense/transfer)"
    ),
    store: Optional[str] = Query(
        None, description="Filter transactions by store name"
    ),
    location: Optional[str] = Query(
        None, description="Filter transactions by location"
    ),
    include: List[Literal["splits"]] = Query(
        default=[], description="splits: add the lines of split transactions"
    ),
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    offset = (page - 1) * per_page

    transactions = transaction_crud.get_transactions_for_ledger_id(
        db=db,
        ledger_id=ledger_id,
        account_id=account_id,
        offset=offset,
        limit=per_page,
        from_date=from_date,
        to_date=to_date,
        category_id=category_id,
        include_splits="splits" in include,
        tags=tags,
        tags_match=tags_match,
        search_text=search_text,
        transaction_type=transaction_type,
        store=store,
        location=location,
    )

    stats = transaction_crud.get_transactions_stats_for_ledger_id(
        db=db,
        ledger_id=ledger_id,
        account_id=account_id,
        from_date=from_date,
        to_date=to_date,
        category_id=category_id,
        tags=tags,
        tags_match=tags_match,
        search_text=search_text,
        transaction_type=transaction_type,
        store=store,
        location=location,
    )

    total_transactions = stats["total_transactions"]
    total_pages = (total_transactions + per_page - 1) // per_page

    return {
        "transactions": transactions,
        "total_transactions": total_transactions,
        "total_pages": total_pages,
        "current_page": page,
        "per_page": per_page,
        "total_credit": stats["total_credit"],
        "total_debit": stats["total_debit"],
        "net_amount": stats["total_credit"] - stats["total_debit"],
    }

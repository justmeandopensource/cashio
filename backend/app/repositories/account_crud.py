from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from app.models.model import Account, Transaction
from app.database.unit_of_work import flush_and_expire
from app.repositories.entries import entries
from app.repositories.insights.income_expense_trend_crud import get_income_expense_trend
from app.repositories.locks import lock_counters
from app.schemas.account_schema import AccountCreate, AccountUpdate


def create_account(db: Session, ledger_id: int, account: AccountCreate):
    existing_account = (
        db.query(Account)
        .filter(Account.ledger_id == ledger_id, Account.name == account.name)
        .first()
    )

    if existing_account:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Account already exists"
        )

    db_account = Account(
        ledger_id=ledger_id,
        name=account.name,
        type=account.type,
        subtype=account.subtype,
        owner=account.owner,
        opening_balance=account.opening_balance or 0,
        net_balance=account.opening_balance or 0,
        description=account.description,
        notes=account.notes,
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )

    db.add(db_account)
    flush_and_expire(db)
    return db_account


def get_accounts_by_ledger_id(
    db: Session,
    ledger_id: int,
    account_type: Optional[str] = None,
    subtype: Optional[str] = None,
):
    query = db.query(Account).filter(Account.ledger_id == ledger_id)

    if account_type:
        query = query.filter(Account.type == account_type)

    if subtype:
        query = query.filter(Account.subtype == subtype)

    query = query.order_by(Account.name.asc())

    accounts = query.all()

    # Fetch last transaction date per account in a single query
    if accounts:
        account_ids = [a.account_id for a in accounts]
        last_dates = (
            db.query(
                Transaction.account_id,
                func.max(Transaction.date).label("last_transaction_date"),
            )
            .filter(Transaction.account_id.in_(account_ids))
            .group_by(Transaction.account_id)
            .all()
        )
        date_map = {row.account_id: row.last_transaction_date for row in last_dates}
        for account in accounts:
            account.last_transaction_date = date_map.get(account.account_id)  # type: ignore

    return accounts


def get_account_by_id(db: Session, account_id: int):
    return db.query(Account).filter(Account.account_id == account_id).first()


def get_account_in_ledger(db: Session, account_id: int, ledger_id: int) -> Account:
    """The account if it is in this ledger, else 404 (missing, other ledger or
    other user alike). The caller has already checked the ledger is the user's."""
    account = (
        db.query(Account)
        .filter(Account.account_id == account_id, Account.ledger_id == ledger_id)
        .first()
    )
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Account not found"
        )
    return account


def update_account(db: Session, account_id: int, account_update: AccountUpdate):
    # net_balance is worked out from the balance, so it must be the current one.
    db_account = lock_counters(db, account_ids=[account_id]).accounts.get(account_id)
    if not db_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Account not found"
        )

    if account_update.name is not None:
        db_account.name = account_update.name  # type: ignore[reportAttributeAccessIssue]
    if account_update.subtype is not None:
        db_account.subtype = account_update.subtype  # type: ignore
    if account_update.owner is not None:
        db_account.owner = account_update.owner  # type: ignore
    if account_update.opening_balance is not None:
        db_account.opening_balance = Decimal(str(account_update.opening_balance))  # type: ignore
        db_account.net_balance = db_account.opening_balance + db_account.balance  # type: ignore[reportAttributeAccessIssue]
    if account_update.description is not None:
        db_account.description = account_update.description  # type: ignore
    if account_update.notes is not None:
        db_account.notes = account_update.notes  # type: ignore

    db_account.updated_at = datetime.now()  # type: ignore

    flush_and_expire(db)
    return db_account


def get_account_owner_suggestions(db: Session, ledger_id: int, search_text: str):
    """Get distinct owner suggestions matching the search text."""
    results = (
        db.query(Account.owner)
        .filter(Account.ledger_id == ledger_id)
        .filter(Account.owner.isnot(None))
        .filter(Account.owner != "")
        .filter(Account.owner.ilike(f"%{search_text}%"))
        .distinct()
        .limit(10)
        .all()
    )
    return [r[0] for r in results if r[0]]


def get_account_summary(db: Session, account_id: int):
    """Get aggregate summary stats for an account."""
    result = db.query(
        func.coalesce(func.sum(Transaction.credit), 0).label("total_credit"),
        func.coalesce(func.sum(Transaction.debit), 0).label("total_debit"),
        func.count().label("transaction_count"),
        func.min(Transaction.date).label("first_transaction_date"),
        func.max(Transaction.date).label("last_transaction_date"),
    ).filter(Transaction.account_id == account_id).one()

    return {
        "total_credit": float(result.total_credit),
        "total_debit": float(result.total_debit),
        "transaction_count": result.transaction_count,
        "first_transaction_date": result.first_transaction_date,
        "last_transaction_date": result.last_transaction_date,
    }


def get_account_insights(db: Session, ledger_id: int, account_id: int):
    """Income and expense per month of the last 12 months, and the five
    categories with the largest expense of all time."""
    trend = get_income_expense_trend(db, ledger_id, "last_12_months", account_id=account_id)
    summary = trend["summary"]

    e = entries(ledger_id)
    amount = func.sum(e.c.expense)
    top = db.execute(
        select(e.c.category, amount.label("amount"))
        .where(e.c.account_id == account_id, e.c.category_type == "expense")
        .group_by(e.c.category)
        .having(amount > 0)
        .order_by(amount.desc(), e.c.category)
        .limit(5)
    ).all()
    total = sum(row.amount for row in top)

    return {
        "trend_data": trend["trend_data"],
        "top_categories": [
            {"name": row.category, "amount": row.amount, "percentage": round(row.amount / total * 100, 1)}
            for row in top
        ],
        "summary": {
            "total_income": summary["income"]["total"],
            "total_expense": summary["expense"]["total"],
            "avg_income": summary["income"]["average"],
            "avg_expense": summary["expense"]["average"],
        },
    }


def get_account_balance_history(db: Session, account_id: int):
    """Compute daily running balance for the last 12 months."""
    account = db.query(Account).filter(Account.account_id == account_id).first()
    if not account:
        return {"data_points": []}

    opening_balance = float(account.opening_balance)  # type: ignore
    is_liability = account.type == "liability"  # type: ignore
    cutoff = datetime.now() - timedelta(days=365)

    # For assets: balance += credit - debit
    # For liabilities: balance += debit - credit (spending increases debt, payments reduce it)
    if is_liability:
        net_expr = Transaction.debit - Transaction.credit
    else:
        net_expr = Transaction.credit - Transaction.debit

    # Get the balance at the cutoff date by summing all transactions before it
    pre_sum = (
        db.query(func.coalesce(func.sum(net_expr), 0))
        .filter(Transaction.account_id == account_id, Transaction.date < cutoff)
        .scalar()
    )
    starting_balance = Decimal(str(opening_balance)) + Decimal(str(pre_sum or 0))

    # Get daily net flow for the last 12 months
    daily_nets = (
        db.query(
            func.date(Transaction.date).label("day"),
            func.sum(net_expr).label("daily_net"),
        )
        .filter(Transaction.account_id == account_id, Transaction.date >= cutoff)
        .group_by(func.date(Transaction.date))
        .order_by(func.date(Transaction.date))
        .all()
    )

    if not daily_nets:
        return {"data_points": []}

    # Compute running balance
    data_points = []
    running = starting_balance
    for row in daily_nets:
        running += Decimal(str(row.daily_net or 0))
        data_points.append({
            "date": str(row.day),
            "balance": float(running),
        })

    return {"data_points": data_points}


def get_account_funds_flow(db: Session, account_id: int):
    """Get monthly fund transfer inflows/outflows for the last 12 months with counterparty details."""
    cutoff = datetime.now() - timedelta(days=365)

    # Aliases for self-join
    SrcTx = aliased(Transaction, name="src_tx")
    DstTx = aliased(Transaction, name="dst_tx")
    SrcAcct = aliased(Account, name="src_acct")
    DstAcct = aliased(Account, name="dst_acct")

    # Inflows: this account is the destination, counterparty is the source
    inflow_rows = (
        db.query(
            func.date_trunc("month", DstTx.date).label("month"),
            SrcAcct.account_id.label("counterparty_id"),
            SrcAcct.name.label("counterparty_name"),
            func.sum(DstTx.credit).label("amount"),
        )
        .join(SrcTx, DstTx.transfer_id == SrcTx.transfer_id)
        .join(SrcAcct, SrcTx.account_id == SrcAcct.account_id)
        .join(DstAcct, DstTx.account_id == DstAcct.account_id)
        .filter(
            DstTx.account_id == account_id,
            DstTx.is_transfer == True,
            DstTx.transfer_type == "destination",
            SrcTx.transfer_type == "source",
            DstTx.date >= cutoff,
        )
        .group_by(
            func.date_trunc("month", DstTx.date),
            SrcAcct.account_id,
            SrcAcct.name,
        )
        .all()
    )

    # Outflows: this account is the source, counterparty is the destination
    outflow_rows = (
        db.query(
            func.date_trunc("month", SrcTx.date).label("month"),
            DstAcct.account_id.label("counterparty_id"),
            DstAcct.name.label("counterparty_name"),
            func.sum(SrcTx.debit).label("amount"),
        )
        .join(DstTx, SrcTx.transfer_id == DstTx.transfer_id)
        .join(DstAcct, DstTx.account_id == DstAcct.account_id)
        .join(SrcAcct, SrcTx.account_id == SrcAcct.account_id)
        .filter(
            SrcTx.account_id == account_id,
            SrcTx.is_transfer == True,
            SrcTx.transfer_type == "source",
            DstTx.transfer_type == "destination",
            SrcTx.date >= cutoff,
        )
        .group_by(
            func.date_trunc("month", SrcTx.date),
            DstAcct.account_id,
            DstAcct.name,
        )
        .all()
    )

    if not inflow_rows and not outflow_rows:
        return {"months": [], "has_data": False}

    # Merge into months
    months: dict[str, dict] = {}

    for row in inflow_rows:
        key = row.month.strftime("%Y-%m")
        if key not in months:
            months[key] = {"inflow": 0, "outflow": 0, "inflow_cp": {}, "outflow_cp": {}}
        amt = float(row.amount or 0)
        months[key]["inflow"] += amt
        cp_id = row.counterparty_id
        if cp_id not in months[key]["inflow_cp"]:
            months[key]["inflow_cp"][cp_id] = {"account_id": cp_id, "account_name": row.counterparty_name, "amount": 0}
        months[key]["inflow_cp"][cp_id]["amount"] += amt

    for row in outflow_rows:
        key = row.month.strftime("%Y-%m")
        if key not in months:
            months[key] = {"inflow": 0, "outflow": 0, "inflow_cp": {}, "outflow_cp": {}}
        amt = float(row.amount or 0)
        months[key]["outflow"] += amt
        cp_id = row.counterparty_id
        if cp_id not in months[key]["outflow_cp"]:
            months[key]["outflow_cp"][cp_id] = {"account_id": cp_id, "account_name": row.counterparty_name, "amount": 0}
        months[key]["outflow_cp"][cp_id]["amount"] += amt

    sorted_months = sorted(months.items())
    result = [
        {
            "month": month_key,
            "inflow": round(data["inflow"], 2),
            "outflow": round(data["outflow"], 2),
            "inflow_counterparties": sorted(data["inflow_cp"].values(), key=lambda x: x["amount"], reverse=True),
            "outflow_counterparties": sorted(data["outflow_cp"].values(), key=lambda x: x["amount"], reverse=True),
        }
        for month_key, data in sorted_months
    ]

    return {"months": result, "has_data": True}

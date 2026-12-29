from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.repositories.entries import entries
from app.repositories.insights.periods import period_start

Place = Literal["store", "location"]
TOP = 10


def _expense_by(db: Session, ledger_id: int, period_type: str, keys, *conditions) -> tuple[list[dict], Decimal]:
    """Net expense per group, largest first, and the total of all groups.

    Groups that net to nothing or less are left out of the list, which feeds
    a pie chart, but they still count in the total.
    """
    e = entries(ledger_id)
    columns = [e.c[key] for key in keys]
    query = (
        select(*columns, func.sum(e.c.expense).label("amount"))
        .where(e.c.category_type == "expense", *(condition(e) for condition in conditions))
        .group_by(*columns)
        .order_by(func.sum(e.c.expense).desc(), *columns)
    )
    start = period_start(period_type)
    if start:
        query = query.where(e.c.date >= start)
    rows = [dict(row) for row in db.execute(query).mappings()]
    total = sum((row["amount"] for row in rows), Decimal(0))
    listed = [row for row in rows if row["amount"] > 0]
    for row in listed:
        row["percentage"] = row["amount"] / total * 100 if total > 0 else 0
    return listed, total


def get_expense_by_place(db: Session, ledger_id: int, place: Place, period_type: str) -> dict:
    """The ten stores (or locations) with the largest expense. The total and
    the percentages are of all of them, not of the ten."""
    rows, total = _expense_by(db, ledger_id, period_type, [place], lambda e: e.c[place].is_not(None))
    return {f"{place}_data": rows[:TOP], "total_expense": total, "period_type": period_type}


def get_categories_of_place(db: Session, ledger_id: int, place: Place, name: str, period_type: str) -> dict:
    """The expense at one store (or location), by category."""
    rows, total = _expense_by(
        db, ledger_id, period_type, ["category_id", "category"], lambda e: e.c[place] == name.strip()
    )
    return {place: name, "category_data": rows, "total_expense": total, "period_type": period_type}

from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased

from app.models.model import Category
from app.repositories.entries import entries


def get_current_month_overview(
    db: Session,
    ledger_id: int,
    year: Optional[int] = None,
    month: Optional[int] = None,
) -> dict:
    """Income and expense of a month (the current one by default), with the
    month before it, and by group and category."""
    if year is None or month is None:
        today = datetime.now()
        year, month = today.year, today.month
    start = datetime(year, month, 1)
    end = (start + timedelta(days=32)).replace(day=1)
    previous = (start - timedelta(days=1)).replace(day=1)

    e = entries(ledger_id)

    def between(first: datetime, after: datetime):
        return e.c.category_id.is_not(None), e.c.date >= first, e.c.date < after

    def totals(first: datetime, after: datetime):
        return db.execute(
            select(
                func.coalesce(func.sum(e.c.income), 0).label("income"),
                func.coalesce(func.sum(e.c.expense), 0).label("expense"),
            ).where(*between(first, after))
        ).one()

    # A category without a group stands for itself.
    group = aliased(Category)
    amount = func.sum(e.c.income + e.c.expense)  # one of the two is always 0
    rows = db.execute(
        select(
            e.c.category_type,
            e.c.category_id,
            e.c.category,
            group.category_id.label("group_id"),
            group.name.label("group"),
            amount.label("amount"),
        )
        .select_from(e)
        .outerjoin(group, group.category_id == e.c.parent_category_id)
        .where(*between(start, end))
        .group_by(e.c.category_type, e.c.category_id, e.c.category, group.category_id, group.name)
        .order_by(func.coalesce(group.category_id, e.c.category_id), e.c.category_id)
    ).all()

    def breakdown(category_type: str) -> list[dict]:
        """What nets to nothing or less is left out: this feeds a chart."""
        nodes: dict[int, dict] = {}
        for row in rows:
            if row.category_type != category_type:
                continue
            key = row.group_id or row.category_id
            node = nodes.setdefault(
                key, {"category_id": key, "name": row.group or row.category, "value": 0, "children": None}
            )
            node["value"] += row.amount
            if row.group_id and row.amount > 0:
                child = {"category_id": row.category_id, "name": row.category, "value": row.amount}
                node["children"] = [*(node["children"] or []), child]
        return [node for node in nodes.values() if node["value"] > 0]

    current, before = totals(start, end), totals(previous, start)
    return {
        "total_income": current.income,
        "total_expense": current.expense,
        "prev_month_total_income": before.income,
        "prev_month_total_expense": before.expense,
        "income_categories_breakdown": breakdown("income"),
        "expense_categories_breakdown": breakdown("expense"),
    }

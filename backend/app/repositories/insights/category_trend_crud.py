from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.model import Category
from app.repositories.entries import entries, with_descendants
from app.repositories.insights.periods import period_label, period_start, summarise


def get_category_trend(db: Session, category: Category, ledger_id: int, period_type: str) -> dict:
    """Amount per period of a category; for a group, of each category in it."""
    e = entries(ledger_id)
    period = period_label(e.c.date, period_type)
    amount = e.c.income if category.type == "income" else e.c.expense
    query = (
        select(period.label("period"), e.c.category, func.sum(amount).label("amount"))
        .where(e.c.category_id.in_(with_descendants(category.category_id)))
        .group_by(period, e.c.category_id, e.c.category)
        .order_by(period, e.c.category, e.c.category_id)
    )
    start = period_start(period_type)
    if start:
        query = query.where(e.c.date >= start)

    periods: dict[str, list[dict]] = {}
    for row in db.execute(query):
        periods.setdefault(row.period, []).append({"category_name": row.category, "amount": row.amount})
    totals = {name: sum(point["amount"] for point in points) for name, points in periods.items()}
    return {
        "category_name": category.name,
        "category_type": category.type,
        "is_group": category.is_group,
        "trend_data": [{"period": name, "categories": points} for name, points in periods.items()],
        "summary": summarise(totals),
    }

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.repositories.entries import entries
from app.repositories.insights.periods import period_label, period_start, summarise


def get_income_expense_trend(
    db: Session, ledger_id: int, period_type: str, account_id: int | None = None
) -> dict:
    """Income and expense per month or year, of the ledger or of one account."""
    e = entries(ledger_id)
    period = period_label(e.c.date, period_type)
    query = (
        select(
            period.label("period"),
            func.sum(e.c.income).label("income"),
            func.sum(e.c.expense).label("expense"),
        )
        .where(e.c.category_id.is_not(None))
        .group_by(period)
        .order_by(period)
    )
    start = period_start(period_type)
    if start:
        query = query.where(e.c.date >= start)
    if account_id is not None:
        query = query.where(e.c.account_id == account_id)
    trend = [dict(row) for row in db.execute(query).mappings()]
    return {
        "trend_data": trend,
        "summary": {
            side: summarise({point["period"]: point[side] for point in trend})
            for side in ("income", "expense")
        },
    }

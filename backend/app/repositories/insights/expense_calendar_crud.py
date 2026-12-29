from sqlalchemy import Date, cast, extract, func, select
from sqlalchemy.orm import Session

from app.repositories.entries import entries


def get_expense_calendar(db: Session, ledger_id: int, year: int) -> dict:
    """Net expense per day. A day with more refunds than spend is negative,
    so the days add up to the year."""
    e = entries(ledger_id)
    day = cast(e.c.date, Date)
    amount = func.sum(e.c.expense)
    days = db.execute(
        select(day.label("day"), amount.label("amount"))
        .where(e.c.category_type == "expense", extract("year", e.c.date) == year)
        .group_by(day)
        .having(amount != 0)
        .order_by(day)
    ).all()
    return {
        "expenses": [{"date": row.day.isoformat(), "amount": row.amount} for row in days],
        "total_expense": sum(row.amount for row in days),
    }

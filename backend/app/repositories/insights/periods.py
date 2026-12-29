"""The named periods the insight endpoints take."""

from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func


def period_start(period_type: str) -> datetime | None:
    """First moment of the period; None when it goes back to the beginning.

    Whole days, so a figure does not change with the time of day.
    """
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if period_type == "this_month":
        return today.replace(day=1)
    if period_type == "last_12_months":
        return today - timedelta(days=365)
    return None


def period_label(date, period_type: str):
    """The trend point a date belongs to: its year, else its month."""
    return func.to_char(date, "YYYY" if period_type == "yearly_since_beginning" else "YYYY-MM")


def summarise(totals: dict[str, Decimal]) -> dict:
    """Total, highest period and average over the periods above zero."""
    total = sum(totals.values())
    highest = max(totals, key=lambda name: totals[name], default=None)
    above_zero = sum(1 for amount in totals.values() if amount > 0)
    return {
        "total": round(total),
        "highest": {"period": highest, "amount": round(totals[highest]) if highest else 0},
        "average": round(total / above_zero) if above_zero else 0,
    }

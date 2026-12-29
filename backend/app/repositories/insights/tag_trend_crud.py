from typing import List

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.model import Tag, TransactionTag
from app.repositories.entries import entries


def get_tag_trend(db: Session, ledger_id: int, tag_ids: List[int]) -> dict:
    """Income and expense of the transactions with any of these tags, by tag
    and by category. Each amount is the larger of the two sides.

    A transaction with two of the tags is in both tag rows, but once in the
    category rows and once in the total.
    """
    e = entries(ledger_id)
    sums = (
        func.coalesce(func.sum(e.c.income), 0).label("income"),
        func.coalesce(func.sum(e.c.expense), 0).label("expense"),
    )
    tagged = e.c.transaction_id.in_(
        select(TransactionTag.transaction_id).where(TransactionTag.tag_id.in_(tag_ids))
    )

    by_tag = db.execute(
        select(Tag.name, *sums)
        .select_from(e)
        .join(TransactionTag, TransactionTag.transaction_id == e.c.transaction_id)
        .join(Tag, Tag.tag_id == TransactionTag.tag_id)
        .where(Tag.tag_id.in_(tag_ids))
        .group_by(Tag.tag_id, Tag.name)
    ).all()
    by_category = db.execute(
        select(e.c.category.label("name"), *sums)
        .where(tagged, e.c.category_id.is_not(None))
        .group_by(e.c.category)
    ).all()
    total = db.execute(select(*sums).where(tagged)).one()

    def largest_first(rows):
        return sorted(rows, key=lambda row: (-row["amount"], row.get("tag") or row.get("category")))

    return {
        "tag_breakdown": largest_first(
            {"tag": row.name, "amount": max(row.income, row.expense, 0)} for row in by_tag
        ),
        "category_breakdown": largest_first(
            {
                "category": row.name,
                "amount": max(row.income, row.expense),
                "type": "income" if row.income > row.expense else "expense",
            }
            for row in by_category
            if max(row.income, row.expense) > 0
        ),
        "summary": {"total_amount": max(total.income, total.expense, 0)},
    }

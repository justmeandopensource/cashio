"""What counts as income and as an expense. The one definition, for every
report that adds up money.

An entry is one categorised amount: the transaction itself, or each split row
of a split transaction (the parent then has no category of its own). The
category decides the side, not the direction of the money: a refund, booked as
a credit in an expense category, lowers the expense.

Uncategorised entries are neither. That is what keeps out transfers, fund
trades and asset trades, whose own amounts never have a category, while the
fee split of a transfer and the charge of a fund trade do count.
"""

from sqlalchemy import and_, case, func, or_, select

from app.models.model import Account, Category, Transaction, TransactionSplit


def entries(ledger_id: int):
    """A subquery with one row per entry of the ledger."""
    t, s, c = Transaction, TransactionSplit, Category
    credit = case((t.is_split, s.credit), else_=t.credit)
    debit = case((t.is_split, s.debit), else_=t.debit)
    return (
        select(
            t.transaction_id,
            t.date,
            t.account_id,
            Account.name.label("account"),
            func.nullif(func.trim(Account.owner), "").label("owner"),
            func.nullif(func.trim(t.store), "").label("store"),
            func.nullif(func.trim(t.location), "").label("location"),
            t.notes,
            s.notes.label("split_notes"),
            c.category_id,
            c.name.label("category"),
            c.parent_category_id,
            c.type.label("category_type"),
            case((c.type == "expense", debit - credit), else_=0).label("expense"),
            case((c.type == "income", credit - debit), else_=0).label("income"),
            # an ordinary row without a category, not a transfer or a trade
            and_(
                c.category_id.is_(None),
                ~or_(t.is_transfer, t.is_mf_transaction, t.is_asset_transaction),
            ).label("uncategorised"),
        )
        .join(Account, Account.account_id == t.account_id)
        .outerjoin(s, and_(t.is_split, s.transaction_id == t.transaction_id))
        .outerjoin(c, c.category_id == case((t.is_split, s.category_id), else_=t.category_id))
        .where(Account.ledger_id == ledger_id)
        .subquery("entries")
    )


def with_descendants(category_id: int):
    """Ids of a category and of everything below it."""
    tree = select(Category.category_id).where(Category.category_id == category_id).cte("tree", recursive=True)
    tree = tree.union(select(Category.category_id).where(Category.parent_category_id == tree.c.category_id))
    return select(tree.c.category_id)

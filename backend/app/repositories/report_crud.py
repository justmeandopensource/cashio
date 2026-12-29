from fastapi import HTTPException, status
from sqlalchemy import Date, Integer, cast, extract, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.models.model import Account, Category, Ledger, Tag, TransactionTag
from app.repositories.entries import entries
from app.schemas.report_schema import ReportFilters


def _tagged(names):
    """Ids of the transactions with one of these tags."""
    return (
        select(TransactionTag.transaction_id)
        .join(Tag, Tag.tag_id == TransactionTag.tag_id)
        .where(func.lower(Tag.name).in_(names))
    )


def _with_descendants(category_id: int):
    tree = select(Category.category_id).where(Category.category_id == category_id).cte("tree", recursive=True)
    tree = tree.union(select(Category.category_id).where(Category.parent_category_id == tree.c.category_id))
    return select(tree.c.category_id)


def _conditions(db: Session, ledger: Ledger, e, f: ReportFilters) -> list:
    def refuse_unknown(found, what: str) -> None:
        if found is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")

    conditions = []
    if f.from_date and f.to_date and f.from_date > f.to_date:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "from_date is after to_date.")
    if f.from_date:
        conditions.append(cast(e.c.date, Date) >= f.from_date)
    if f.to_date:
        conditions.append(cast(e.c.date, Date) <= f.to_date)
    if f.category_type:
        conditions.append(e.c.category_type == f.category_type)
    if f.category_id is not None:
        refuse_unknown(db.scalar(select(Category.category_id).where(
            Category.category_id == f.category_id, Category.user_id == ledger.user_id)), "Category")
        conditions.append(e.c.category_id.in_(_with_descendants(f.category_id)))
    if f.account_id is not None:
        refuse_unknown(db.scalar(select(Account.account_id).where(
            Account.account_id == f.account_id, Account.ledger_id == ledger.ledger_id)), "Account")
        conditions.append(e.c.account_id == f.account_id)
    if f.owner is not None:
        conditions.append(func.lower(e.c.owner) == f.owner.strip().lower())
    for column, wanted in ((e.c.store, f.store), (e.c.location, f.location)):
        if wanted is None:
            continue
        if f.match == "contains":
            conditions.append(column.icontains(wanted.strip(), autoescape=True))
        else:
            conditions.append(func.lower(column) == wanted.strip().lower())
    names = {name.strip().lower() for name in f.tags}
    if names and f.tags_match == "any":
        conditions.append(e.c.transaction_id.in_(_tagged(names)))
    elif names:
        conditions += [e.c.transaction_id.in_(_tagged([name])) for name in sorted(names)]
    if f.search_text:
        conditions.append(or_(
            e.c.notes.icontains(f.search_text, autoescape=True),
            e.c.split_notes.icontains(f.search_text, autoescape=True),
        ))
    return conditions


def build_report(db: Session, ledger: Ledger, f: ReportFilters) -> dict:
    e = entries(ledger.ledger_id)
    conditions = _conditions(db, ledger, e, f)
    counted = e.c.category_type.is_not(None)
    amounts = (
        func.coalesce(func.sum(e.c.expense), 0).label("expense"),
        func.coalesce(func.sum(e.c.income), 0).label("income"),
        func.count().filter(counted).label("entries"),
    )

    totals = db.execute(
        select(*amounts, func.count().filter(e.c.uncategorised).label("uncategorised")).where(*conditions)
    ).one()

    # A category without a parent stands for itself, so the rows add up.
    parent = aliased(Category)
    parent_id = func.coalesce(parent.category_id, e.c.category_id)
    columns = {
        "year": {"year": cast(extract("year", e.c.date), Integer)},
        "month": {"month": func.to_char(e.c.date, "YYYY-MM")},
        "category": {"category": e.c.category, "category_id": e.c.category_id},
        "parent_category": {
            "parent_category": func.coalesce(parent.name, e.c.category),
            "parent_category_id": parent_id,
        },
        "store": {"store": e.c.store},
        "location": {"location": e.c.location},
        "tag": {"tag": Tag.name},
        "account": {"account": e.c.account, "account_id": e.c.account_id},
        "owner": {"owner": e.c.owner},
    }
    group_by = list(dict.fromkeys(f.group_by))
    keys = {label: column for name in group_by for label, column in columns[name].items()}
    rows = []
    if keys:
        query = select(*(column.label(label) for label, column in keys.items()), *amounts).select_from(e)
        if "parent_category" in group_by:
            query = query.outerjoin(parent, parent.category_id == e.c.parent_category_id)
        if "tag" in group_by:
            # An entry with two tags is in two rows; one with none is in the null row.
            query = query.outerjoin(
                TransactionTag, TransactionTag.transaction_id == e.c.transaction_id
            ).outerjoin(Tag, Tag.tag_id == TransactionTag.tag_id)
        # Time runs forward; within it the largest amounts come first.
        time = [keys[name] for name in group_by if name in ("year", "month")]
        size = func.abs(func.sum(e.c.expense)) + func.abs(func.sum(e.c.income))
        rows = db.execute(
            query.where(*conditions, counted)
            .group_by(*keys.values())
            .order_by(*time, size.desc(), *keys.values())
            .limit(f.limit + 1)
        ).mappings().all()

    return {
        "rows": [
            {
                "group": {label: row[label] for label in keys},
                "expense": row["expense"],
                "income": row["income"],
                "entries": row["entries"],
            }
            for row in rows[: f.limit]
        ],
        "truncated": len(rows) > f.limit,
        "totals": {"expense": totals.expense, "income": totals.income, "entries": totals.entries},
        "uncategorised_entries": totals.uncategorised,
    }

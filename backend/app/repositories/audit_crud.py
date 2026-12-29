from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.model import APIToken, AuditLog


def _header(db: Session, row: AuditLog) -> dict:
    """What all rows of a request have in common."""
    token = db.get(APIToken, row.api_token_id) if row.api_token_id else None
    return {
        "request_id": row.request_id,
        "at": row.at,
        "actor": row.actor,
        "api_token_id": row.api_token_id,
        "api_token_name": token.name if token else None,
        "ledger_id": row.ledger_id,
        "operation": row.operation,
    }


def list_requests(
    db: Session,
    user_id: int,
    *,
    ledger_id: int | None = None,
    table: str | None = None,
    row_id: int | None = None,
    before_id: int | None = None,
    limit: int,
) -> dict:
    """The user's requests that changed something, newest first. The filters
    pick requests; each is then listed with everything it changed."""
    matching = select(AuditLog.request_id).where(
        AuditLog.user_id == user_id, AuditLog.request_id.is_not(None)
    )
    if ledger_id is not None:
        matching = matching.where(AuditLog.ledger_id == ledger_id)
    if table is not None:
        matching = matching.where(AuditLog.table_name == table)
    if row_id is not None:
        matching = matching.where(AuditLog.row_pk == row_id)

    # A request's place is its last row. One more than asked for, to know
    # whether there is another page.
    last_id = func.max(AuditLog.audit_id)
    page = (
        select(AuditLog.request_id, last_id)
        .where(AuditLog.request_id.in_(matching))
        .group_by(AuditLog.request_id)
        .order_by(last_id.desc())
        .limit(limit + 1)
    )
    if before_id is not None:
        page = page.having(last_id < before_id)
    found = db.execute(page).all()
    more, found = len(found) > limit, found[:limit]

    rows: dict[UUID, list[AuditLog]] = {request_id: [] for request_id, _ in found}
    for row in db.scalars(
        select(AuditLog).where(AuditLog.request_id.in_(rows)).order_by(AuditLog.audit_id)
    ):
        rows[row.request_id].append(row)

    entries = []
    for request_rows in rows.values():
        changes: dict[tuple[str, str], list[int]] = {}
        for row in request_rows:
            ids = changes.setdefault((row.table_name, row.action), [])
            if row.row_pk not in ids:
                ids.append(row.row_pk)
        entries.append(_header(db, request_rows[0]) | {
            "changes": [
                {"table": name, "action": action, "row_ids": ids}
                for (name, action), ids in changes.items()
            ]
        })
    return {"entries": entries, "next_before_id": found[-1][1] if more else None}


def get_request(db: Session, user_id: int, request_id: UUID) -> dict | None:
    """Every row change of one request, in the order they were made."""
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.user_id == user_id, AuditLog.request_id == request_id)
        .order_by(AuditLog.audit_id)
    ).all()
    if not rows:
        return None
    return _header(db, rows[0]) | {
        "changes": [
            {"table": row.table_name, "row_id": row.row_pk, "action": row.action,
             "before": row.before, "after": row.after}
            for row in rows
        ]
    }

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database.connection import Base, get_db
from app.repositories import audit_crud
from app.schemas import audit_schema, user_schema
from app.security.user_security import get_current_user

audit_router = APIRouter(prefix="/audit", tags=["audit"])


@audit_router.get("", response_model=audit_schema.AuditList)
def list_changes(
    ledger_id: int | None = Query(default=None, description="Requests made in this ledger"),
    table: str | None = Query(default=None, description="Requests that changed this table, e.g. transactions"),
    row_id: int | None = Query(default=None, description="With table: requests that changed this row"),
    before_id: int | None = Query(default=None, description="next_before_id of the previous page"),
    limit: int = Query(default=20, ge=1, le=200),
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """What was changed, one entry per request, newest first.

    Lists the caller's own requests. NAV updates are not logged. Changes made
    outside the API (migrations, SQL) are only in the audit_log table.
    """
    if table is not None and table not in Base.metadata.tables:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unknown table: {table}.")
    if row_id is not None and table is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "row_id needs table.")
    return audit_crud.list_requests(
        db, user.user_id, ledger_id=ledger_id, table=table, row_id=row_id,
        before_id=before_id, limit=limit,
    )


@audit_router.get("/{request_id}", response_model=audit_schema.AuditDetail)
def get_change(
    request_id: UUID,
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Every row one request changed, with the values before and after."""
    found = audit_crud.get_request(db, user.user_id, request_id)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No changes found for this request.")
    return found

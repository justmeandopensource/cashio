from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.dependencies import get_validated_ledger
from app.repositories import resolve_crud
from app.schemas import resolve_schema, user_schema
from app.security.user_security import get_current_user

resolve_router = APIRouter(tags=["resolve"])


@resolve_router.get("/resolve", response_model=resolve_schema.Resolution)
def resolve(
    kind: resolve_schema.Kind,
    q: str = Query(min_length=1, max_length=200, description="A name, part of one, or an id"),
    ledger_id: int | None = Query(
        default=None, description="Needed for an account, fund, store or location"
    ),
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Find the record a person means by a name.

    `match` is set when exactly one fits. Otherwise `candidates` has those that
    fit, or with `found_by: "similar"` the closest names to suggest.
    Always 200: finding nothing is an answer.
    """
    if kind in resolve_crud.LEDGER_KINDS:
        if ledger_id is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"ledger_id is needed for kind={kind.value}."
            )
        get_validated_ledger(ledger_id, user, db)
    return resolve_crud.resolve(db, user.user_id, ledger_id, kind, q)

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.dependencies import get_validated_ledger
from app.models.model import Ledger
from app.schemas import integrity_schema
from app.services.integrity_service import build_integrity_report

integrity_router = APIRouter(prefix="/ledger", tags=["integrity"])


@integrity_router.get(
    "/{ledger_id}/integrity",
    response_model=integrity_schema.IntegrityReport,
)
def get_integrity_report(
    ledger_id: int,
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    """Read-only integrity report for the ledger.

    Recomputes account balances, fund and physical-asset counters from their
    rows and checks transfer pairs, split sums, MF/asset cash legs, links and
    ownership. Writes nothing. `ok` is true when there are no errors.
    """
    # Use ledger_id, not ledger: the report ends the session's transaction,
    # which expires the ORM object.
    return build_integrity_report(db, ledger_id)

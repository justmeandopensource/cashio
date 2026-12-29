from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.dependencies import get_validated_ledger
from app.models.model import Ledger
from app.repositories import report_crud
from app.schemas import report_schema

report_router = APIRouter(prefix="/ledger", tags=["report"])


@report_router.get("/{ledger_id}/report", response_model=report_schema.Report)
def get_report(
    filters: Annotated[report_schema.ReportFilters, Query()],
    ledger: Ledger = Depends(get_validated_ledger),
    db: Session = Depends(get_db),
):
    """Income and expense of the ledger, filtered and grouped.

    Counts every categorised amount, split by split, net of refunds. Transfers,
    fund trades and asset trades do not count, but their fees and charges do.
    Grouped by tag, a transaction with two tags is in two rows, so the rows can
    add up to more than `totals`.
    """
    return report_crud.build_report(db, ledger, filters)

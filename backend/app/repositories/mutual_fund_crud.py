from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func
from fastapi import HTTPException, status

from app.models.model import Amc, MutualFund
from app.database.unit_of_work import flush_and_expire
from app.repositories.locks import lock_counters, require_locked
from app.schemas import mutual_funds_schema


def _refuse_foreign_amc(db: Session, ledger_id: int, amc_id) -> None:
    """400 unless amc_id is an AMC in this ledger. Writes nothing."""
    found = (
        db.query(Amc.amc_id)
        .filter(Amc.amc_id == amc_id, Amc.ledger_id == ledger_id)
        .first()
    )
    if found is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Invalid amc_id {amc_id}: AMC not found in this ledger. "
                "Nothing was changed."
            ),
        )


def create_mutual_fund(
    db: Session, ledger_id: int, fund: mutual_funds_schema.MutualFundCreate
) -> MutualFund:
    """Create a new mutual fund for a ledger. The AMC must be in the same ledger."""
    _refuse_foreign_amc(db, ledger_id, fund.amc_id)
    try:
        db_fund = MutualFund(
            ledger_id=ledger_id,
            amc_id=fund.amc_id,
            name=fund.name,
            plan=fund.plan,
            code=fund.code,
            owner=fund.owner,
            asset_class=fund.asset_class,
            asset_sub_class=fund.asset_sub_class,
            notes=fund.notes,
        )



        db.add(db_fund)
        db.commit()
        db.refresh(db_fund)
        return db_fund
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Mutual fund with name '{fund.name}' already exists in this ledger",
        )


def get_mutual_funds_by_ledger_id(db: Session, ledger_id: int) -> list[MutualFund]:
    """Get all mutual funds for a ledger."""
    return (
        db.query(MutualFund)
        .filter(MutualFund.ledger_id == ledger_id)
        .all()
    )


def get_mutual_fund_by_id(db: Session, mutual_fund_id: int) -> MutualFund | None:
    """Get a mutual fund by ID."""
    return db.query(MutualFund).filter(MutualFund.mutual_fund_id == mutual_fund_id).first()


def update_mutual_fund(
    db: Session, mutual_fund_id: int, fund_update: mutual_funds_schema.MutualFundUpdate
) -> MutualFund:
    """Update a mutual fund."""
    db_fund = db.query(MutualFund).filter(MutualFund.mutual_fund_id == mutual_fund_id).first()
    if not db_fund:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mutual fund not found"
        )

    update_data = fund_update.model_dump(exclude_unset=True)
    if not update_data:
        return db_fund
    new_amc = update_data.get("amc_id")
    if new_amc is not None and new_amc != db_fund.amc_id:
        _refuse_foreign_amc(db, db_fund.ledger_id, new_amc)  # type: ignore[arg-type]

    try:
        for field, value in update_data.items():
            setattr(db_fund, field, value)
        db_fund.updated_at = datetime.now(timezone.utc)  # type: ignore[reportAttributeAccessIssue]
        db.commit()
        db.refresh(db_fund)
        return db_fund
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Mutual fund with name '{fund_update.name}' already exists in this ledger",
        )


def update_mutual_fund_nav(
    db: Session, mutual_fund_id: int, nav_update: mutual_funds_schema.MutualFundNavUpdate
) -> MutualFund:
    """Update the latest NAV for a mutual fund and recalculate current value."""
    db_fund = lock_counters(db, fund_ids=[mutual_fund_id]).funds.get(mutual_fund_id)
    if not db_fund:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mutual fund not found"
        )

    nav_decimal = Decimal(str(nav_update.latest_nav))
    db_fund.latest_nav = nav_decimal  # type: ignore
    db_fund.last_nav_update = datetime.now(timezone.utc)  # type: ignore
    db_fund.current_value = db_fund.total_units * nav_decimal  # type: ignore
    db_fund.updated_at = datetime.now(timezone.utc)  # type: ignore

    flush_and_expire(db)
    return db_fund


def apply_fund_change(fund: MutualFund, units_change: Decimal, cost_change: Decimal) -> None:
    """Move a fund's units and invested cash by one trade, or take a trade back out.

    The average cost is always total_invested_cash / total_units. It is never
    worked out from the stored average, whose 4-decimal rounding would pile up.
    The caller holds the fund's lock (``lock_counters``).
    """
    require_locked(fund)
    units = fund.total_units + units_change
    if units < 0:  # type: ignore[reportGeneralTypeIssues]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Insufficient units for transaction",
        )
    fund.total_units = units  # type: ignore[reportAttributeAccessIssue]
    fund.total_invested_cash += cost_change  # type: ignore[reportAttributeAccessIssue]
    fund.average_cost_per_unit = (  # type: ignore[reportAttributeAccessIssue]
        fund.total_invested_cash / units if units > 0 else Decimal("0")  # type: ignore
    )
    fund.current_value = units * fund.latest_nav  # type: ignore[reportAttributeAccessIssue]
    fund.updated_at = datetime.now(timezone.utc)  # type: ignore[reportAttributeAccessIssue]





def bulk_update_mutual_fund_navs(
    db: Session, nav_updates: list[mutual_funds_schema.BulkNavUpdateItem]
) -> list[int]:
    """Bulk update NAV for multiple mutual funds.

    Args:
        nav_updates: List of BulkNavUpdateItem objects

    Returns:
        List of mutual_fund_ids that were successfully updated

    Does not commit: a caller outside a request (the nightly job) must.
    """
    updated_ids = []
    funds = lock_counters(db, fund_ids=[u.mutual_fund_id for u in nav_updates]).funds

    for update_data in nav_updates:
        try:
            mutual_fund_id = update_data.mutual_fund_id
            latest_nav = update_data.latest_nav
            nav_date_str = update_data.nav_date

            # Convert nav_date string to datetime object
            nav_date = datetime.strptime(nav_date_str, "%d-%m-%Y").replace(tzinfo=timezone.utc)

            db_fund = funds.get(mutual_fund_id)
            if not db_fund:
                continue  # Skip if fund not found

            # Update NAV and recalculate current value
            db_fund.latest_nav = latest_nav
            db_fund.last_nav_update = nav_date
            db_fund.current_value = db_fund.total_units * latest_nav
            db_fund.updated_at = datetime.now(timezone.utc)

            updated_ids.append(mutual_fund_id)

        except (KeyError, ValueError, TypeError):
            # Skip invalid update data
            continue

    db.flush()

    return updated_ids


def get_mutual_fund_plan_suggestions(
    db: Session, ledger_id: int, search_text: str
) -> list[str]:
    """Get distinct plan suggestions matching the search text."""
    results = (
        db.query(MutualFund.plan)
        .filter(MutualFund.ledger_id == ledger_id)
        .filter(MutualFund.plan.isnot(None))
        .filter(MutualFund.plan != "")
        .filter(MutualFund.plan.ilike(f"%{search_text}%"))
        .distinct()
        .limit(10)
        .all()
    )
    return [r[0] for r in results if r[0]]


def get_mutual_fund_owner_suggestions(
    db: Session, ledger_id: int, search_text: str
) -> list[str]:
    """Get distinct owner suggestions matching the search text."""
    results = (
        db.query(MutualFund.owner)
        .filter(MutualFund.ledger_id == ledger_id)
        .filter(MutualFund.owner.isnot(None))
        .filter(MutualFund.owner != "")
        .filter(MutualFund.owner.ilike(f"%{search_text}%"))
        .distinct()
        .limit(10)
        .all()
    )
    return [r[0] for r in results if r[0]]


def delete_mutual_fund(db: Session, mutual_fund_id: int) -> None:
    """Delete a mutual fund if it has zero units."""
    db_fund = lock_counters(db, fund_ids=[mutual_fund_id], for_delete=True).funds.get(
        mutual_fund_id
    )
    if not db_fund:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mutual fund not found"
        )

    # Check if fund has any units
    if db_fund.total_units != 0:  # type: ignore[reportGeneralTypeIssues]
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete mutual fund with remaining units. Redeem all units first.",
        )

    db.delete(db_fund)
    db.flush()

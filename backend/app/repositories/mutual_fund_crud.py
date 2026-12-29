from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func, or_
from fastapi import HTTPException, status

from app.models.model import Amc, MfTransaction, MutualFund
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
        flush_and_expire(db)
        return db_fund
    except IntegrityError:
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
        flush_and_expire(db)
        return db_fund
    except IntegrityError:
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


def nav_from_item(item: mutual_funds_schema.BulkNavUpdateItem) -> tuple[Decimal, datetime]:
    """The NAV and date of a bulk item as they are stored; ValueError when unusable."""
    nav = Decimal(str(item.latest_nav)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if nav <= 0:
        raise ValueError("the NAV must be greater than 0 after rounding to 4 decimals")
    try:
        date = datetime.strptime(item.nav_date, "%d-%m-%Y")
    except ValueError:
        raise ValueError(f"nav_date must be DD-MM-YYYY, not '{item.nav_date}'") from None
    return nav, date.replace(tzinfo=timezone.utc)


def bulk_update_mutual_fund_navs(
    db: Session, nav_updates: list[mutual_funds_schema.BulkNavUpdateItem]
) -> list[int]:
    """Set the NAV of several funds, all or none: 400 names the first unusable item.

    Returns the ids updated. A fund that no longer exists is left out, so a
    caller that must have them all compares the ids. Does not commit: a caller
    outside a request (the nightly job) must.
    """
    parsed = {}
    for item in nav_updates:
        try:
            if item.mutual_fund_id in parsed:
                raise ValueError("it is listed more than once")
            parsed[item.mutual_fund_id] = nav_from_item(item)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Mutual fund {item.mutual_fund_id}: {e}. Nothing was changed.",
            )

    funds = lock_counters(db, fund_ids=list(parsed)).funds
    updated_ids = []
    for mutual_fund_id, (nav, nav_date) in parsed.items():
        db_fund = funds.get(mutual_fund_id)
        if not db_fund:
            continue
        db_fund.latest_nav = nav  # type: ignore
        db_fund.last_nav_update = nav_date  # type: ignore
        db_fund.current_value = db_fund.total_units * nav  # type: ignore
        db_fund.updated_at = datetime.now(timezone.utc)  # type: ignore
        updated_ids.append(mutual_fund_id)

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
    """Delete a mutual fund that has no units and no transactions."""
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

    history = (
        db.query(func.count(MfTransaction.mf_transaction_id))
        .filter(
            or_(
                MfTransaction.mutual_fund_id == mutual_fund_id,
                MfTransaction.target_fund_id == mutual_fund_id,
            )
        )
        .scalar()
    )
    if history:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Cannot delete mutual fund with history: {history} "
                f"transaction{'s' if history != 1 else ''} would be lost. Nothing was changed."
            ),
        )

    db.delete(db_fund)
    db.flush()

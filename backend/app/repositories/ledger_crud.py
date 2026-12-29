from datetime import datetime
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from typing import Optional

from app.database.unit_of_work import flush_and_expire
from app.models.model import Ledger, User
from app.repositories.user_crud import get_user_by_username
from app.schemas.ledger_schema import LedgerCreate, LedgerUpdate


def create_ledger(db: Session, user_id: int, ledger: LedgerCreate):
    existing_ledger = (
        db.query(Ledger)
        .filter(Ledger.user_id == user_id, Ledger.name == ledger.name)
        .first()
    )

    if existing_ledger:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ledger name already exists",
        )

    db_ledger = Ledger(
        user_id=user_id,
        name=ledger.name,
        currency_symbol=ledger.currency_symbol,
        description=ledger.description,
        notes=ledger.notes,
        nav_service_type=ledger.nav_service_type,
    )

    db.add(db_ledger)
    db.flush()  # assigns ledger_id

    # Auto-set as default ledger if user has no default set
    db_user = db.query(User).filter(User.user_id == user_id).first()
    if db_user and db_user.default_ledger_id is None:
        db_user.default_ledger_id = db_ledger.ledger_id

    flush_and_expire(db)
    return db_ledger


def get_ledgers_by_username(db: Session, username: str):
    user = get_user_by_username(db, username)
    if not user:
        return []
    return db.query(Ledger).filter(Ledger.user_id == user.user_id).all()


def get_ledger_by_id(db: Session, ledger_id: int) -> Optional[Ledger]:
    return db.query(Ledger).filter(Ledger.ledger_id == ledger_id).first()


def update_ledger(
    db: Session, ledger_id: int, user_id: int, ledger_update: LedgerUpdate
):
    db_ledger = (
        db.query(Ledger)
        .filter(Ledger.ledger_id == ledger_id, Ledger.user_id == user_id)
        .first()
    )

    if not db_ledger:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Ledger not found"
        )

    if ledger_update.name is not None:
        # Check if the new name already exists for the user's other ledgers
        existing_ledger_with_name = (
            db.query(Ledger)
            .filter(
                Ledger.user_id == user_id,
                Ledger.name == ledger_update.name,
                Ledger.ledger_id != ledger_id,
            )
            .first()
        )
        if existing_ledger_with_name:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ledger name already exists for this user",
            )
        db_ledger.name = ledger_update.name

    if ledger_update.currency_symbol is not None:
        db_ledger.currency_symbol = ledger_update.currency_symbol

    if ledger_update.description is not None:
        db_ledger.description = ledger_update.description

    if ledger_update.notes is not None:
        db_ledger.notes = ledger_update.notes

    if ledger_update.nav_service_type is not None:
        db_ledger.nav_service_type = ledger_update.nav_service_type

    db_ledger.updated_at = datetime.now()

    flush_and_expire(db)
    return db_ledger

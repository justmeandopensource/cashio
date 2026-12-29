from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from sqlalchemy.orm import Session
from sqlalchemy import and_
from uuid import UUID
from fastapi import HTTPException, status

from app.models.model import MfTransaction, MutualFund, Transaction, TransactionSplit, Account, Category
from app.repositories import account_crud
from app.repositories.transaction_crud import _money, book_on_account
from app.database.unit_of_work import flush_and_expire
from app.repositories.locks import (lock_counters, lock_mf_transactions,
                                    lock_transactions)
from app.schemas import mutual_funds_schema


_THOUSANDTH = Decimal("0.001")
_COST_ROUNDING = Decimal("0.05")  # as in integrity_service's cost basis check


def _units(value) -> Decimal:
    """Quantise units to the 3 decimals the Numeric(15, 3) columns hold."""
    return Decimal(str(value)).quantize(_THOUSANDTH, rounding=ROUND_HALF_UP)


def round_trade(units, amount) -> tuple[Decimal, Decimal]:
    """A trade's units and amount as they are stored; 400 when either rounds to 0.

    Round once, up front, so the cash leg, its splits, the balance, the record
    and the fund counters all use the same figures.
    """
    units, amount = _units(units), _money(amount)
    if amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Amount must be greater than 0 after rounding to 2 decimals. Nothing was changed.",
        )
    if units <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Units must be greater than 0 after rounding to 3 decimals. Nothing was changed.",
        )
    return units, amount


def _take_units_out(fund: MutualFund, units: Decimal, amount: Decimal) -> tuple[Decimal, Decimal]:
    """Take sold or switched-out units off the fund; return (cost basis, realized gain).

    The cost basis is the units' share of total_invested_cash. It is rounded
    to the 2 decimals the record stores before the fund moves by it, so
    deleting the record puts back exactly what was taken. Taking every unit
    out leaves exactly 0 invested.
    """
    from app.repositories.mutual_fund_crud import apply_fund_change

    invested = fund.total_invested_cash
    everything = units == fund.total_units
    cost_basis = _money(invested if everything else invested * units / fund.total_units)
    realized_gain = amount - cost_basis
    apply_fund_change(fund, -units, -invested if everything else -cost_basis)  # type: ignore
    fund.total_realized_gain += realized_gain  # type: ignore
    return cost_basis, realized_gain


def _set_nav_from_trade(fund: MutualFund, nav: Decimal, when: datetime) -> None:
    fund.latest_nav = nav  # type: ignore
    fund.last_nav_update = when  # type: ignore
    fund.current_value = fund.total_units * nav  # type: ignore


def create_mf_transaction(
    db: Session, ledger_id: int, transaction_data: mutual_funds_schema.MfTransactionCreate
) -> MfTransaction:
    """Create a new MF transaction and associated financial transaction."""
    from app.repositories.mutual_fund_crud import apply_fund_change, get_mutual_fund_by_id

    # Validate mutual fund exists and belongs to ledger
    fund = get_mutual_fund_by_id(db, transaction_data.mutual_fund_id)
    if not fund or fund.ledger_id != ledger_id:  # type: ignore
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mutual fund not found"
        )
    # Only the switch endpoint links rows, after creating both sides (and it
    # checks both funds are in the ledger). A client-supplied link could point
    # into another ledger, and deleting this row would then delete that one.
    if transaction_data.linked_transaction_id is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "linked_transaction_id cannot be set; switches are linked by "
                f"POST /ledger/{ledger_id}/mf-transaction/switch. Nothing was changed."
            ),
        )
    if (
        transaction_data.transaction_type in ("buy", "sell")
        and transaction_data.target_fund_id is not None
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "target_fund_id is only for switches; use "
                f"POST /ledger/{ledger_id}/mf-transaction/switch. Nothing was changed."
            ),
        )

    units, amount_excluding_charges = round_trade(
        transaction_data.units, transaction_data.amount_excluding_charges
    )
    other_charges = _money(transaction_data.other_charges)
    nav_per_unit = amount_excluding_charges / units
    total_amount = amount_excluding_charges  # buy and sell add or take off the charges
    financial_transaction_id = None
    realized_gain = None
    cost_basis_of_units_sold = None

    if transaction_data.transaction_type in ["buy", "sell", "switch_out", "switch_in"]:
        if transaction_data.transaction_type in ["buy", "sell"]:
            if not transaction_data.account_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Account ID required for buy/sell transactions",
                )
            account = account_crud.get_account_by_id(db, transaction_data.account_id)
            if not account or account.ledger_id != ledger_id:  # type: ignore
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Account not found"
                )
            if other_charges < 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Other charges cannot be negative",
                )

            # Validate expense category if charges are present
            if other_charges > 0 and not transaction_data.expense_category_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Expense category is required when other charges are present",
                )

            if transaction_data.transaction_type == "buy":
                total_amount = amount_excluding_charges + other_charges
            else:  # sell
                total_amount = amount_excluding_charges - other_charges
                if total_amount <= 0:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"Charges ({other_charges}) must be less than the sale amount "
                            f"({amount_excluding_charges}). Nothing was changed."
                        ),
                    )

            fund = _lock_for_trade(db, transaction_data)

            # Validate sufficient units for sell transactions BEFORE creating financial transactions
            if transaction_data.transaction_type == "sell":
                if fund.total_units < units:  # type: ignore
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Insufficient units in fund. Available: {fund.total_units}, Requested: {units}",
                    )

            # Create single financial transaction (with splits if charges exist)
            has_charges = other_charges > 0
            financial_transaction_notes = ""
            if transaction_data.transaction_type == "buy":
                financial_transaction_notes = f"MF Buy: {fund.name} {units:.3f} units at NAV {nav_per_unit:.4f}"
            elif transaction_data.transaction_type == "sell":
                financial_transaction_notes = f"MF Sell: {fund.name} {units:.3f} units at NAV {nav_per_unit:.4f}"

            # Validate expense category if charges exist
            if has_charges:
                category = db.query(Category).filter(
                    Category.category_id == transaction_data.expense_category_id,
                    Category.user_id == fund.ledger.user_id,
                    Category.type == "expense",
                    Category.is_group.is_(False),
                ).first()
                if not category:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            "Invalid expense category for charges: use one of "
                            "your expense categories (not a group)"
                        ),
                    )

            if transaction_data.transaction_type == "buy":
                # BUY: total debit = amount + charges
                transaction_debit = amount_excluding_charges + other_charges
                transaction_credit = Decimal("0")
            else:
                # SELL: net credit = amount - charges
                transaction_credit = amount_excluding_charges - other_charges
                transaction_debit = Decimal("0")

            financial_transaction = Transaction(
                account_id=transaction_data.account_id,
                credit=transaction_credit,
                debit=transaction_debit,
                date=transaction_data.transaction_date,
                notes=financial_transaction_notes,
                is_mf_transaction=True,
                is_split=has_charges,
            )
            db.add(financial_transaction)
            db.flush()
            financial_transaction_id = financial_transaction.transaction_id

            # Create splits if charges exist
            if has_charges:
                if transaction_data.transaction_type == "buy":
                    # Split 1: MF purchase amount
                    db.add(TransactionSplit(
                        transaction_id=financial_transaction_id,
                        category_id=None,
                        credit=Decimal("0"),
                        debit=amount_excluding_charges,
                        notes="MF purchase",
                    ))
                    # Split 2: Charges
                    db.add(TransactionSplit(
                        transaction_id=financial_transaction_id,
                        category_id=transaction_data.expense_category_id,
                        credit=Decimal("0"),
                        debit=other_charges,
                        notes="Charges",
                    ))
                else:
                    # Split 1: MF redemption amount
                    db.add(TransactionSplit(
                        transaction_id=financial_transaction_id,
                        category_id=None,
                        credit=amount_excluding_charges,
                        debit=Decimal("0"),
                        notes="MF redemption",
                    ))
                    # Split 2: Charges
                    db.add(TransactionSplit(
                        transaction_id=financial_transaction_id,
                        category_id=transaction_data.expense_category_id,
                        credit=Decimal("0"),
                        debit=other_charges,
                        notes="Charges",
                    ))

            # Update account balance once with total/net amount
            book_on_account(account, transaction_credit, transaction_debit)

            # Update the fund. external_cash_invested leaves switches out, so a
            # sell of units that came from a switch must not take it below 0.
            if transaction_data.transaction_type == "buy":
                realized_gain = cost_basis_of_units_sold = Decimal("0")
                apply_fund_change(fund, units, amount_excluding_charges)
                fund.external_cash_invested += amount_excluding_charges  # type: ignore
            else:
                cost_basis_of_units_sold, realized_gain = _take_units_out(
                    fund, units, amount_excluding_charges
                )
                fund.external_cash_invested -= min(  # type: ignore
                    cost_basis_of_units_sold, fund.external_cash_invested
                )
            _set_nav_from_trade(fund, nav_per_unit, transaction_data.transaction_date)

        elif transaction_data.transaction_type == "switch_out":
            if not transaction_data.target_fund_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Target fund ID required for switch_out transactions",
                )
            target_fund = get_mutual_fund_by_id(db, transaction_data.target_fund_id)
            if not target_fund or target_fund.ledger_id != ledger_id:  # type: ignore
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Target fund not found"
                )
            if transaction_data.target_fund_id == transaction_data.mutual_fund_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot switch to the same fund",
                )
            fund = _lock_for_trade(db, transaction_data)
            # Use exact comparison since we now use Decimal arithmetic
            if fund.total_units < units:  # type: ignore
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient units in source fund. Available: {fund.total_units}, Requested: {units}",
                )

            cost_basis_of_units_sold, realized_gain = _take_units_out(
                fund, units, amount_excluding_charges
            )
            _set_nav_from_trade(fund, nav_per_unit, transaction_data.transaction_date)

        elif transaction_data.transaction_type == "switch_in":
            if not transaction_data.target_fund_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Source fund ID required for switch_in transactions",
                )
            source_fund = get_mutual_fund_by_id(db, transaction_data.target_fund_id)
            if not source_fund or source_fund.ledger_id != ledger_id:  # type: ignore
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Source fund not found"
                )
            if transaction_data.target_fund_id == transaction_data.mutual_fund_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot switch from the same fund",
                )

            fund = _lock_for_trade(db, transaction_data)
            # The units arrive at what they were worth, not at the source's cost.
            cost_basis_of_units_sold = amount_excluding_charges
            apply_fund_change(fund, units, cost_basis_of_units_sold)
            _set_nav_from_trade(fund, nav_per_unit, transaction_data.transaction_date)

    # Create MF transaction record
    db_transaction = MfTransaction(
        ledger_id=ledger_id,
        mutual_fund_id=transaction_data.mutual_fund_id,
        transaction_type=transaction_data.transaction_type,
        units=units,
        nav_per_unit=nav_per_unit,
        total_amount=total_amount,
        amount_excluding_charges=amount_excluding_charges,
        other_charges=other_charges,
        account_id=transaction_data.account_id,
        target_fund_id=transaction_data.target_fund_id,
        financial_transaction_id=financial_transaction_id,
        transaction_date=transaction_data.transaction_date,
        notes=transaction_data.notes,
        linked_transaction_id=transaction_data.linked_transaction_id,
        realized_gain=realized_gain,
        cost_basis_of_units_sold=cost_basis_of_units_sold,
    )
    db.add(db_transaction)
    flush_and_expire(db)

    return db_transaction


def _lock_for_trade(
    db: Session, data: mutual_funds_schema.MfTransactionCreate
) -> MutualFund:
    """Lock the trade's account and funds, and return its own fund as it is now.

    A switch already holds both funds, so there this only looks the fund up.
    """
    fund = lock_counters(
        db,
        account_ids=[data.account_id if data.transaction_type in ("buy", "sell") else None],
        fund_ids=[data.mutual_fund_id, data.target_fund_id],
    ).funds.get(data.mutual_fund_id)
    if fund is None:  # deleted since it was checked
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mutual fund not found"
        )
    return fund


def create_mf_switch(
    db: Session, ledger_id: int, switch_data: mutual_funds_schema.MfSwitchCreate
) -> list[MfTransaction]:
    """Move units from one fund to another: a switch_out row and a switch_in
    row, linked to each other. Returns them in that order."""
    source_id = switch_data.source_mutual_fund_id
    target_id = switch_data.target_mutual_fund_id
    for fund_id, side in ((source_id, "Source"), (target_id, "Target")):
        in_ledger = (
            db.query(MutualFund.mutual_fund_id)
            .filter(MutualFund.mutual_fund_id == fund_id, MutualFund.ledger_id == ledger_id)
            .first()
        )
        if in_ledger is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"{side} mutual fund not found"
            )
    if source_id == target_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot switch to the same fund"
        )
    source_units, source_amount = round_trade(switch_data.source_units, switch_data.source_amount)
    target_units, target_amount = round_trade(switch_data.target_units, switch_data.target_amount)

    lock_counters(db, fund_ids=[source_id, target_id])

    def side(kind, fund_id, other_id, units, amount):
        # No account: a switch moves no cash. create_mf_transaction works out
        # the NAV and the cost basis itself.
        return create_mf_transaction(
            db,
            ledger_id,
            mutual_funds_schema.MfTransactionCreate(
                mutual_fund_id=fund_id,
                transaction_type=kind,
                units=units,
                nav_per_unit=amount / units,
                amount_excluding_charges=amount,
                other_charges=Decimal("0"),
                target_fund_id=other_id,
                transaction_date=switch_data.transaction_date,
                notes=switch_data.notes,
            ),
        )

    switch_out = side("switch_out", source_id, target_id, source_units, source_amount)
    switch_in = side("switch_in", target_id, source_id, target_units, target_amount)
    switch_out.linked_transaction_id = switch_in.mf_transaction_id
    switch_in.linked_transaction_id = switch_out.mf_transaction_id
    flush_and_expire(db)
    return [switch_out, switch_in]


def get_mf_transactions_by_fund_id(
    db: Session, mutual_fund_id: int, limit: int | None = None, offset: int = 0
) -> list[MfTransaction]:
    """The MF transactions of a fund, newest first; all of them without a limit."""
    return (
        db.query(MfTransaction)
        .filter(MfTransaction.mutual_fund_id == mutual_fund_id)
        # The id keeps the pages apart when several have the same date.
        .order_by(MfTransaction.transaction_date.desc(), MfTransaction.mf_transaction_id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )


def get_mf_transactions_by_ledger_id(db: Session, ledger_id: int) -> list[MfTransaction]:
    """Get all MF transactions for a ledger."""
    return (
        db.query(MfTransaction)
        .filter(MfTransaction.ledger_id == ledger_id)
        .order_by(MfTransaction.transaction_date.desc())
        .all()
    )


def get_mf_transaction_by_id(db: Session, mf_transaction_id: int) -> MfTransaction | None:
    """Get an MF transaction by ID."""
    return db.query(MfTransaction).filter(MfTransaction.mf_transaction_id == mf_transaction_id).first()


def update_mf_transaction(
    db: Session, mf_transaction_id: int, update_data: mutual_funds_schema.MfTransactionUpdate
) -> MfTransaction:
    """Update MF transaction notes."""
    db_transaction = lock_mf_transactions(db, [mf_transaction_id]).get(mf_transaction_id)
    if not db_transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="MF transaction not found"
        )

    if update_data.notes is not None:
        db_transaction.notes = update_data.notes  # type: ignore
        # Also update the linked financial transaction if it exists
        # The financial transaction notes are auto-generated and should not be updated here.

    flush_and_expire(db)
    return db_transaction


def _check_cost_after_taking_units_back(fund: MutualFund) -> None:
    """Refuse to delete a buy or switch-in whose cost a later sale has used.

    A sale takes its cost from the average of every unit held at the time. If
    the buy goes afterwards, what is left can be less than 0, or a cost with no
    units. Older records can leave a cent or so of rounding; that is cleared.
    """
    invested, units = fund.total_invested_cash, fund.total_units
    if invested < 0 or (units == 0 and invested != 0):  # type: ignore
        if units == 0 and abs(invested) <= _COST_ROUNDING:  # type: ignore
            fund.total_invested_cash = Decimal("0")  # type: ignore
            return
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Units of this purchase were sold or switched out later, and those "
                "records use its cost. Delete the later records first. Nothing was changed."
            ),
        )


def _take_trade_back(db: Session, fund: MutualFund, row: MfTransaction) -> None:
    """Undo one record's effect on its fund, before the record is deleted."""
    from app.repositories.mutual_fund_crud import apply_fund_change

    cost_basis = row.cost_basis_of_units_sold or Decimal("0")
    if row.transaction_type == "buy":  # type: ignore
        apply_fund_change(fund, -row.units, -row.amount_excluding_charges)  # type: ignore
        _check_cost_after_taking_units_back(fund)
        fund.external_cash_invested -= row.amount_excluding_charges  # type: ignore
    elif row.transaction_type == "switch_in":  # type: ignore
        apply_fund_change(fund, -row.units, -cost_basis)  # type: ignore
        _check_cost_after_taking_units_back(fund)
    else:  # sell, switch_out
        apply_fund_change(fund, row.units, cost_basis)  # type: ignore
        fund.total_realized_gain -= row.realized_gain or Decimal("0")  # type: ignore
        if row.transaction_type == "sell":  # type: ignore
            # Capped so external_cash_invested does not exceed total_invested_cash
            room = fund.total_invested_cash - fund.external_cash_invested
            fund.external_cash_invested += max(Decimal("0"), min(cost_basis, room))  # type: ignore

    if row.transaction_type in ("switch_out", "switch_in"):  # type: ignore
        _revert_nav(db, fund, row)


def _revert_nav(db: Session, fund: MutualFund, row: MfTransaction) -> None:
    """Take a deleted switch's NAV off its fund, unless a newer price replaced it.

    The NAV goes back to the fund's latest remaining record. A NAV set since
    (the nightly update, a manual update or a later trade) is kept.
    """
    if (fund.latest_nav, fund.last_nav_update) != (row.nav_per_unit, row.transaction_date):
        return
    latest = (
        db.query(MfTransaction)
        .filter(
            MfTransaction.mutual_fund_id == fund.mutual_fund_id,
            MfTransaction.mf_transaction_id != row.mf_transaction_id,
        )
        .order_by(MfTransaction.transaction_date.desc(), MfTransaction.mf_transaction_id.desc())
        .first()
    )
    if latest:
        fund.latest_nav = latest.nav_per_unit
        fund.last_nav_update = latest.transaction_date
    else:
        # No record left: the average cost if units are still held, otherwise 0
        fund.latest_nav = fund.average_cost_per_unit
        fund.last_nav_update = None
    fund.current_value = fund.total_units * fund.latest_nav  # type: ignore


def delete_mf_transaction(db: Session, mf_transaction_id: int) -> None:
    """Delete an MF transaction and its linked financial transaction, reversing fund balances.

    Deleting either side of a switch deletes both.
    """
    db_transaction = get_mf_transaction_by_id(db, mf_transaction_id)
    linked_id = db_transaction.linked_transaction_id if db_transaction else None
    rows = lock_mf_transactions(db, [mf_transaction_id, linked_id], for_delete=True)
    db_transaction = rows.get(mf_transaction_id)
    if not db_transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="MF transaction not found"
        )
    legs = lock_transactions(
        db,
        [db_transaction.financial_transaction_id, db_transaction.linked_charge_transaction_id],
        for_delete=True,
    )
    lock_counters(
        db,
        account_ids=[leg.account_id for leg in legs.values()],
        fund_ids=[row.mutual_fund_id for row in rows.values()],
    )

    from app.repositories.mutual_fund_crud import get_mutual_fund_by_id

    fund = get_mutual_fund_by_id(db, db_transaction.mutual_fund_id)  # type: ignore
    if not fund:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Mutual fund not found for transaction"
        )

    _take_trade_back(db, fund, db_transaction)

    # Delete financial transaction and update account balance
    if db_transaction.financial_transaction_id:  # type: ignore
        financial_transaction = db.query(Transaction).filter(Transaction.transaction_id == db_transaction.financial_transaction_id).first()
        if financial_transaction:
            account = financial_transaction.account
            if account:  # type: ignore
                book_on_account(
                    account, financial_transaction.credit, financial_transaction.debit, reverse=True
                )
            db.delete(financial_transaction)

    # Delete linked charge transaction if it exists
    if db_transaction.linked_charge_transaction_id:  # type: ignore
        charge_transaction = db.query(Transaction).filter(Transaction.transaction_id == db_transaction.linked_charge_transaction_id).first()
        if charge_transaction:
            account = charge_transaction.account
            if account:
                book_on_account(
                    account, charge_transaction.credit, charge_transaction.debit, reverse=True
                )
            db.delete(charge_transaction)

    # If it's a switch transaction, delete the linked transaction as well
    if db_transaction.linked_transaction_id:  # type: ignore
        # Find the linked transaction using the linked_transaction_id from the current transaction
        # Same ledger only, so a link into another ledger can never delete there.
        linked_transaction = (
            db.query(MfTransaction)
            .filter(
                MfTransaction.mf_transaction_id == db_transaction.linked_transaction_id,
                MfTransaction.ledger_id == db_transaction.ledger_id,
            )
            .first()
        )
        if linked_transaction:
            linked_fund = get_mutual_fund_by_id(db, linked_transaction.mutual_fund_id)  # type: ignore
            if not linked_fund:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND, detail="Linked mutual fund not found for transaction"
                )

            _take_trade_back(db, linked_fund, linked_transaction)
            db.delete(linked_transaction)

    # Delete MF transaction
    db.delete(db_transaction)
    db.flush()

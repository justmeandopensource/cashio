"""Read-only integrity report for one ledger.

Recomputes the stored counters (account balances, fund and physical-asset
totals) from the rows they summarise and checks the structural invariants the
write code relies on (transfer pairs, split sums, MF/asset cash legs, links,
ownership). Nothing is written: the whole report runs in one REPEATABLE READ
READ ONLY transaction, so every query sees the same snapshot and nothing can
be written. Transfers and MF/asset trades still commit several times per
request, so a report taken while one is in flight can show its half-done
state; re-running clears it.

Severity: an error is wrong money or counters, a row the API can no longer
edit or delete, or a link to another user's or ledger's data. A warning is a
derived or path-dependent difference, a legacy quirk, or a row at risk from a
known bug. See CLAUDE.md, "Integrity report".
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.repositories.transaction_crud import _money
from app.schemas.integrity_schema import (
    IntegrityChecked,
    IntegrityEntity,
    IntegrityFinding,
    IntegrityReport,
    IntegritySummary,
)
from app.version import __version__

MAX_FINDINGS = 500
MAX_LIST = 20
ZERO = Decimal("0")
CENT = Decimal("0.01")


def _num(value) -> Decimal:
    return ZERO if value is None else Decimal(value)


def _json(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in value][:MAX_LIST]
    if isinstance(value, datetime):
        return value.isoformat()
    return value


class _Findings:
    def __init__(self) -> None:
        self.items: list[IntegrityFinding] = []
        self.by_code: Counter = Counter()
        self.errors = 0
        self.warnings = 0

    def add(
        self,
        severity: str,
        code: str,
        etype: str,
        eid,
        message: str,
        *,
        name: Optional[str] = None,
        stored=None,
        expected=None,
        tolerance=None,
        **details,
    ) -> None:
        if severity == "error":
            self.errors += 1
        else:
            self.warnings += 1
        self.by_code[code] += 1
        difference = None
        if stored is not None and expected is not None:
            difference = Decimal(stored) - Decimal(expected)
        self.items.append(
            IntegrityFinding(
                severity=severity,  # type: ignore[arg-type]
                code=code,
                entity=IntegrityEntity(type=etype, id=eid, name=name),
                message=message,
                stored=stored,
                expected=expected,
                difference=difference,
                tolerance=tolerance,
                details={k: _json(v) for k, v in details.items()},
            )
        )

    def error(self, *args, **kwargs) -> None:
        self.add("error", *args, **kwargs)

    def warning(self, *args, **kwargs) -> None:
        self.add("warning", *args, **kwargs)

    def sorted_capped(self) -> tuple[list[IntegrityFinding], bool]:
        ordered = sorted(
            self.items,
            key=lambda f: (
                f.severity != "error",
                f.code,
                f.entity.type,
                str(f.entity.id).zfill(12),
            ),
        )
        return ordered[:MAX_FINDINGS], len(ordered) > MAX_FINDINGS


def _rows(db: Session, sql: str, **params):
    return db.execute(text(sql), params).mappings().all()


def begin_snapshot(db: Session) -> None:
    """Start a read-only REPEATABLE READ transaction on the request session.

    The auth dependencies already ran queries on this session, so end that
    transaction first; SET TRANSACTION must be the first statement of the new
    one. Refuse to run unprotected if the settings did not take.
    """
    db.rollback()
    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    row = db.execute(
        text(
            "SELECT current_setting('transaction_isolation') AS iso, "
            "current_setting('transaction_read_only') AS ro"
        )
    ).mappings().one()
    if row["iso"] != "repeatable read" or row["ro"] != "on":
        raise RuntimeError(
            f"Integrity snapshot not read-only repeatable read ({row['iso']}, {row['ro']})"
        )


def build_integrity_report(db: Session, ledger_id: int) -> IntegrityReport:
    try:
        begin_snapshot(db)
        ledger = db.execute(
            text("SELECT ledger_id, user_id, name FROM ledgers WHERE ledger_id = :lid"),
            {"lid": ledger_id},
        ).mappings().first()
        if ledger is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Ledger not found"
            )
        out = _Findings()
        checked = IntegrityChecked()
        checked.accounts, checked.transactions = _check_accounts(db, ledger_id, out)
        _check_transaction_rows(db, ledger_id, out)
        checked.split_parents = _check_splits(db, ledger_id, out)
        checked.transfers = _check_transfers(db, ledger_id, out)
        checked.mf_transactions, checked.mutual_funds = _check_mutual_funds(
            db, ledger_id, out
        )
        _check_flags_without_record(db, ledger_id, out)
        checked.asset_transactions, checked.physical_assets = _check_physical_assets(
            db, ledger_id, out
        )
        _check_categories_and_tags(db, ledger_id, ledger["user_id"], out)

        findings, truncated = out.sorted_capped()
        return IntegrityReport(
            ledger_id=ledger_id,
            ledger_name=ledger["name"],
            generated_at=datetime.now(timezone.utc),
            app_version=__version__,
            ok=out.errors == 0,
            summary=IntegritySummary(
                errors=out.errors,
                warnings=out.warnings,
                by_code=dict(sorted(out.by_code.items())),
                checked=checked,
                truncated=truncated,
            ),
            findings=findings,
        )
    finally:
        db.rollback()


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------


def _check_accounts(db: Session, lid: int, out: _Findings) -> tuple[int, int]:
    """balance vs the account's transactions, with the sign the type implies.

    asset: credits - debits; liability: debits - credits (as income, expense
    and transfer writes book them). MF trades book every account with asset
    signs, so on a liability account each MF leg leaves the stored balance
    off by 2 x (credit - debit); that part is reported separately.
    """
    accounts = _rows(
        db,
        """
        SELECT a.account_id, a.name, a.type, a.opening_balance, a.balance, a.net_balance,
               COALESCE(SUM(t.credit), 0) AS credit_sum,
               COALESCE(SUM(t.debit), 0) AS debit_sum,
               COUNT(t.transaction_id) AS tx_count,
               COALESCE(SUM(t.credit - t.debit) FILTER (WHERE t.is_mf_transaction), 0) AS mf_net,
               COUNT(t.transaction_id) FILTER (WHERE t.is_mf_transaction) AS mf_legs
        FROM accounts a
        LEFT JOIN transactions t ON t.account_id = a.account_id
        WHERE a.ledger_id = :lid
        GROUP BY a.account_id
        ORDER BY a.account_id
        """,
        lid=lid,
    )
    tx_total = 0
    for a in accounts:
        tx_total += a["tx_count"]
        balance = _num(a["balance"])
        movement = _num(a["credit_sum"]) - _num(a["debit_sum"])
        liability = a["type"] == "liability"
        expected = -movement if liability else movement
        difference = balance - expected
        sign_effect = 2 * _num(a["mf_net"]) if liability else ZERO
        if difference != 0:
            unexplained = difference - sign_effect
            if liability and sign_effect != 0 and unexplained == 0:
                out.error(
                    "account_balance_liability_sign",
                    "account",
                    a["account_id"],
                    "Stored balance is off only by MF trades booked with asset-account "
                    "signs on this liability account",
                    name=a["name"],
                    stored=balance,
                    expected=expected,
                    tolerance=ZERO,
                    account_type=a["type"],
                    transactions=a["tx_count"],
                    mf_legs=a["mf_legs"],
                    liability_sign_effect=sign_effect,
                    unexplained=unexplained,
                )
            else:
                out.error(
                    "account_balance_mismatch",
                    "account",
                    a["account_id"],
                    "Stored balance differs from the sum of the account's transactions",
                    name=a["name"],
                    stored=balance,
                    expected=expected,
                    tolerance=ZERO,
                    account_type=a["type"],
                    transactions=a["tx_count"],
                    liability_sign_effect=sign_effect,
                    unexplained=unexplained,
                )
        net_expected = _num(a["opening_balance"]) + balance
        if _num(a["net_balance"]) != net_expected:
            out.error(
                "account_net_balance_mismatch",
                "account",
                a["account_id"],
                "Stored net_balance differs from opening_balance + balance",
                name=a["name"],
                stored=_num(a["net_balance"]),
                expected=net_expected,
                tolerance=ZERO,
            )

    legs = _rows(
        db,
        """
        SELECT t.transaction_id, t.account_id, a.name, t.credit, t.debit,
               t.is_mf_transaction, t.is_asset_transaction
        FROM transactions t
        JOIN accounts a ON a.account_id = t.account_id
        WHERE a.ledger_id = :lid AND a.type = 'liability'
          AND (t.is_mf_transaction OR t.is_asset_transaction)
        ORDER BY t.transaction_id
        """,
        lid=lid,
    )
    for t in legs:
        net = _num(t["credit"]) - _num(t["debit"])
        if t["is_mf_transaction"]:
            out.warning(
                "leg_on_liability_account",
                "transaction",
                t["transaction_id"],
                "MF leg on a liability account, booked with asset-account signs; "
                "the account balance is off by 2 x this amount",
                kind="mf",
                account_id=t["account_id"],
                account_name=t["name"],
                booked_effect=net,
                correct_effect=-net,
            )
        else:
            out.warning(
                "leg_on_liability_account",
                "transaction",
                t["transaction_id"],
                "Asset-trade leg on a liability account, booked correctly; deleting "
                "the trade through the API would misbook the balance",
                kind="asset",
                account_id=t["account_id"],
                account_name=t["name"],
                booked_effect=-net,
                correct_effect=-net,
            )
    return len(accounts), tx_total


# --------------------------------------------------------------------------
# Transaction rows and splits
# --------------------------------------------------------------------------


def _check_transaction_rows(db: Session, lid: int, out: _Findings) -> None:
    rows = _rows(
        db,
        """
        SELECT t.transaction_id, t.account_id, t.credit, t.debit, t.is_transfer,
               t.is_mf_transaction, t.is_asset_transaction, t.transfer_id::text AS transfer_id,
               t.transfer_type::text AS transfer_type
        FROM transactions t
        JOIN accounts a ON a.account_id = t.account_id
        WHERE a.ledger_id = :lid AND (
              NOT ((t.credit > 0 AND t.debit = 0) OR (t.debit > 0 AND t.credit = 0))
           OR t.is_transfer <> (t.transfer_id IS NOT NULL)
           OR t.is_transfer <> (t.transfer_type IS NOT NULL)
           OR t.is_transfer::int + t.is_mf_transaction::int + t.is_asset_transaction::int > 1)
        ORDER BY t.transaction_id
        """,
        lid=lid,
    )
    for t in rows:
        credit, debit = _num(t["credit"]), _num(t["debit"])
        if not ((credit > 0 and debit == 0) or (debit > 0 and credit == 0)):
            out.error(
                "transaction_amount_shape",
                "transaction",
                t["transaction_id"],
                "Exactly one of credit and debit must be positive; the API refuses to "
                "edit or delete this row",
                credit=credit,
                debit=debit,
            )
        flags = []
        if t["is_transfer"] != (t["transfer_id"] is not None):
            flags.append("is_transfer vs transfer_id")
        if t["is_transfer"] != (t["transfer_type"] is not None):
            flags.append("is_transfer vs transfer_type")
        kinds = [
            k
            for k in ("is_transfer", "is_mf_transaction", "is_asset_transaction")
            if t[k]
        ]
        if len(kinds) > 1:
            flags.append("more than one of " + ", ".join(kinds))
        if flags:
            out.error(
                "transaction_flags_inconsistent",
                "transaction",
                t["transaction_id"],
                "Transfer, MF and asset flags disagree: " + "; ".join(flags),
                is_transfer=t["is_transfer"],
                transfer_id=t["transfer_id"],
                transfer_type=t["transfer_type"],
                is_mf_transaction=t["is_mf_transaction"],
                is_asset_transaction=t["is_asset_transaction"],
            )


def _check_splits(db: Session, lid: int, out: _Findings) -> int:
    """Split rows must add up to their parent.

    Every parent: split credits = credit and split debits = debit (fee
    transfers satisfy this). MF legs: the net of the splits equals the net of
    the parent, because an MF sell with charges stores a net credit with a
    gross credit split plus a charge debit split.
    """
    rows = _rows(
        db,
        """
        SELECT t.transaction_id, t.credit, t.debit, t.is_split, t.is_mf_transaction,
               COUNT(s.split_id) AS n,
               COALESCE(SUM(s.credit), 0) AS s_credit,
               COALESCE(SUM(s.debit), 0) AS s_debit,
               COUNT(s.split_id) FILTER (
                   WHERE s.credit < 0 OR s.debit < 0 OR (s.credit > 0 AND s.debit > 0)
               ) AS bad_rows
        FROM transactions t
        JOIN accounts a ON a.account_id = t.account_id
        LEFT JOIN transaction_splits s ON s.transaction_id = t.transaction_id
        WHERE a.ledger_id = :lid
        GROUP BY t.transaction_id
        HAVING t.is_split OR COUNT(s.split_id) > 0
        ORDER BY t.transaction_id
        """,
        lid=lid,
    )
    parents = 0
    for t in rows:
        tid = t["transaction_id"]
        credit, debit = _num(t["credit"]), _num(t["debit"])
        s_credit, s_debit = _num(t["s_credit"]), _num(t["s_debit"])
        if t["is_split"]:
            parents += 1
            if t["n"] == 0:
                out.error(
                    "split_parent_without_splits",
                    "transaction",
                    tid,
                    "Marked as split but has no split rows",
                    credit=credit,
                    debit=debit,
                )
            elif t["is_mf_transaction"]:
                if s_credit - s_debit != credit - debit:
                    out.error(
                        "split_sum_mismatch",
                        "transaction",
                        tid,
                        "MF leg: net of the splits differs from the net of the row",
                        stored=s_credit - s_debit,
                        expected=credit - debit,
                        tolerance=ZERO,
                        rule="mf_net",
                        split_credit=s_credit,
                        split_debit=s_debit,
                    )
            elif s_credit != credit or s_debit != debit:
                out.error(
                    "split_sum_mismatch",
                    "transaction",
                    tid,
                    "Splits do not add up to the row on both sides",
                    rule="both_sides",
                    credit=credit,
                    debit=debit,
                    split_credit=s_credit,
                    split_debit=s_debit,
                )
        elif t["n"] > 0:
            out.warning(
                "splits_on_unsplit_transaction",
                "transaction",
                tid,
                "Split rows exist under a row not marked as split; reports may still "
                "read them",
                splits=t["n"],
            )
        if t["bad_rows"] > 0:
            out.error(
                "split_amount_shape",
                "transaction",
                tid,
                "Split rows with a negative amount or both credit and debit positive",
                bad_splits=t["bad_rows"],
            )
    return parents


# --------------------------------------------------------------------------
# Transfers
# --------------------------------------------------------------------------


def _check_transfers(db: Session, lid: int, out: _Findings) -> int:
    rows = _rows(
        db,
        """
        WITH ids AS (
            SELECT DISTINCT t.transfer_id
            FROM transactions t
            JOIN accounts a ON a.account_id = t.account_id
            WHERE a.ledger_id = :lid AND t.transfer_id IS NOT NULL
        )
        SELECT t.transfer_id::text AS transfer_id, t.transaction_id, t.account_id,
               a.ledger_id, l.user_id, t.transfer_type::text AS transfer_type,
               t.is_transfer, t.is_split, t.credit, t.debit, t.date, t.notes,
               COALESCE((SELECT SUM(s.debit) FROM transaction_splits s
                         WHERE s.transaction_id = t.transaction_id
                           AND s.category_id IS NOT NULL), 0) AS fee
        FROM transactions t
        JOIN ids ON ids.transfer_id = t.transfer_id
        JOIN accounts a ON a.account_id = t.account_id
        JOIN ledgers l ON l.ledger_id = a.ledger_id
        ORDER BY t.transfer_id, t.transaction_id
        """,
        lid=lid,
    )
    groups: dict[str, list] = defaultdict(list)
    for r in rows:
        groups[r["transfer_id"]].append(r)

    for transfer_id, legs in groups.items():
        own = [leg for leg in legs if leg["ledger_id"] == lid]
        own_owner = own[0]["user_id"] if own else None
        visible_ids = [
            leg["transaction_id"] for leg in legs if leg["user_id"] == own_owner
        ]
        if len(legs) != 2:
            out.error(
                "transfer_leg_count",
                "transfer",
                transfer_id,
                f"Transfer has {len(legs)} legs instead of 2; the transfer endpoints "
                "refuse it",
                legs=len(legs),
                transaction_ids=visible_ids,
            )
            continue
        if len({leg["user_id"] for leg in legs}) > 1:
            out.error(
                "transfer_cross_user",
                "transfer",
                transfer_id,
                "Transfer legs belong to different users",
                transaction_ids=visible_ids,
            )
            continue
        src = [leg for leg in legs if leg["transfer_type"] == "source"]
        dst = [leg for leg in legs if leg["transfer_type"] == "destination"]
        ids = [leg["transaction_id"] for leg in legs]
        problems = []
        if len(src) != 1 or len(dst) != 1:
            problems.append("needs one source and one destination leg")
        else:
            s, d = src[0], dst[0]
            if not (_num(s["debit"]) > 0 and _num(s["credit"]) == 0):
                problems.append("source leg must be a debit")
            if not (_num(d["credit"]) > 0 and _num(d["debit"]) == 0):
                problems.append("destination leg must be a credit")
            if s["account_id"] == d["account_id"]:
                problems.append("both legs on the same account")
        if not all(leg["is_transfer"] for leg in legs):
            problems.append("a leg is not flagged is_transfer")
        if problems:
            out.error(
                "transfer_leg_roles",
                "transfer",
                transfer_id,
                "Transfer legs are malformed: " + "; ".join(problems),
                transaction_ids=ids,
            )
            continue
        s, d = src[0], dst[0]
        if s["ledger_id"] == d["ledger_id"]:
            fee = _num(s["fee"]) if s["is_split"] else ZERO
            expected = _num(s["debit"]) - fee
            if _num(d["credit"]) != expected:
                out.error(
                    "transfer_amount_mismatch",
                    "transfer",
                    transfer_id,
                    "Destination credit differs from source debit minus fee",
                    stored=_num(d["credit"]),
                    expected=expected,
                    tolerance=ZERO,
                    source_debit=_num(s["debit"]),
                    fee=fee,
                    transaction_ids=ids,
                )
        fields = []
        if s["date"].date() != d["date"].date():
            fields.append("date")
        if (s["notes"] or "") != (d["notes"] or ""):
            fields.append("notes")
        if fields:
            out.warning(
                "transfer_legs_differ",
                "transfer",
                transfer_id,
                "Transfer legs differ in " + " and ".join(fields),
                fields=fields,
                transaction_ids=ids,
            )
    return len(groups)


# --------------------------------------------------------------------------
# Mutual funds
# --------------------------------------------------------------------------


def _check_mutual_funds(db: Session, lid: int, out: _Findings) -> tuple[int, int]:
    """Fund counters vs order-independent sums over the fund's rows.

    A date-order replay cannot reproduce the stored values: writes apply in
    insertion order, counters keep 4 decimals while rows keep 2, and older
    migrations rewrote history. These sums hold in exact arithmetic whatever
    the order, so they are what is checked.
    """
    rows = _rows(
        db,
        """
        SELECT m.mf_transaction_id, m.ledger_id, m.mutual_fund_id,
               m.transaction_type::text AS transaction_type, m.units, m.total_amount,
               m.amount_excluding_charges, m.other_charges, m.account_id, m.target_fund_id,
               m.financial_transaction_id, m.linked_charge_transaction_id,
               m.linked_transaction_id, m.transaction_date, m.realized_gain,
               m.cost_basis_of_units_sold,
               f.ledger_id AS fund_ledger_id, ma.ledger_id AS account_ledger_id,
               tf.ledger_id AS target_fund_ledger_id,
               ft.transaction_id AS leg_id, ft.account_id AS leg_account_id,
               ft.credit AS leg_credit, ft.debit AS leg_debit, ft.date AS leg_date,
               ft.is_mf_transaction AS leg_flag, fa.ledger_id AS leg_ledger_id,
               ct.transaction_id AS charge_id, ct.credit AS charge_credit,
               ct.debit AS charge_debit, ct.is_mf_transaction AS charge_flag,
               ca.ledger_id AS charge_ledger_id,
               lk.mf_transaction_id AS lk_id, lk.ledger_id AS lk_ledger_id,
               lk.mutual_fund_id AS lk_fund_id, lk.transaction_type::text AS lk_type,
               lk.linked_transaction_id AS lk_back, lk.transaction_date AS lk_date
        FROM mf_transactions m
        JOIN mutual_funds f ON f.mutual_fund_id = m.mutual_fund_id
        LEFT JOIN accounts ma ON ma.account_id = m.account_id
        LEFT JOIN mutual_funds tf ON tf.mutual_fund_id = m.target_fund_id
        LEFT JOIN transactions ft ON ft.transaction_id = m.financial_transaction_id
        LEFT JOIN accounts fa ON fa.account_id = ft.account_id
        LEFT JOIN transactions ct ON ct.transaction_id = m.linked_charge_transaction_id
        LEFT JOIN accounts ca ON ca.account_id = ct.account_id
        LEFT JOIN mf_transactions lk ON lk.mf_transaction_id = m.linked_transaction_id
        WHERE m.ledger_id = :lid OR f.ledger_id = :lid
        ORDER BY m.mf_transaction_id
        """,
        lid=lid,
    )
    funds = _rows(
        db,
        """
        SELECT mutual_fund_id, name, total_units, average_cost_per_unit, latest_nav,
               current_value, total_realized_gain, total_invested_cash,
               external_cash_invested
        FROM mutual_funds
        WHERE ledger_id = :lid
        ORDER BY mutual_fund_id
        """,
        lid=lid,
    )

    own_rows = 0
    for m in rows:
        if m["ledger_id"] == lid:
            own_rows += 1
        _check_mf_row(m, lid, out)

    by_fund: dict[int, list] = defaultdict(list)
    for m in rows:
        by_fund[m["mutual_fund_id"]].append(m)

    for f in funds:
        _check_fund_counters(f, by_fund.get(f["mutual_fund_id"], []), out)
    return own_rows, len(funds)


def _check_mf_row(m, lid: int, out: _Findings) -> None:
    mid = m["mf_transaction_id"]
    ttype = m["transaction_type"]
    is_trade = ttype in ("buy", "sell")

    # Links to other ledgers
    foreign = []
    if m["fund_ledger_id"] != m["ledger_id"]:
        foreign.append("fund")
    if m["account_id"] is not None and m["account_ledger_id"] != m["ledger_id"]:
        foreign.append("account")
    if m["target_fund_id"] is not None and m["target_fund_ledger_id"] != m["ledger_id"]:
        foreign.append("target_fund")
    if m["leg_id"] is not None and m["leg_ledger_id"] != m["ledger_id"]:
        foreign.append("cash_leg")
    if m["charge_id"] is not None and m["charge_ledger_id"] != m["ledger_id"]:
        foreign.append("charge_leg")
    if m["lk_id"] is not None and m["lk_ledger_id"] != m["ledger_id"]:
        foreign.append("linked_row")
    if foreign:
        out.error(
            "cross_ledger_link",
            "mf_transaction",
            mid,
            "MF row links to another ledger: " + ", ".join(foreign),
            links=foreign,
            row_ledger_id=m["ledger_id"],
        )

    # Shape
    shape = []
    if is_trade:
        if m["account_id"] is None:
            shape.append("buy/sell without account")
        if m["financial_transaction_id"] is None:
            shape.append("buy/sell without cash leg")
        elif m["leg_id"] is None:
            shape.append("cash leg id points at no transaction")
        if m["target_fund_id"] is not None:
            shape.append("buy/sell with target_fund_id")
        if m["linked_transaction_id"] is not None:
            shape.append("buy/sell with linked_transaction_id")
    elif m["financial_transaction_id"] is not None or m["account_id"] is not None:
        shape.append("switch with a cash leg or account")
    if shape:
        out.error(
            "record_shape",
            "mf_transaction",
            mid,
            "MF row is malformed: " + "; ".join(shape),
            transaction_type=ttype,
        )

    total = _num(m["total_amount"])
    amount = _num(m["amount_excluding_charges"])
    charges = _num(m["other_charges"])

    # Cash leg
    if is_trade and m["leg_id"] is not None:
        problems = []
        if m["leg_account_id"] != m["account_id"]:
            problems.append("leg account differs from the record's account")
        if not m["leg_flag"]:
            problems.append("leg not flagged is_mf_transaction")
        if m["charge_id"] is not None and not m["charge_flag"]:
            problems.append("charge leg not flagged is_mf_transaction")
        net = _num(m["leg_credit"]) - _num(m["leg_debit"])
        if m["charge_id"] is not None:
            net += _num(m["charge_credit"]) - _num(m["charge_debit"])
        expected_net = -total if ttype == "buy" else total
        if net != expected_net:
            problems.append("leg amount differs from the record total")
        if problems:
            out.error(
                "cash_leg_mismatch",
                "mf_transaction",
                mid,
                "MF cash leg disagrees with its record: " + "; ".join(problems),
                stored=net,
                expected=expected_net,
                tolerance=ZERO,
                transaction_id=m["leg_id"],
                charge_transaction_id=m["charge_id"],
            )
        if m["leg_date"] is not None and m["leg_date"].date() != m["transaction_date"].date():
            out.warning(
                "leg_date_differs",
                "mf_transaction",
                mid,
                "MF record date differs from its cash leg's date",
                record_date=m["transaction_date"].date().isoformat(),
                leg_date=m["leg_date"].date().isoformat(),
                transaction_id=m["leg_id"],
            )

    # Switch links
    if ttype in ("switch_out", "switch_in"):
        problems = []
        if m["linked_transaction_id"] is None:
            problems.append("no linked row")
        elif m["lk_id"] is None:
            problems.append("linked row does not exist")
        else:
            if m["lk_back"] != mid:
                problems.append("link is not reciprocal")
            want = "switch_in" if ttype == "switch_out" else "switch_out"
            if m["lk_type"] != want:
                problems.append(f"linked row is {m['lk_type']}, expected {want}")
            if m["target_fund_id"] != m["lk_fund_id"]:
                problems.append("target_fund_id is not the linked row's fund")
        if problems:
            out.error(
                "mf_switch_link_broken",
                "mf_transaction",
                mid,
                "Switch link is broken: " + "; ".join(problems),
                transaction_type=ttype,
                linked_transaction_id=m["linked_transaction_id"],
            )
        elif ttype == "switch_out" and m["lk_date"].date() != m["transaction_date"].date():
            out.warning(
                "leg_date_differs",
                "mf_transaction",
                mid,
                "Switch-out and switch-in dates differ",
                record_date=m["transaction_date"].date().isoformat(),
                linked_date=m["lk_date"].date().isoformat(),
                linked_transaction_id=m["lk_id"],
            )

    # Per-row amounts
    issues = []
    gain, basis = m["realized_gain"], m["cost_basis_of_units_sold"]
    if ttype == "buy" and abs(total - (amount + charges)) > CENT:
        issues.append("total_amount != amount_excluding_charges + other_charges")
    if ttype == "sell" and abs(total - (amount - charges)) > CENT:
        issues.append("total_amount != amount_excluding_charges - other_charges")
    if ttype in ("sell", "switch_out"):
        if gain is None or basis is None:
            issues.append("realized_gain or cost_basis_of_units_sold missing")
        elif abs(_num(gain) - (amount - _num(basis))) > CENT:
            issues.append("realized_gain != amount_excluding_charges - cost_basis_of_units_sold")
    if ttype == "switch_in":
        if basis is None:
            issues.append("cost_basis_of_units_sold missing")
        elif abs(_num(basis) - amount) > CENT:
            issues.append("cost_basis_of_units_sold != amount_excluding_charges")
    if issues:
        out.warning(
            "record_amounts",
            "mf_transaction",
            mid,
            "MF row amounts disagree: " + "; ".join(issues),
            tolerance=CENT,
            transaction_type=ttype,
            total_amount=total,
            amount_excluding_charges=amount,
            other_charges=charges,
            realized_gain=gain,
            cost_basis_of_units_sold=basis,
        )


def _check_fund_counters(f, rows: list, out: _Findings) -> None:
    fid, name = f["mutual_fund_id"], f["name"]
    units_in = units_out = invested = gain = ZERO
    n = 0
    for m in rows:
        t = m["transaction_type"]
        u = _num(m["units"])
        if t in ("buy", "switch_in"):
            units_in += u
        else:
            units_out += u
        if t == "buy":
            invested += _num(m["amount_excluding_charges"])
        elif t == "switch_in":
            invested += _num(m["cost_basis_of_units_sold"])
            n += 1
        else:  # sell, switch_out
            invested -= _num(m["cost_basis_of_units_sold"])
            gain += _num(m["realized_gain"])
            n += 1
    units = _num(f["total_units"])
    stored_invested = _num(f["total_invested_cash"])
    stored_gain = _num(f["total_realized_gain"])
    avg = _num(f["average_cost_per_unit"])
    tol = Decimal("0.05") + CENT * n

    if units != units_in - units_out:
        out.error(
            "fund_units_mismatch",
            "mutual_fund",
            fid,
            "Stored total_units differs from units bought/switched in minus units "
            "sold/switched out",
            name=name,
            stored=units,
            expected=units_in - units_out,
            tolerance=ZERO,
            transactions=len(rows),
        )
    if abs(stored_invested - invested) > tol:
        out.error(
            "fund_invested_mismatch",
            "mutual_fund",
            fid,
            "Stored total_invested_cash differs from buys + switch-in cost basis "
            "minus cost basis sold",
            name=name,
            stored=stored_invested,
            expected=invested,
            tolerance=tol,
            transactions=len(rows),
        )
    if abs(stored_gain - gain) > tol:
        out.error(
            "fund_realized_gain_mismatch",
            "mutual_fund",
            fid,
            "Stored total_realized_gain differs from the sum of the rows' realized gains",
            name=name,
            stored=stored_gain,
            expected=gain,
            tolerance=tol,
            transactions=len(rows),
        )

    problems = []
    if units > 0:
        avg_tol = max(CENT, units * Decimal("0.0001"))
        if abs(units * avg - stored_invested) > avg_tol:
            problems.append(
                f"total_units x average_cost_per_unit ({_money(units * avg)}) differs "
                f"from total_invested_cash ({_money(stored_invested)}) by more than "
                f"{_money(avg_tol)}"
            )
    elif units == 0 and (avg != 0 or abs(stored_invested) > Decimal("0.05")):
        problems.append("no units held but average cost or invested cash is not zero")
    for col in ("total_units", "total_invested_cash", "external_cash_invested"):
        if _num(f[col]) < 0:
            problems.append(f"{col} is negative")
    if problems:
        out.warning(
            "fund_cost_basis_inconsistent",
            "mutual_fund",
            fid,
            "Fund cost basis is inconsistent: " + "; ".join(problems),
            name=name,
            total_units=units,
            average_cost_per_unit=avg,
            total_invested_cash=stored_invested,
            external_cash_invested=_num(f["external_cash_invested"]),
        )

    expected_value = _money(units * _num(f["latest_nav"]))
    value_tol = CENT + units * Decimal("0.00005")
    if abs(_num(f["current_value"]) - expected_value) > value_tol:
        out.warning(
            "current_value_mismatch",
            "mutual_fund",
            fid,
            "Stored current_value differs from total_units x latest_nav",
            name=name,
            stored=_num(f["current_value"]),
            expected=expected_value,
            tolerance=value_tol,
        )


# --------------------------------------------------------------------------
# Flags without a record
# --------------------------------------------------------------------------


def _check_flags_without_record(db: Session, lid: int, out: _Findings) -> None:
    rows = _rows(
        db,
        """
        SELECT t.transaction_id, t.account_id, t.is_mf_transaction, t.is_asset_transaction
        FROM transactions t
        JOIN accounts a ON a.account_id = t.account_id
        WHERE a.ledger_id = :lid AND (
            (t.is_mf_transaction AND NOT EXISTS (
                SELECT 1 FROM mf_transactions m
                WHERE m.financial_transaction_id = t.transaction_id
                   OR m.linked_charge_transaction_id = t.transaction_id))
         OR (t.is_asset_transaction AND NOT EXISTS (
                SELECT 1 FROM asset_transactions x
                WHERE x.financial_transaction_id = t.transaction_id)))
        ORDER BY t.transaction_id
        """,
        lid=lid,
    )
    for t in rows:
        kind = "MF" if t["is_mf_transaction"] else "asset"
        out.error(
            "flag_without_record",
            "transaction",
            t["transaction_id"],
            f"Flagged as an {kind} leg but no {kind} record references it; the "
            "transaction endpoints refuse to edit or delete it",
            account_id=t["account_id"],
            kind=kind.lower(),
        )


# --------------------------------------------------------------------------
# Physical assets
# --------------------------------------------------------------------------


def _check_physical_assets(db: Session, lid: int, out: _Findings) -> tuple[int, int]:
    rows = _rows(
        db,
        """
        SELECT x.asset_transaction_id, x.ledger_id, x.physical_asset_id,
               x.transaction_type::text AS transaction_type, x.quantity, x.price_per_unit,
               x.total_amount, x.account_id, x.transaction_date, x.created_at,
               p.ledger_id AS asset_ledger_id, xa.ledger_id AS account_ledger_id,
               ft.transaction_id AS leg_id, ft.account_id AS leg_account_id,
               ft.credit AS leg_credit, ft.debit AS leg_debit, ft.date AS leg_date,
               ft.is_asset_transaction AS leg_flag, fa.ledger_id AS leg_ledger_id
        FROM asset_transactions x
        JOIN physical_assets p ON p.physical_asset_id = x.physical_asset_id
        JOIN accounts xa ON xa.account_id = x.account_id
        JOIN transactions ft ON ft.transaction_id = x.financial_transaction_id
        JOIN accounts fa ON fa.account_id = ft.account_id
        WHERE x.ledger_id = :lid OR p.ledger_id = :lid
        ORDER BY x.physical_asset_id, x.transaction_date, x.created_at, x.asset_transaction_id
        """,
        lid=lid,
    )
    assets = _rows(
        db,
        """
        SELECT physical_asset_id, name, total_quantity, average_cost_per_unit,
               latest_price_per_unit, current_value
        FROM physical_assets
        WHERE ledger_id = :lid
        ORDER BY physical_asset_id
        """,
        lid=lid,
    )

    own_rows = 0
    by_asset: dict[int, list] = defaultdict(list)
    for x in rows:
        if x["ledger_id"] == lid:
            own_rows += 1
        by_asset[x["physical_asset_id"]].append(x)
        xid = x["asset_transaction_id"]
        foreign = []
        if x["asset_ledger_id"] != x["ledger_id"]:
            foreign.append("asset")
        if x["account_ledger_id"] != x["ledger_id"]:
            foreign.append("account")
        if x["leg_ledger_id"] != x["ledger_id"]:
            foreign.append("cash_leg")
        if foreign:
            out.error(
                "cross_ledger_link",
                "asset_transaction",
                xid,
                "Asset row links to another ledger: " + ", ".join(foreign),
                links=foreign,
                row_ledger_id=x["ledger_id"],
            )
        total = _num(x["total_amount"])
        credit, debit = _num(x["leg_credit"]), _num(x["leg_debit"])
        problems = []
        if not x["leg_flag"]:
            problems.append("leg not flagged is_asset_transaction")
        if x["leg_account_id"] != x["account_id"]:
            problems.append("leg account differs from the record's account")
        if x["transaction_type"] == "buy":
            ok = debit == total and credit == 0
            stored = -debit + credit
            expected = -total
        else:
            ok = credit == total and debit == 0
            stored = credit - debit
            expected = total
        if not ok:
            problems.append("leg amount differs from the record total")
        if problems:
            out.error(
                "cash_leg_mismatch",
                "asset_transaction",
                xid,
                "Asset cash leg disagrees with its record: " + "; ".join(problems),
                stored=stored,
                expected=expected,
                tolerance=ZERO,
                transaction_id=x["leg_id"],
            )
        if x["leg_date"].date() != x["transaction_date"].date():
            out.warning(
                "leg_date_differs",
                "asset_transaction",
                xid,
                "Asset record date differs from its cash leg's date",
                record_date=x["transaction_date"].date().isoformat(),
                leg_date=x["leg_date"].date().isoformat(),
                transaction_id=x["leg_id"],
            )

    for a in assets:
        _check_asset_counters(a, by_asset.get(a["physical_asset_id"], []), out)
    return own_rows, len(assets)


def _check_asset_counters(a, rows: list, out: _Findings) -> None:
    aid, name = a["physical_asset_id"], a["name"]
    quantity = _num(a["total_quantity"])
    bought = sum((_num(x["quantity"]) for x in rows if x["transaction_type"] == "buy"), ZERO)
    sold = sum((_num(x["quantity"]) for x in rows if x["transaction_type"] == "sell"), ZERO)
    if quantity != bought - sold:
        out.error(
            "asset_quantity_mismatch",
            "physical_asset",
            aid,
            "Stored total_quantity differs from quantity bought minus quantity sold",
            name=name,
            stored=quantity,
            expected=bought - sold,
            tolerance=ZERO,
            transactions=len(rows),
        )

    # Replay exactly as delete_asset_transaction does (date, created_at order).
    qty = avg = cost = ZERO
    clamped = False
    for x in rows:
        q = _num(x["quantity"])
        if x["transaction_type"] == "buy":
            qty += q
            cost += _num(x["total_amount"])
            if qty > 0:
                avg = cost / qty
        elif qty >= q:
            cost -= q * avg
            qty -= q
        else:
            clamped = True
            qty = ZERO
            cost = ZERO
    if qty <= 0:
        avg = ZERO
    stored_avg = _num(a["average_cost_per_unit"])
    if clamped:
        out.warning(
            "asset_sell_before_buy",
            "physical_asset",
            aid,
            "In date order a sell comes before enough buys; deleting any of this "
            "asset's trades would reset its quantity",
            name=name,
            transactions=len(rows),
        )
    elif quantity == 0 and stored_avg != 0:
        out.warning(
            "asset_average_cost_drift",
            "physical_asset",
            aid,
            "No quantity held but average cost is not zero",
            name=name,
            stored=stored_avg,
            expected=ZERO,
            tolerance=ZERO,
        )
    else:
        avg_tol = CENT * (1 + len(rows))
        if quantity != 0 and abs(stored_avg - _money(avg)) > avg_tol:
            out.warning(
                "asset_average_cost_drift",
                "physical_asset",
                aid,
                "Stored average cost differs from a date-order replay of the trades",
                name=name,
                stored=stored_avg,
                expected=_money(avg),
                tolerance=avg_tol,
            )

    expected_value = _money(quantity * _num(a["latest_price_per_unit"]))
    value_tol = CENT + quantity * Decimal("0.005")
    if abs(_num(a["current_value"]) - expected_value) > value_tol:
        out.warning(
            "current_value_mismatch",
            "physical_asset",
            aid,
            "Stored current_value differs from total_quantity x latest_price_per_unit",
            name=name,
            stored=_num(a["current_value"]),
            expected=expected_value,
            tolerance=value_tol,
        )


# --------------------------------------------------------------------------
# Categories and tags
# --------------------------------------------------------------------------


def _check_categories_and_tags(db: Session, lid: int, user_id: int, out: _Findings) -> None:
    row_cats = _rows(
        db,
        """
        SELECT t.transaction_id AS id, c.category_id, c.user_id, c.is_group
        FROM transactions t
        JOIN accounts a ON a.account_id = t.account_id
        JOIN categories c ON c.category_id = t.category_id
        WHERE a.ledger_id = :lid AND (c.user_id <> :uid OR c.is_group)
        ORDER BY t.transaction_id
        """,
        lid=lid,
        uid=user_id,
    )
    split_cats = _rows(
        db,
        """
        SELECT s.split_id AS id, s.transaction_id, c.category_id, c.user_id, c.is_group
        FROM transaction_splits s
        JOIN transactions t ON t.transaction_id = s.transaction_id
        JOIN accounts a ON a.account_id = t.account_id
        JOIN categories c ON c.category_id = s.category_id
        WHERE a.ledger_id = :lid AND (c.user_id <> :uid OR c.is_group)
        ORDER BY s.split_id
        """,
        lid=lid,
        uid=user_id,
    )
    for etype, rows in (("transaction", row_cats), ("split", split_cats)):
        for r in rows:
            extra = {"transaction_id": r["transaction_id"]} if etype == "split" else {}
            if r["user_id"] != user_id:
                out.error(
                    "category_foreign_owner",
                    etype,
                    r["id"],
                    "Category belongs to another user",
                    category_id=r["category_id"],
                    **extra,
                )
            elif r["is_group"]:
                out.warning(
                    "category_is_group",
                    etype,
                    r["id"],
                    "Category is a group; the API no longer accepts groups on rows",
                    category_id=r["category_id"],
                    **extra,
                )

    tags = _rows(
        db,
        """
        SELECT tt.transaction_id, g.tag_id
        FROM transaction_tags tt
        JOIN transactions t ON t.transaction_id = tt.transaction_id
        JOIN accounts a ON a.account_id = t.account_id
        JOIN tags g ON g.tag_id = tt.tag_id
        WHERE a.ledger_id = :lid AND g.user_id <> :uid
        ORDER BY tt.transaction_id, g.tag_id
        """,
        lid=lid,
        uid=user_id,
    )
    for r in tags:
        out.error(
            "tag_foreign_owner",
            "transaction",
            r["transaction_id"],
            "Tag belongs to another user",
            tag_id=r["tag_id"],
        )

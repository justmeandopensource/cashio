"""Let the database itself refuse malformed money rows.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-29

Eight CHECK constraints and one unique index. The app has followed all of
these rules since 26.6.2; from here on nothing else can break them either
(hand-written SQL, a future bug). No row is changed.

A database that already holds a breaking row is refused with the row ids, so
the row can be corrected first (SETUP.md, "Rows the upgrade refuses").

Never edit this file.
"""

from alembic import op
from sqlalchemy import text

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

# (table, constraint, primary key, rule, the rule in words)
CHECKS = (
    ("transactions", "transactions_one_side_check", "transaction_id",
     "(credit > 0 AND debit = 0) OR (debit > 0 AND credit = 0)",
     "exactly one of credit and debit must be above 0"),
    ("transactions", "transactions_transfer_fields_check", "transaction_id",
     "is_transfer = (transfer_id IS NOT NULL) AND is_transfer = (transfer_type IS NOT NULL)",
     "is_transfer, transfer_id and transfer_type must be set together"),
    ("transactions", "transactions_one_kind_check", "transaction_id",
     "is_transfer::int + is_mf_transaction::int + is_asset_transaction::int <= 1",
     "a row can be only one of transfer, mutual fund and asset"),
    ("transaction_splits", "transaction_splits_amounts_check", "split_id",
     "credit >= 0 AND debit >= 0 AND NOT (credit > 0 AND debit > 0)",
     "a split must not be negative or have both a credit and a debit"),
    ("mf_transactions", "mf_transactions_units_check", "mf_transaction_id",
     "units > 0", "units must be above 0"),
    ("asset_transactions", "asset_transactions_quantity_check", "asset_transaction_id",
     "quantity > 0", "quantity must be above 0"),
    ("mutual_funds", "mutual_funds_total_units_check", "mutual_fund_id",
     "total_units >= 0", "total_units must not be negative"),
    ("physical_assets", "physical_assets_total_quantity_check", "physical_asset_id",
     "total_quantity >= 0", "total_quantity must not be negative"),
)


def _refuse(table: str, words: str, ids: list) -> None:
    shown = ", ".join(str(i) for i in ids[:20]) + (" and more" if len(ids) > 20 else "")
    raise RuntimeError(
        f"Rows in {table} break a rule this version enforces: {words}. "
        f"Ids: {shown}. Correct them first; nothing was changed."
    )


def upgrade() -> None:
    bind = op.get_bind()
    for table, _, key, rule, words in CHECKS:
        ids = bind.execute(
            text(f"SELECT {key} FROM public.{table} WHERE NOT ({rule}) ORDER BY 1 LIMIT 21")
        ).scalars().all()
        if ids:
            _refuse(table, words, ids)
    ids = bind.execute(
        text(
            "SELECT transaction_id FROM (SELECT transaction_id, count(*) OVER "
            "(PARTITION BY transfer_id, transfer_type) AS legs FROM public.transactions "
            "WHERE transfer_id IS NOT NULL) t WHERE legs > 1 ORDER BY 1 LIMIT 21"
        )
    ).scalars().all()
    if ids:
        _refuse("transactions", "a transfer has one source and one destination leg", ids)

    for table, name, _, rule, _ in CHECKS:
        op.create_check_constraint(name, table, text(rule))
    op.create_index(
        "uq_transactions_transfer_leg", "transactions", ["transfer_id", "transfer_type"], unique=True
    )


def downgrade() -> None:
    # Cashio has no downgrades: roll back with a backup restore, or fix forward.
    raise NotImplementedError("Cashio migrations are not reversible; restore a backup instead.")

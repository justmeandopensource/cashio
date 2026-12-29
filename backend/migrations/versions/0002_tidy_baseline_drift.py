"""Tidy the baseline: close the known drift between the schema and the models.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-29

Revision 0001 reproduced production as history had left it. This one makes the
schema what the models have always declared:

- 16 timestamp columns become NOT NULL. The app sets them on every insert, so
  a NULL can only be an old or hand-written row. Such a row gets the best date
  it has (see ``TIMESTAMPS``), otherwise the time of the upgrade. Rows that
  have a value are not touched;
- ``asset_transactions.financial_transaction_id`` gets its index;
- the enum type ``nav_service_type``, which no column uses, is dropped
  (``ledgers.nav_service_type`` is varchar plus CHECK).

Never edit this file.
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

# (table, column, the row's own column to fill a NULL from, or None).
# created_at comes before updated_at: when both are NULL, the second takes
# what the first was given.
TIMESTAMPS = (
    ("accounts", "created_at", "updated_at"),
    ("accounts", "updated_at", "created_at"),
    ("amcs", "created_at", "updated_at"),
    ("amcs", "updated_at", "created_at"),
    ("ledgers", "created_at", "updated_at"),
    ("ledgers", "updated_at", "created_at"),
    ("mutual_funds", "created_at", "updated_at"),
    ("mutual_funds", "updated_at", "created_at"),
    ("physical_assets", "created_at", "updated_at"),
    ("physical_assets", "updated_at", "created_at"),
    ("users", "created_at", "updated_at"),
    ("users", "updated_at", "created_at"),
    ("asset_transactions", "created_at", "transaction_date"),
    ("asset_types", "created_at", None),
    ("mf_transactions", "created_at", "transaction_date"),
    ("transactions", "created_at", "date"),
)


def upgrade() -> None:
    for table, column, source in TIMESTAMPS:
        value = f'COALESCE("{source}", now())' if source else "now()"
        op.execute(f'UPDATE public.{table} SET "{column}" = {value} WHERE "{column}" IS NULL')
        op.alter_column(
            table, column,
            existing_type=sa.DateTime(timezone=(table, column) == ("amcs", "updated_at")),
            nullable=False,
        )

    op.create_index(
        "idx_asset_transactions_financial_transaction_id",
        "asset_transactions",
        ["financial_transaction_id"],
    )
    op.execute("DROP TYPE public.nav_service_type")


def downgrade() -> None:
    # Cashio has no downgrades: roll back with a backup restore, or fix forward.
    raise NotImplementedError("Cashio migrations are not reversible; restore a backup instead.")

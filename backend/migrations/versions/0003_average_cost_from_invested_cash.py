"""Recalculate every held fund's average cost from its invested cash.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-29

Until 26.5.3 a trade worked out ``mutual_funds.average_cost_per_unit`` from
the stored, already rounded average, so it drifted away from
``total_invested_cash / total_units``. The app now always uses that division;
this brings the stored averages into line with it. Only that column changes.

Funds with no units, or with no invested cash recorded, are left as they are:
there is nothing to calculate an average from.

Never edit this file.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE public.mutual_funds
        SET average_cost_per_unit = round(total_invested_cash / total_units, 4)
        WHERE total_units > 0
          AND total_invested_cash > 0
          AND average_cost_per_unit <> round(total_invested_cash / total_units, 4)
        """
    )


def downgrade() -> None:
    # Cashio has no downgrades: roll back with a backup restore, or fix forward.
    raise NotImplementedError("Cashio migrations are not reversible; restore a backup instead.")

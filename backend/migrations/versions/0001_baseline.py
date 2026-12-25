"""Baseline: the Cashio schema as of 26.4.0.

Revision ID: 0001
Revises:
Create Date: 2026-12-25

This revision builds exactly the schema the production database had when
Alembic was introduced (it grew out of the SQL migrations removed in April
2026 plus ``create_all``): ``pg_dump -s`` of a database upgraded to here is
the same as ``tests/data/prod_schema_26.4.0.sql``, which
``tests/test_migrations.py`` checks. That is what makes it honest to stamp an
existing database as 0001 without running anything.

So it keeps what a clean design would not: column order as history left it,
16 nullable timestamp columns, ``amcs.updated_at`` as the only timestamptz,
``ledgers.nav_service_type`` as varchar plus CHECK next to an unused enum type
of the same name, and no index on ``asset_transactions.financial_transaction_id``.
Later revisions tidy up.

Rendered by Alembic from a reflection of that schema, then edited by hand:
SERIAL primary keys, explicit enum types, the CHECK expressions as PostgreSQL
stores them, and the users <-> ledgers foreign-key cycle (the second key is
added once both tables exist). Never edit this file.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# create_type=False: the types are created once, explicitly, in upgrade().
ACCOUNT_SUBTYPE = postgresql.ENUM(
    "current_account", "savings_account", "isa", "fixed_deposit", "recurring_deposit",
    "pension", "gift_card", "cash", "fixed_asset", "depreciating_asset", "insurance",
    "savings_scheme", "credit_card", "loan", "other",
    name="account_subtype",
    create_type=False,
)
ACCOUNT_TYPE = postgresql.ENUM("asset", "liability", name="account_type", create_type=False)
ASSET_TRANSACTION_TYPE = postgresql.ENUM(
    "buy", "sell",
    name="asset_transaction_type",
    create_type=False,
)
BUDGET_PERIOD = postgresql.ENUM("monthly", "yearly", name="budget_period", create_type=False)
CATEGORY_TYPE = postgresql.ENUM("income", "expense", name="category_type", create_type=False)
MF_TRANSACTION_TYPE = postgresql.ENUM(
    "buy", "sell", "switch_out", "switch_in",
    name="mf_transaction_type",
    create_type=False,
)
NAV_SERVICE_TYPE = postgresql.ENUM("india", "uk", name="nav_service_type", create_type=False)
TRANSFER_TYPE = postgresql.ENUM("source", "destination", name="transfer_type", create_type=False)


def upgrade() -> None:
    bind = op.get_bind()
    for enum in (
        ACCOUNT_SUBTYPE, ACCOUNT_TYPE, ASSET_TRANSACTION_TYPE, BUDGET_PERIOD,
        CATEGORY_TYPE, MF_TRANSACTION_TYPE, NAV_SERVICE_TYPE, TRANSFER_TYPE,
    ):
        # NAV_SERVICE_TYPE is used by no column; production has it all the same.
        enum.create(bind, checkfirst=False)

    op.create_table("users",
        sa.Column("user_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("full_name", sa.String(length=100), nullable=False),
        sa.Column("username", sa.String(length=50), nullable=False),
        sa.Column("email", sa.String(length=100), nullable=False),
        sa.Column("hashed_password", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("default_ledger_id", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("user_id", name="users_pkey"),
        sa.UniqueConstraint("email", name="users_email_key"),
        sa.UniqueConstraint("username", name="users_username_key"),
    )

    op.create_table("ledgers",
        sa.Column("ledger_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=100), nullable=True),
        sa.Column("currency_symbol", sa.String(length=10), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("nav_service_type", sa.String(length=10), server_default=sa.text("'india'::character varying"), nullable=False),
        sa.CheckConstraint(
            "(nav_service_type)::text = ANY (ARRAY[('india'::character varying)::text, "
            "('uk'::character varying)::text])",
            name="ledgers_nav_service_type_check",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name="ledgers_user_id_fkey"),
        sa.PrimaryKeyConstraint("ledger_id", name="ledgers_pkey"),
        sa.UniqueConstraint("user_id", "name", name="uq_user_ledger_name"),
    )

    op.create_table("accounts",
        sa.Column("account_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.String(length=100), nullable=True),
        sa.Column("type", ACCOUNT_TYPE, nullable=False),
        sa.Column("opening_balance", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("balance", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("net_balance", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("subtype", ACCOUNT_SUBTYPE, server_default=sa.text("'other'::account_subtype"), nullable=False),
        sa.Column("owner", sa.String(length=100), nullable=True),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="accounts_ledger_id_fkey"),
        sa.PrimaryKeyConstraint("account_id", name="accounts_pkey"),
        sa.UniqueConstraint("ledger_id", "name", name="uq_ledger_account_name"),
    )
    op.create_index("idx_accounts_ledger_subtype", "accounts", ["ledger_id", "subtype"])

    op.create_table("amcs",
        sa.Column("amc_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=True, comment="Timestamp when the AMC was last updated"),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="amcs_ledger_id_fkey"),
        sa.PrimaryKeyConstraint("amc_id", name="amcs_pkey"),
        sa.UniqueConstraint("ledger_id", "name", name="uq_ledger_amc_name"),
    )
    op.create_index("idx_amcs_ledger_id", "amcs", ["ledger_id"])

    op.create_table("api_tokens",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("last4", sa.String(length=4), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name="api_tokens_user_id_fkey", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="api_tokens_pkey"),
        sa.UniqueConstraint("token_hash", name="api_tokens_token_hash_key"),
    )
    op.create_index("idx_api_tokens_token_hash", "api_tokens", ["token_hash"])
    op.create_index("idx_api_tokens_user_id", "api_tokens", ["user_id"])

    op.create_table("asset_types",
        sa.Column("asset_type_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("unit_name", sa.String(length=50), nullable=False),
        sa.Column("unit_symbol", sa.String(length=10), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="asset_types_ledger_id_fkey"),
        sa.PrimaryKeyConstraint("asset_type_id", name="asset_types_pkey"),
        sa.UniqueConstraint("ledger_id", "name", name="uq_ledger_asset_type_name"),
    )
    op.create_index("idx_asset_types_ledger_id", "asset_types", ["ledger_id"])

    op.create_table("categories",
        sa.Column("category_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("parent_category_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("type", CATEGORY_TYPE, nullable=False),
        sa.Column("is_group", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(["parent_category_id"], ["categories.category_id"], name="categories_parent_category_id_fkey"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name="categories_user_id_fkey"),
        sa.PrimaryKeyConstraint("category_id", name="categories_pkey"),
        sa.UniqueConstraint("parent_category_id", "name", name="uq_parent_category_name"),
    )

    op.create_table("refresh_tokens",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name="refresh_tokens_user_id_fkey", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="refresh_tokens_pkey"),
        sa.UniqueConstraint("token_hash", name="refresh_tokens_token_hash_key"),
    )
    op.create_index("idx_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"])
    op.create_index("idx_refresh_tokens_user_id", "refresh_tokens", ["user_id"])

    op.create_table("tags",
        sa.Column("tag_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name="tags_user_id_fkey"),
        sa.PrimaryKeyConstraint("tag_id", name="tags_pkey"),
        sa.UniqueConstraint("user_id", "name", name="uq_user_tag_name"),
    )

    op.create_table("budgets",
        sa.Column("budget_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("period", BUDGET_PERIOD, nullable=False),
        sa.Column("amount", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("amount > (0)::numeric", name="budgets_amount_check"),
        sa.ForeignKeyConstraint(["category_id"], ["categories.category_id"], name="budgets_category_id_fkey", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="budgets_ledger_id_fkey", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"], name="budgets_user_id_fkey", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("budget_id", name="budgets_pkey"),
        sa.UniqueConstraint("user_id", "ledger_id", "category_id", "period", name="uq_budget_user_ledger_category_period"),
    )
    op.create_index("idx_budgets_category_id", "budgets", ["category_id"])
    op.create_index("idx_budgets_ledger_id", "budgets", ["ledger_id"])
    op.create_index("idx_budgets_user_id", "budgets", ["user_id"])

    op.create_table("mutual_funds",
        sa.Column("mutual_fund_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("amc_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("total_units", sa.Numeric(precision=15, scale=3), nullable=False),
        sa.Column("average_cost_per_unit", sa.Numeric(precision=15, scale=4), nullable=False),
        sa.Column("latest_nav", sa.Numeric(precision=15, scale=4), nullable=False),
        sa.Column("last_nav_update", sa.DateTime(), nullable=True),
        sa.Column("current_value", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("total_realized_gain", sa.Numeric(precision=15, scale=4), nullable=False),
        sa.Column("total_invested_cash", sa.Numeric(precision=15, scale=4), nullable=False),
        sa.Column("external_cash_invested", sa.Numeric(precision=15, scale=4), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("plan", sa.String(length=50), nullable=True, comment="Plan type (e.g., Direct Growth, Regular Reinvestment)"),
        sa.Column("code", sa.String(length=50), nullable=True, comment="Unique code for the mutual fund"),
        sa.Column("owner", sa.String(length=100), nullable=True, comment="Owner name (optional) - allows same fund names for different owners"),
        sa.Column("asset_class", sa.String(length=50), nullable=True, comment="Asset class (Equity, Debt, Hybrid, Others)"),
        sa.Column("asset_sub_class", sa.String(length=50), nullable=True, comment="Asset sub-class (e.g., large cap, mid cap for equity)"),
        sa.ForeignKeyConstraint(["amc_id"], ["amcs.amc_id"], name="mutual_funds_amc_id_fkey"),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="mutual_funds_ledger_id_fkey"),
        sa.PrimaryKeyConstraint("mutual_fund_id", name="mutual_funds_pkey"),
    )
    op.create_index("idx_mutual_funds_amc_id", "mutual_funds", ["amc_id"])
    op.create_index("idx_mutual_funds_ledger_id", "mutual_funds", ["ledger_id"])
    op.create_index("idx_mutual_funds_ledger_name_owner", "mutual_funds", ["ledger_id", "name", sa.literal_column("COALESCE(owner, ''::character varying)")], unique=True)

    op.create_table("physical_assets",
        sa.Column("physical_asset_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("asset_type_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("total_quantity", sa.Numeric(precision=15, scale=6), nullable=False),
        sa.Column("average_cost_per_unit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("latest_price_per_unit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("last_price_update", sa.DateTime(), nullable=True),
        sa.Column("current_value", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["asset_type_id"], ["asset_types.asset_type_id"], name="physical_assets_asset_type_id_fkey"),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="physical_assets_ledger_id_fkey"),
        sa.PrimaryKeyConstraint("physical_asset_id", name="physical_assets_pkey"),
        sa.UniqueConstraint("ledger_id", "name", name="uq_ledger_physical_asset_name"),
    )
    op.create_index("idx_physical_assets_asset_type_id", "physical_assets", ["asset_type_id"])
    op.create_index("idx_physical_assets_ledger_id", "physical_assets", ["ledger_id"])

    op.create_table("transactions",
        sa.Column("transaction_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=True),
        sa.Column("credit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("debit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("date", sa.DateTime(), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("is_split", sa.Boolean(), nullable=False),
        sa.Column("is_transfer", sa.Boolean(), nullable=False),
        sa.Column("transfer_id", sa.UUID(), nullable=True),
        sa.Column("transfer_type", TRANSFER_TYPE, nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("is_asset_transaction", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("is_mf_transaction", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("store", sa.String(length=200), nullable=True, comment="Optional store name where the transaction occurred"),
        sa.Column("location", sa.String(length=200), nullable=True, comment="Optional location where the transaction occurred"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.account_id"], name="transactions_account_id_fkey"),
        sa.ForeignKeyConstraint(["category_id"], ["categories.category_id"], name="transactions_category_id_fkey"),
        sa.PrimaryKeyConstraint("transaction_id", name="transactions_pkey"),
    )
    op.create_index("idx_transactions_account_id", "transactions", ["account_id"])
    op.create_index("idx_transactions_account_id_date", "transactions", ["account_id", "date"])
    op.create_index("idx_transactions_category_id", "transactions", ["category_id"])
    op.create_index("idx_transactions_date", "transactions", ["date"])
    op.create_index("idx_transactions_is_asset_transaction", "transactions", ["is_asset_transaction"])
    op.create_index("idx_transactions_is_mf_transaction", "transactions", ["is_mf_transaction"])

    op.create_table("asset_transactions",
        sa.Column("asset_transaction_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("physical_asset_id", sa.Integer(), nullable=False),
        sa.Column("transaction_type", ASSET_TRANSACTION_TYPE, nullable=False),
        sa.Column("quantity", sa.Numeric(precision=15, scale=6), nullable=False),
        sa.Column("price_per_unit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("total_amount", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("financial_transaction_id", sa.Integer(), nullable=False),
        sa.Column("transaction_date", sa.DateTime(), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.account_id"], name="asset_transactions_account_id_fkey"),
        sa.ForeignKeyConstraint(["financial_transaction_id"], ["transactions.transaction_id"], name="asset_transactions_financial_transaction_id_fkey"),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="asset_transactions_ledger_id_fkey"),
        sa.ForeignKeyConstraint(["physical_asset_id"], ["physical_assets.physical_asset_id"], name="asset_transactions_physical_asset_id_fkey"),
        sa.PrimaryKeyConstraint("asset_transaction_id", name="asset_transactions_pkey"),
    )
    op.create_index("idx_asset_transactions_account_id", "asset_transactions", ["account_id"])
    op.create_index("idx_asset_transactions_asset_id", "asset_transactions", ["physical_asset_id"])
    op.create_index("idx_asset_transactions_date", "asset_transactions", ["transaction_date"])
    op.create_index("idx_asset_transactions_ledger_id", "asset_transactions", ["ledger_id"])

    op.create_table("mf_transactions",
        sa.Column("mf_transaction_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ledger_id", sa.Integer(), nullable=False),
        sa.Column("mutual_fund_id", sa.Integer(), nullable=False),
        sa.Column("transaction_type", MF_TRANSACTION_TYPE, nullable=False),
        sa.Column("units", sa.Numeric(precision=15, scale=3), nullable=False),
        sa.Column("nav_per_unit", sa.Numeric(precision=15, scale=4), nullable=False),
        sa.Column("total_amount", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("target_fund_id", sa.Integer(), nullable=True),
        sa.Column("financial_transaction_id", sa.Integer(), nullable=True),
        sa.Column("transaction_date", sa.DateTime(), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("linked_transaction_id", sa.Integer(), nullable=True),
        sa.Column("realized_gain", sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column("cost_basis_of_units_sold", sa.Numeric(precision=15, scale=2), nullable=True),
        sa.Column("amount_excluding_charges", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("other_charges", sa.Numeric(precision=15, scale=2), server_default=sa.text("0"), nullable=False),
        sa.Column("linked_charge_transaction_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.account_id"], name="mf_transactions_account_id_fkey"),
        sa.ForeignKeyConstraint(["financial_transaction_id"], ["transactions.transaction_id"], name="mf_transactions_financial_transaction_id_fkey"),
        sa.ForeignKeyConstraint(["ledger_id"], ["ledgers.ledger_id"], name="mf_transactions_ledger_id_fkey"),
        sa.ForeignKeyConstraint(["linked_charge_transaction_id"], ["transactions.transaction_id"], name="mf_transactions_linked_charge_transaction_id_fkey"),
        sa.ForeignKeyConstraint(["mutual_fund_id"], ["mutual_funds.mutual_fund_id"], name="mf_transactions_mutual_fund_id_fkey"),
        sa.ForeignKeyConstraint(["target_fund_id"], ["mutual_funds.mutual_fund_id"], name="mf_transactions_target_fund_id_fkey"),
        sa.PrimaryKeyConstraint("mf_transaction_id", name="mf_transactions_pkey"),
    )
    op.create_index("idx_mf_transactions_account_id", "mf_transactions", ["account_id"])
    op.create_index("idx_mf_transactions_date", "mf_transactions", ["transaction_date"])
    op.create_index("idx_mf_transactions_financial_transaction_id", "mf_transactions", ["financial_transaction_id"])
    op.create_index("idx_mf_transactions_ledger_id", "mf_transactions", ["ledger_id"])
    op.create_index("idx_mf_transactions_linked_charge_transaction_id", "mf_transactions", ["linked_charge_transaction_id"])
    op.create_index("idx_mf_transactions_linked_transaction_id", "mf_transactions", ["linked_transaction_id"])
    op.create_index("idx_mf_transactions_mutual_fund_id", "mf_transactions", ["mutual_fund_id"])
    op.create_index("idx_mf_transactions_target_fund_id", "mf_transactions", ["target_fund_id"])

    op.create_table("transaction_splits",
        sa.Column("split_id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=True, comment="Category for this split; NULL for the transfer portion of a transfer-with-fee"),
        sa.Column("credit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("debit", sa.Numeric(precision=15, scale=2), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=True),
        sa.ForeignKeyConstraint(["category_id"], ["categories.category_id"], name="transaction_splits_category_id_fkey"),
        sa.ForeignKeyConstraint(["transaction_id"], ["transactions.transaction_id"], name="transaction_splits_transaction_id_fkey"),
        sa.PrimaryKeyConstraint("split_id", name="transaction_splits_pkey"),
    )

    op.create_table("transaction_tags",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("transaction_id", sa.Integer(), nullable=False),
        sa.Column("tag_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["tag_id"], ["tags.tag_id"], name="transaction_tags_tag_id_fkey", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["transaction_id"], ["transactions.transaction_id"], name="transaction_tags_transaction_id_fkey", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="transaction_tags_pkey"),
        sa.UniqueConstraint("transaction_id", "tag_id", name="uq_transaction_tag"),
    )
    op.create_index("idx_transaction_tags_tag_id", "transaction_tags", ["tag_id"])
    op.create_index("idx_transaction_tags_transaction_id", "transaction_tags", ["transaction_id"])
    op.create_index("idx_transaction_tags_transaction_id_tag_id", "transaction_tags", ["transaction_id", "tag_id"])

    # The other half of the users <-> ledgers cycle.
    op.create_foreign_key(
        "users_default_ledger_id_fkey", "users", "ledgers",
        ["default_ledger_id"], ["ledger_id"], ondelete="SET NULL",
    )


def downgrade() -> None:
    # Cashio has no downgrades, and this one would drop every table.
    raise NotImplementedError("Cashio migrations are not reversible; restore a backup instead.")

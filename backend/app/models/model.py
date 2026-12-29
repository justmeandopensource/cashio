from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    UUID as SQLUUID,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.connection import Base


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    full_name: Mapped[str] = mapped_column(String(100), nullable=False)
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(100), nullable=False)
    # use_alter: users and ledgers reference each other, so this key is added
    # once both tables exist.
    default_ledger_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ledgers.ledger_id", ondelete="SET NULL", use_alter=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    ledgers = relationship("Ledger", back_populates="user", foreign_keys="[Ledger.user_id]")
    categories = relationship("Category", back_populates="user")
    tags = relationship("Tag", back_populates="user")
    refresh_tokens = relationship("RefreshToken", back_populates="user", cascade="all, delete-orphan")
    api_tokens = relationship("APIToken", back_populates="user", cascade="all, delete-orphan")


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    user = relationship("User", back_populates="refresh_tokens")

    __table_args__ = (
        Index("idx_refresh_tokens_user_id", "user_id"),
        Index("idx_refresh_tokens_token_hash", "token_hash"),
    )


class APIToken(Base):
    """Long-lived personal API token for programmatic access (e.g. the rb1n
    assistant). Only the SHA256 hash is stored; the plaintext is shown once at
    creation. Grants the owning user's full access; revocable, optionally expiring."""

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    last4: Mapped[str] = mapped_column(String(4), nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    user = relationship("User", back_populates="api_tokens")

    __table_args__ = (
        Index("idx_api_tokens_user_id", "user_id"),
        Index("idx_api_tokens_token_hash", "token_hash"),
    )


class IdempotencyKey(Base):
    """The answer a write got, kept for a day so that a retry with the same
    ``Idempotency-Key`` gets it again instead of writing twice (see
    app/database/idempotency.py). The answer is NULL only while the request
    that claimed the key is still running, which no other request can see."""

    __tablename__ = "idempotency_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_body: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    response_content_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_idempotency_keys_user_key"),
        Index("idx_idempotency_keys_created_at", "created_at"),
    )


class AuditLog(Base):
    """One changed row. Only the ``cashio_audit`` trigger writes here (revision
    0006; see app/database/audit.py). No foreign keys: an entry outlives the
    rows it names. The request columns are NULL for a change made outside the
    API."""

    __tablename__ = "audit_log"

    audit_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    txid: Mapped[int] = mapped_column(BigInteger, nullable=False)
    request_id: Mapped[UUID | None] = mapped_column(SQLUUID, nullable=True)
    actor: Mapped[str | None] = mapped_column(String(20), nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    api_token_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ledger_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    operation: Mapped[str | None] = mapped_column(String(200), nullable=True)
    table_name: Mapped[str] = mapped_column(String(63), nullable=False)
    row_pk: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    before: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        CheckConstraint("action IN ('insert', 'update', 'delete')", name="audit_log_action_check"),
        Index("idx_audit_log_request_id", "request_id"),
        Index("idx_audit_log_row", "table_name", "row_pk"),
    )


class Ledger(Base):
    __tablename__ = "ledgers"

    ledger_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.user_id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(100), nullable=True)
    currency_symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # varchar + CHECK, not an enum: a bad value is a constraint violation (409).
    nav_service_type: Mapped[str] = mapped_column(
        String(10), default="india", server_default="india", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    user = relationship("User", back_populates="ledgers", foreign_keys=[user_id])
    accounts = relationship("Account", back_populates="ledger")
    asset_types = relationship("AssetType", back_populates="ledger")
    physical_assets = relationship("PhysicalAsset", back_populates="ledger")
    asset_transactions = relationship("AssetTransaction", back_populates="ledger")
    amcs = relationship("Amc", back_populates="ledger")
    mutual_funds = relationship("MutualFund", back_populates="ledger")
    mf_transactions = relationship("MfTransaction", back_populates="ledger")

    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_user_ledger_name"),
        # Written the way PostgreSQL stores it, so a schema built from the
        # models compares equal to one built by the migrations.
        CheckConstraint(
            "(nav_service_type)::text = ANY (ARRAY[('india'::character varying)::text, "
            "('uk'::character varying)::text])",
            name="ledgers_nav_service_type_check",
        ),
    )


class Account(Base):
    __tablename__ = "accounts"

    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(String(100), nullable=True)
    type: Mapped[str] = mapped_column(Enum("asset", "liability", name="account_type"), nullable=False)
    subtype: Mapped[str] = mapped_column(
        Enum(
            "current_account", "savings_account", "isa", "fixed_deposit", "recurring_deposit",
            "pension", "gift_card", "cash", "fixed_asset", "depreciating_asset",
            "insurance", "savings_scheme",
            "credit_card", "loan", "other",
            name="account_subtype",
        ),
        nullable=False,
        default="other",
        server_default="other",
    )
    owner: Mapped[str | None] = mapped_column(String(100), nullable=True)
    opening_balance: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    balance: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    net_balance: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    ledger = relationship("Ledger", back_populates="accounts")
    transactions = relationship("Transaction", back_populates="account")
    asset_transactions = relationship("AssetTransaction", back_populates="account")
    mf_transactions = relationship("MfTransaction", back_populates="account")

    __table_args__ = (
        UniqueConstraint("ledger_id", "name", name="uq_ledger_account_name"),
        Index("idx_accounts_ledger_subtype", "ledger_id", "subtype"),
    )


class Category(Base):
    __tablename__ = "categories"

    category_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.user_id"), nullable=False)
    parent_category_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("categories.category_id"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(Enum("income", "expense", name="category_type"), nullable=False)
    is_group: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    user = relationship("User", back_populates="categories")
    parent_category = relationship(
        "Category", remote_side=[category_id], back_populates="child_categories"
    )
    child_categories = relationship("Category", back_populates="parent_category")

    __table_args__ = (
        UniqueConstraint("parent_category_id", "name", name="uq_parent_category_name"),
    )


class Transaction(Base):
    __tablename__ = "transactions"

    transaction_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.account_id"), nullable=False)
    category_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("categories.category_id"), nullable=True)
    credit: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    debit: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    store: Mapped[str | None] = mapped_column(
        String(200), nullable=True, comment="Optional store name where the transaction occurred"
    )
    location: Mapped[str | None] = mapped_column(
        String(200), nullable=True, comment="Optional location where the transaction occurred"
    )
    is_split: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_transfer: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_asset_transaction: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    is_mf_transaction: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    transfer_id: Mapped[UUID | None] = mapped_column(SQLUUID, nullable=True)
    transfer_type: Mapped[str | None] = mapped_column(
        Enum("source", "destination", name="transfer_type"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    account = relationship("Account", back_populates="transactions")
    category = relationship("Category")
    splits = relationship(
        "TransactionSplit", back_populates="transaction", cascade="all, delete-orphan"
    )
    tags = relationship(
        "Tag", secondary="transaction_tags", back_populates="transactions"
    )

    __table_args__ = (
        # The rules every money row must follow, as revision 0004 adds them.
        CheckConstraint(
            "(credit > 0 AND debit = 0) OR (debit > 0 AND credit = 0)",
            name="transactions_one_side_check",
        ),
        CheckConstraint(
            "is_transfer = (transfer_id IS NOT NULL) AND is_transfer = (transfer_type IS NOT NULL)",
            name="transactions_transfer_fields_check",
        ),
        CheckConstraint(
            "is_transfer::int + is_mf_transaction::int + is_asset_transaction::int <= 1",
            name="transactions_one_kind_check",
        ),
        Index("uq_transactions_transfer_leg", "transfer_id", "transfer_type", unique=True),
        Index("idx_transactions_account_id", "account_id"),
        Index("idx_transactions_category_id", "category_id"),
        Index("idx_transactions_date", "date"),
        Index("idx_transactions_account_id_date", "account_id", "date"),
        Index("idx_transactions_is_asset_transaction", "is_asset_transaction"),
        Index("idx_transactions_is_mf_transaction", "is_mf_transaction"),
    )


class TransactionSplit(Base):
    __tablename__ = "transaction_splits"

    split_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transactions.transaction_id"), nullable=False
    )
    category_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("categories.category_id"), nullable=True,
        comment="Category for this split; NULL for the transfer portion of a transfer-with-fee",
    )
    credit: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    debit: Mapped[Decimal] = mapped_column(Numeric(15, 2), default=0.00, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)

    transaction = relationship("Transaction", back_populates="splits")
    category = relationship("Category")

    __table_args__ = (
        # 0/0 is allowed: a split of 0.004 is accepted and rounds to nothing
        CheckConstraint(
            "credit >= 0 AND debit >= 0 AND NOT (credit > 0 AND debit > 0)",
            name="transaction_splits_amounts_check",
        ),
    )


class Tag(Base):
    __tablename__ = "tags"

    tag_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.user_id"), nullable=False)
    name: Mapped[str] = mapped_column(String(50), nullable=False)

    user = relationship("User", back_populates="tags")

    transactions = relationship(
        "Transaction", secondary="transaction_tags", back_populates="tags"
    )

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_user_tag_name"),)


class TransactionTag(Base):
    __tablename__ = "transaction_tags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("transactions.transaction_id", ondelete="CASCADE"),
        nullable=False,
    )
    tag_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tags.tag_id", ondelete="CASCADE"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("transaction_id", "tag_id", name="uq_transaction_tag"),
        Index("idx_transaction_tags_transaction_id", "transaction_id"),
        Index("idx_transaction_tags_tag_id", "tag_id"),
        Index("idx_transaction_tags_transaction_id_tag_id", "transaction_id", "tag_id"),
    )


class AssetType(Base):
    __tablename__ = "asset_types"

    asset_type_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)  # "Gold", "Silver", "Platinum"
    unit_name: Mapped[str] = mapped_column(String(50), nullable=False)  # "grams", "kilograms", "ounces"
    unit_symbol: Mapped[str] = mapped_column(String(10), nullable=False)  # "g", "kg", "oz"
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    ledger = relationship("Ledger", back_populates="asset_types")
    physical_assets = relationship("PhysicalAsset", back_populates="asset_type")

    __table_args__ = (
        UniqueConstraint("ledger_id", "name", name="uq_ledger_asset_type_name"),
        Index("idx_asset_types_ledger_id", "ledger_id"),
    )


class PhysicalAsset(Base):
    __tablename__ = "physical_assets"

    physical_asset_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    asset_type_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("asset_types.asset_type_id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)  # "My Gold Collection"
    total_quantity: Mapped[Decimal] = mapped_column(
        Numeric(15, 6), default=0, nullable=False
    )  # Total units owned
    average_cost_per_unit: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), default=0, nullable=False
    )  # Average cost per unit
    latest_price_per_unit: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), default=0, nullable=False
    )  # Manual latest price
    last_price_update: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # When price was last updated
    current_value: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), default=0, nullable=False
    )  # Auto-calculated: quantity * latest_price
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    ledger = relationship("Ledger", back_populates="physical_assets")
    asset_type = relationship("AssetType", back_populates="physical_assets")
    asset_transactions = relationship(
        "AssetTransaction", back_populates="physical_asset"
    )

    __table_args__ = (
        CheckConstraint("total_quantity >= 0", name="physical_assets_total_quantity_check"),
        UniqueConstraint("ledger_id", "name", name="uq_ledger_physical_asset_name"),
        Index("idx_physical_assets_ledger_id", "ledger_id"),
        Index("idx_physical_assets_asset_type_id", "asset_type_id"),
    )


class AssetTransaction(Base):
    __tablename__ = "asset_transactions"

    asset_transaction_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    physical_asset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("physical_assets.physical_asset_id"), nullable=False
    )
    transaction_type: Mapped[str] = mapped_column(
        Enum("buy", "sell", name="asset_transaction_type"), nullable=False
    )
    quantity: Mapped[Decimal] = mapped_column(Numeric(15, 6), nullable=False)
    price_per_unit: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    account_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.account_id"), nullable=False)
    financial_transaction_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("transactions.transaction_id"), nullable=False
    )
    transaction_date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    ledger = relationship("Ledger", back_populates="asset_transactions")
    physical_asset = relationship("PhysicalAsset", back_populates="asset_transactions")
    account = relationship("Account", back_populates="asset_transactions")
    financial_transaction = relationship("Transaction")

    __table_args__ = (
        CheckConstraint("quantity > 0", name="asset_transactions_quantity_check"),
        Index("idx_asset_transactions_ledger_id", "ledger_id"),
        Index("idx_asset_transactions_asset_id", "physical_asset_id"),
        Index("idx_asset_transactions_account_id", "account_id"),
        Index("idx_asset_transactions_date", "transaction_date"),
        Index("idx_asset_transactions_financial_transaction_id", "financial_transaction_id"),
    )


class Amc(Base):
    __tablename__ = "amcs"

    amc_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)  # "HDFC", "ICICI", "SBI"
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    # The one timestamptz column: amc_crud writes timezone-aware values to it.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=func.now(),
        server_default=text("CURRENT_TIMESTAMP"),
        comment="Timestamp when the AMC was last updated",
    )

    ledger = relationship("Ledger", back_populates="amcs")
    mutual_funds = relationship("MutualFund", back_populates="amc")

    __table_args__ = (
        UniqueConstraint("ledger_id", "name", name="uq_ledger_amc_name"),
        Index("idx_amcs_ledger_id", "ledger_id"),
    )


class MutualFund(Base):
    __tablename__ = "mutual_funds"

    mutual_fund_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    amc_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("amcs.amc_id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)  # "HDFC Mid Cap Fund"
    plan: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="Plan type (e.g., Direct Growth, Regular Reinvestment)"
    )
    code: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="Unique code for the mutual fund"
    )
    owner: Mapped[str | None] = mapped_column(
        String(100), nullable=True,
        comment="Owner name (optional) - allows same fund names for different owners",
    )
    total_units: Mapped[Decimal] = mapped_column(
        Numeric(15, 3), default=0, nullable=False
    )  # Balance units held (3 decimal places)
    average_cost_per_unit: Mapped[Decimal] = mapped_column(
        Numeric(15, 4), default=0, nullable=False
    )  # Average cost per unit
    latest_nav: Mapped[Decimal] = mapped_column(
        Numeric(15, 4), default=0, nullable=False
    )  # Latest NAV price (4 decimal places)
    last_nav_update: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # When NAV was last updated
    current_value: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), default=0, nullable=False
    )  # Auto-calculated: total_units * latest_nav
    total_realized_gain: Mapped[Decimal] = mapped_column(
        Numeric(15, 4), default=0, nullable=False
    )  # Cumulative realized gains from sales/switches
    total_invested_cash: Mapped[Decimal] = mapped_column(
        Numeric(15, 4), default=0, nullable=False
    )  # Total cost basis of units currently held in this fund (including switches)
    external_cash_invested: Mapped[Decimal] = mapped_column(
        Numeric(15, 4), default=0, nullable=False
    )  # Total cash invested from external sources (excluding switches)
    asset_class: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="Asset class (Equity, Debt, Hybrid, Others)"
    )
    asset_sub_class: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="Asset sub-class (e.g., large cap, mid cap for equity)"
    )
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())

    ledger = relationship("Ledger", back_populates="mutual_funds")
    amc = relationship("Amc", back_populates="mutual_funds")
    mf_transactions = relationship(
        "MfTransaction", foreign_keys="[MfTransaction.mutual_fund_id]", back_populates="mutual_fund"
    )
    target_fund_transactions = relationship(
        "MfTransaction", foreign_keys="[MfTransaction.target_fund_id]", back_populates="target_fund"
    )

    __table_args__ = (
        CheckConstraint("total_units >= 0", name="mutual_funds_total_units_check"),
        Index("idx_mutual_funds_ledger_id", "ledger_id"),
        Index("idx_mutual_funds_amc_id", "amc_id"),
        Index("idx_mutual_funds_ledger_name_owner", "ledger_id", "name", text("COALESCE(owner, '')"), unique=True),
    )


class Budget(Base):
    __tablename__ = "budgets"

    budget_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id", ondelete="CASCADE"), nullable=False)
    category_id: Mapped[int] = mapped_column(Integer, ForeignKey("categories.category_id", ondelete="CASCADE"), nullable=False)
    period: Mapped[str] = mapped_column(Enum("monthly", "yearly", name="budget_period"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), server_default=func.now())

    user = relationship("User")
    ledger = relationship("Ledger")
    category = relationship("Category")

    __table_args__ = (
        UniqueConstraint("user_id", "ledger_id", "category_id", "period", name="uq_budget_user_ledger_category_period"),
        CheckConstraint("amount > 0", name="budgets_amount_check"),
        Index("idx_budgets_user_id", "user_id"),
        Index("idx_budgets_ledger_id", "ledger_id"),
        Index("idx_budgets_category_id", "category_id"),
    )


class MfTransaction(Base):
    __tablename__ = "mf_transactions"

    mf_transaction_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ledger_id: Mapped[int] = mapped_column(Integer, ForeignKey("ledgers.ledger_id"), nullable=False)
    mutual_fund_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("mutual_funds.mutual_fund_id"), nullable=False
    )
    transaction_type: Mapped[str] = mapped_column(
        Enum("buy", "sell", "switch_out", "switch_in", name="mf_transaction_type"),
        nullable=False,
    )
    units: Mapped[Decimal] = mapped_column(Numeric(15, 3), nullable=False)
    nav_per_unit: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    amount_excluding_charges: Mapped[Decimal] = mapped_column(Numeric(15, 2), nullable=False)
    other_charges: Mapped[Decimal] = mapped_column(
        Numeric(15, 2), nullable=False, default=0, server_default=text("0")
    )
    account_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("accounts.account_id"), nullable=True)
    target_fund_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("mutual_funds.mutual_fund_id"), nullable=True)
    financial_transaction_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("transactions.transaction_id"), nullable=True
    )
    linked_charge_transaction_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("transactions.transaction_id"), nullable=True)
    transaction_date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    linked_transaction_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    realized_gain: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)
    cost_basis_of_units_sold: Mapped[Decimal | None] = mapped_column(Numeric(15, 2), nullable=True)

    ledger = relationship("Ledger", back_populates="mf_transactions")
    mutual_fund = relationship("MutualFund", foreign_keys=[mutual_fund_id], back_populates="mf_transactions")
    account = relationship("Account", back_populates="mf_transactions")
    target_fund = relationship("MutualFund", foreign_keys=[target_fund_id], back_populates="target_fund_transactions")
    financial_transaction = relationship("Transaction", foreign_keys=[financial_transaction_id])
    linked_charge_transaction = relationship("Transaction", foreign_keys=[linked_charge_transaction_id])

    __table_args__ = (
        CheckConstraint("units > 0", name="mf_transactions_units_check"),
        Index("idx_mf_transactions_ledger_id", "ledger_id"),
        Index("idx_mf_transactions_mutual_fund_id", "mutual_fund_id"),
        Index("idx_mf_transactions_account_id", "account_id"),
        Index("idx_mf_transactions_target_fund_id", "target_fund_id"),
        Index("idx_mf_transactions_date", "transaction_date"),
        Index("idx_mf_transactions_financial_transaction_id", "financial_transaction_id"),
        Index("idx_mf_transactions_linked_charge_transaction_id", "linked_charge_transaction_id"),
        Index("idx_mf_transactions_linked_transaction_id", "linked_transaction_id"),
    )

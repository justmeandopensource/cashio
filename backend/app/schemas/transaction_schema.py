from datetime import datetime
from decimal import Decimal
from uuid import UUID
from app.schemas import JsonDecimal
from typing import List, Literal, Optional

from pydantic import (BaseModel, ConfigDict, Field, field_validator,
                      model_validator)

from app.schemas.tag_schema import Tag, TagCreate


class LabelUsage(BaseModel):
    """A distinct store/location value with how often and when it was used."""

    name: str
    count: int
    last_used: Optional[datetime] = None


class TransactionSplitCreate(BaseModel):
    category_id: Optional[int] = None
    credit: JsonDecimal = Decimal("0")
    debit: JsonDecimal = Decimal("0")
    notes: Optional[str] = None

    @model_validator(mode="after")
    def validate_credit_debit(self):
        if self.credit < 0 or self.debit < 0:
            raise ValueError("credit and debit must be non-negative")
        if self.credit > 0 and self.debit > 0:
            raise ValueError("credit and debit cannot both be set on the same split")
        return self


class TransactionSplit(BaseModel, str_strip_whitespace=True):
    split_id: int
    transaction_id: int
    category_id: Optional[int] = None
    credit: JsonDecimal
    debit: JsonDecimal
    notes: Optional[str]

    model_config = ConfigDict(from_attributes=True)


class TransactionSplitResponse(TransactionSplit):
    category_name: Optional[str] = None


class MatchedSplitInfo(BaseModel):
    split_id: int
    category_id: int
    category_name: str
    debit: JsonDecimal
    credit: JsonDecimal
    notes: Optional[str] = None


class TransactionCreate(BaseModel):
    account_id: int
    category_id: Optional[int] = None
    type: Literal["income", "expense"]
    credit: JsonDecimal = Decimal("0")
    debit: JsonDecimal = Decimal("0")
    date: datetime
    notes: Optional[str] = None
    store: Optional[str] = None
    location: Optional[str] = None
    # Link flags: set only by the transfer and asset code. The income and
    # expense endpoints refuse any value other than false/null (400).
    is_transfer: bool = False
    transfer_id: Optional[str] = None
    transfer_type: Optional[str] = None
    is_split: bool = False
    is_asset_transaction: bool = False
    splits: Optional[List[TransactionSplitCreate]] = None
    tags: Optional[List[TagCreate]] = None

    @model_validator(mode="after")
    def validate_credit_debit(self):
        if self.credit < 0 or self.debit < 0:
            raise ValueError("credit and debit must be non-negative")
        if self.credit > 0 and self.debit > 0:
            raise ValueError("credit and debit cannot both be set on the same transaction")
        if self.credit == 0 and self.debit == 0 and not self.is_split:
            raise ValueError("either credit or debit must be greater than 0")
        return self


def _check_update_amounts(credit, debit, what: str) -> None:
    """Shared rule for partial updates: an omitted amount counts as 0 here."""
    credit = credit or Decimal("0")
    debit = debit or Decimal("0")
    if credit < 0 or debit < 0:
        raise ValueError("credit and debit must be non-negative")
    if credit > 0 and debit > 0:
        raise ValueError(f"credit and debit cannot both be set on the same {what}")


class TransactionSplitUpdate(BaseModel):
    category_id: Optional[int] = None
    credit: Optional[JsonDecimal] = None
    debit: Optional[JsonDecimal] = None
    notes: Optional[str] = None

    @model_validator(mode="after")
    def validate_credit_debit(self):
        _check_update_amounts(self.credit, self.debit, "split")
        return self


class TransactionUpdate(BaseModel):
    account_id: Optional[int] = None
    category_id: Optional[int] = None
    type: Optional[Literal["income", "expense"]] = None
    credit: Optional[JsonDecimal] = None
    debit: Optional[JsonDecimal] = None
    date: Optional[datetime] = None
    notes: Optional[str] = None
    store: Optional[str] = None
    location: Optional[str] = None
    is_split: Optional[bool] = None
    # Accepted for compatibility only: the update refuses a change (400).
    is_asset_transaction: Optional[bool] = None
    splits: Optional[List[TransactionSplitUpdate]] = None
    tags: Optional[List[TagCreate]] = None

    @model_validator(mode="after")
    def validate_credit_debit(self):
        # Both 0 is left to the final-state check: a partial update can't
        # know the stored side here.
        _check_update_amounts(self.credit, self.debit, "transaction")
        return self


class Transaction(BaseModel, str_strip_whitespace=True):
    transaction_id: int
    account_id: int
    account_name: Optional[str] = None
    category_id: Optional[int] = None
    category_name: Optional[str] = None
    credit: JsonDecimal
    debit: JsonDecimal
    date: datetime
    notes: Optional[str]
    store: Optional[str]
    location: Optional[str]
    is_split: bool
    is_transfer: bool
    is_cross_ledger_transfer: bool = False
    is_asset_transaction: bool
    is_mf_transaction: bool
    transfer_id: Optional[str]
    transfer_type: Optional[str]
    created_at: datetime
    tags: Optional[List[Tag]] = None
    filter_matched_split: Optional[MatchedSplitInfo] = None
    split_category_names: Optional[List[str]] = None
    transfer_source_account_name: Optional[str] = None
    transfer_destination_account_name: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)

    @field_validator("transfer_id", mode="before")
    @classmethod
    def transfer_id_as_str(cls, value):
        # The column is a UUID; endpoints that return the ORM row used to
        # fail here with a 500 after their change had been committed.
        return str(value) if isinstance(value, UUID) else value


class PaginatedTransactionResponse(BaseModel):
    transactions: List[Transaction]
    total_transactions: int
    total_pages: int
    current_page: int
    per_page: int
    total_credit: JsonDecimal = Decimal("0")
    total_debit: JsonDecimal = Decimal("0")
    net_amount: JsonDecimal = Decimal("0")


class LedgerTransaction(Transaction):
    # Filled with include=splits. Not on Transaction: endpoints that return the
    # ORM row would then load the splits of every answer.
    splits: Optional[List[TransactionSplitResponse]] = None


class LedgerTransactionsResponse(PaginatedTransactionResponse):
    transactions: List[LedgerTransaction]  # type: ignore[assignment]


class TransferCreate(BaseModel):
    source_account_id: int
    destination_account_id: int
    source_amount: JsonDecimal
    destination_amount: Optional[JsonDecimal] = None
    date: datetime
    notes: Optional[str] = None
    tags: Optional[List[TagCreate]] = None
    fee_amount: Optional[JsonDecimal] = None
    fee_category_id: Optional[int] = None

    @model_validator(mode="after")
    def validate_transfer(self):
        if self.source_account_id == self.destination_account_id:
            raise ValueError("source and destination accounts must be different")
        if self.source_amount <= 0:
            raise ValueError("source_amount must be greater than 0")
        if self.destination_amount is not None and self.destination_amount <= 0:
            raise ValueError("destination_amount must be greater than 0")
        if self.fee_amount is not None and self.fee_amount <= 0:
            raise ValueError("fee_amount must be greater than 0")
        return self





class TransferUpdate(BaseModel):
    """Whole-object update of a transfer.

    `source_amount` excludes the fee; the source is debited source_amount +
    fee_amount. Fee rules:
    - `fee_amount` > 0 sets the fee and needs `fee_category_id`.
    - `fee_amount` null or 0 means no fee, and removes an existing one.
    - `fee_amount` absent from the request is refused (400) when the transfer
      has a fee: older clients sent the fee-inclusive debit as source_amount
      and no fee, which dropped the fee and over-credited the destination.
    """

    source_account_id: int
    destination_account_id: int
    source_amount: JsonDecimal
    destination_amount: Optional[JsonDecimal] = None
    date: datetime
    notes: Optional[str] = None
    tags: Optional[List[TagCreate]] = None
    fee_amount: Optional[JsonDecimal] = None
    fee_category_id: Optional[int] = None

    @model_validator(mode="after")
    def validate_transfer(self):
        if self.source_account_id == self.destination_account_id:
            raise ValueError("source and destination accounts must be different")
        if self.source_amount <= 0:
            raise ValueError("source_amount must be greater than 0")
        if self.destination_amount is not None and self.destination_amount <= 0:
            raise ValueError("destination_amount must be greater than 0")
        if self.fee_amount is not None and self.fee_amount < 0:
            raise ValueError("fee_amount must not be negative")
        return self


class TransferTransactionResponse(BaseModel):
    source_transaction: Transaction
    destination_transaction: Transaction
    source_account_name: str
    destination_account_name: str
    source_ledger_name: str
    destination_ledger_name: str
    source_ledger_id: Optional[int] = None
    destination_ledger_id: Optional[int] = None
    transfer_amount: JsonDecimal = Field(
        description="Amount leaving the source, excluding the fee"
    )
    fee_amount: JsonDecimal = Field(
        default=Decimal("0"), description="Transfer fee; 0 when there is none"
    )
    fee_category_id: Optional[int] = None
    fee_category_name: Optional[str] = None

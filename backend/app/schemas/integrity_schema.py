from datetime import datetime
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field

from app.schemas import JsonDecimal


class IntegrityEntity(BaseModel):
    """What a finding is about.

    type is one of account, transaction, split, transfer, mf_transaction,
    mutual_fund, asset_transaction, physical_asset. A transfer's id is its
    transfer_id (UUID string); every other id is the row's integer key.
    """

    type: str
    id: Union[int, str]
    name: Optional[str] = None


class IntegrityFinding(BaseModel):
    severity: Literal["error", "warning"]
    code: str
    entity: IntegrityEntity
    message: str
    stored: Optional[JsonDecimal] = None
    expected: Optional[JsonDecimal] = None
    difference: Optional[JsonDecimal] = None  # stored - expected
    tolerance: Optional[JsonDecimal] = None
    details: dict[str, Any] = Field(default_factory=dict)


class IntegrityChecked(BaseModel):
    """How many rows of each kind the report looked at."""

    accounts: int = 0
    transactions: int = 0
    split_parents: int = 0
    transfers: int = 0
    mf_transactions: int = 0
    mutual_funds: int = 0
    asset_transactions: int = 0
    physical_assets: int = 0


class IntegritySummary(BaseModel):
    errors: int
    warnings: int
    by_code: dict[str, int]
    checked: IntegrityChecked
    truncated: bool


class IntegrityReport(BaseModel):
    ledger_id: int
    ledger_name: str
    generated_at: datetime
    app_version: str
    ok: bool  # True when there are no errors (warnings allowed)
    summary: IntegritySummary
    findings: list[IntegrityFinding]

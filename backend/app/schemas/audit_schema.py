from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

Action = Literal["insert", "update", "delete"]


class AuditRequest(BaseModel):
    """One request that changed something."""

    request_id: UUID
    at: datetime
    actor: str  # "web" (login) or "api_token"
    api_token_id: int | None
    api_token_name: str | None
    ledger_id: int | None  # from the request's path
    operation: str  # method and route, e.g. "POST /ledger/{ledger_id}/transaction/expense"


class ChangedRows(BaseModel):
    table: str
    action: Action
    row_ids: list[int]


class AuditEntry(AuditRequest):
    changes: list[ChangedRows]


class AuditList(BaseModel):
    entries: list[AuditEntry]
    next_before_id: int | None  # pass as before_id for the next page; null on the last


class RowChange(BaseModel):
    table: str
    row_id: int
    action: Action
    before: dict[str, Any] | None  # whole row for a delete, changed columns for an update
    after: dict[str, Any] | None  # whole row for an insert, changed columns for an update


class AuditDetail(AuditRequest):
    changes: list[RowChange]

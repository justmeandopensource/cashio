from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas import JsonDecimal

GroupBy = Literal[
    "year", "month", "category", "parent_category", "store", "location", "tag", "account", "owner"
]


class ReportFilters(BaseModel):
    """The query string of a report (a list is given by repeating the parameter)."""

    model_config = {"extra": "forbid"}  # a misspelt filter must not give a total of everything

    group_by: list[GroupBy] = Field(default=[], max_length=2, description="Up to two, e.g. month and store")
    from_date: date | None = Field(default=None, description="First day, YYYY-MM-DD")
    to_date: date | None = Field(default=None, description="Last day, included")
    category_type: Literal["income", "expense"] | None = None
    category_id: int | None = Field(default=None, description="A group includes all categories below it")
    account_id: int | None = None
    owner: str | None = Field(default=None, description="Account owner")
    store: str | None = None
    location: str | None = None
    match: Literal["exact", "contains"] = Field(
        default="exact", description="How store and location are compared; never case-sensitive"
    )
    tags: list[Annotated[str, Field(min_length=1)]] = []
    tags_match: Literal["any", "all"] = "any"
    search_text: str | None = Field(default=None, description="Text in the notes of the row or of the split")
    limit: int = Field(default=500, ge=1, le=5000, description="Most rows to return; totals are never cut")


class Amounts(BaseModel):
    expense: JsonDecimal  # net of refunds
    income: JsonDecimal
    entries: int  # a split transaction has one entry per split


class ReportRow(Amounts):
    # What the row is about: the group_by names, plus category_id,
    # parent_category_id or account_id. null means "none", e.g. no store.
    group: dict[str, str | int | None]


class Report(BaseModel):
    rows: list[ReportRow]
    truncated: bool  # there are more rows than limit
    totals: Amounts  # over all matching entries, each counted once
    uncategorised_entries: int  # matching rows left out because they have no category

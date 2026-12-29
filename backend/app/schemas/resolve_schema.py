from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class Kind(str, Enum):
    account = "account"
    fund = "fund"
    category = "category"
    tag = "tag"
    store = "store"
    location = "location"


class Candidate(BaseModel):
    id: int | None = Field(description="None for a store or location, which are only text")
    name: str
    owner: str | None = Field(default=None, description="Accounts and funds")
    plan: str | None = Field(default=None, description="Funds")
    type: str | None = Field(default=None, description="Categories: income or expense")
    is_group: bool | None = Field(default=None, description="Categories")
    parent: str | None = Field(default=None, description="Categories: the group it is in")
    count: int | None = Field(default=None, description="Stores and locations: transactions")


class Resolution(BaseModel):
    match: Candidate | None = Field(description="The one record meant, or null")
    found_by: Literal["id", "name", "partial", "similar"] | None = Field(
        description="How the candidates were found. Similar ones are only suggestions"
    )
    candidates: list[Candidate]
    total: int = Field(description="Number of candidates before the list was cut")

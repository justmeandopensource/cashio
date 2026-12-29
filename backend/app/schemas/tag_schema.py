from pydantic import BaseModel, ConfigDict, Field


class TagCreate(BaseModel, str_strip_whitespace=True):
    name: str = Field(..., min_length=1, max_length=50)


class Tag(BaseModel):
    tag_id: int
    user_id: int
    name: str

    model_config = ConfigDict(from_attributes=True)

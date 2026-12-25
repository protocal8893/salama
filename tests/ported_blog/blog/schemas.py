from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class PostIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    body: str = ""


class PostPatch(BaseModel):
    title: str | None = None
    body: str | None = None


class PostOut(PostIn):
    model_config = ConfigDict(from_attributes=True)
    id: int
    created: datetime
    owner_id: int


class UserIn(BaseModel):
    username: str = Field(pattern="^[a-z]+$")
    password: str


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    is_active: bool
    posts: list[PostOut] = []


class Token(BaseModel):
    access_token: str
    token_type: str


class Page(BaseModel):
    total: int
    items: list[PostOut]

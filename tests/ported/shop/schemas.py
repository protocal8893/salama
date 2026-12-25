from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator

T = TypeVar("T")


class Role(str, Enum):
    customer = "customer"
    admin = "admin"


class Category(str, Enum):
    books = "books"
    games = "games"
    toys = "toys"


class UserCreate(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", examples=["ann@example.com"])
    name: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=8)
    password_again: str

    @model_validator(mode="after")
    def same(self):
        if self.password != self.password_again:
            raise ValueError("passwords do not match")
        return self


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: str
    name: str
    role: Role
    created: datetime


class Token(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


class ProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    price: Decimal = Field(gt=0, decimal_places=2)
    stock: Annotated[int, Field(ge=0)] = 0
    category: Category
    tags: set[str] = set()

    @field_validator("name")
    @classmethod
    def tidy(cls, v: str) -> str:
        return v.strip().title()


class ProductPatch(BaseModel):
    name: str | None = None
    price: Decimal | None = Field(None, gt=0)
    stock: int | None = Field(None, ge=0)


class ProductOut(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
    id: int
    name: str
    price: Decimal
    stock: int
    category: Category
    tags: list[str]
    image_url: str | None = Field(None, serialization_alias="imageUrl")

    @computed_field
    @property
    def available(self) -> bool:
        return self.stock > 0


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    next: str | None = None


class Card(BaseModel):
    method: Literal["card"]
    last4: str = Field(pattern=r"^\d{4}$")


class Transfer(BaseModel):
    method: Literal["transfer"]
    bank: str


class OrderLine(BaseModel):
    product_id: int
    quantity: int = Field(gt=0, le=100)


class OrderIn(BaseModel):
    lines: list[OrderLine] = Field(min_length=1)
    payment: Annotated[Card | Transfer, Field(discriminator="method")]


class OrderOut(BaseModel):
    id: int
    status: str
    total: Decimal
    created: datetime
    lines: list[OrderLine]


class Problem(BaseModel):
    code: str
    message: str

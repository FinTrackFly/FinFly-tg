from datetime import date
from typing import Literal, TypedDict

from pydantic import BaseModel, Field, field_validator

from finfly.core.constants import CATEGORY_NAMES


class ReceiptItem(BaseModel):
    """Позиция чека. Цена — полная стоимость строки."""

    name: str
    quantity: float = 1
    price: str = Field(
        description="Стоимость строки десятичной строкой",
        coerce_numbers_to_str=True,
    )


class ParsedReceipt(BaseModel):
    """Чек или уведомление банка. Неизвестные поля оставляются пустыми."""

    is_receipt: bool = Field(
        description="Истина для чека, SMS, push или строки банковской выписки"
    )
    kind: str = Field(
        description="expense, income, own_transfer, refund или пусто",
    )
    merchant: str = Field(description="Магазин или контрагент")
    total: str = Field(description="Итог десятичной строкой, без валюты")
    currency: str = Field(description="Код валюты ISO 4217 или пусто")
    date: str = Field(description="Дата YYYY-MM-DD или пусто")
    card_last4: str = ""
    category: str = ""
    items: list[ReceiptItem] = Field(default_factory=list)
    items_complete: bool = False
    discounts_accounted: bool = False
    comparable_item_total: bool = False

    @field_validator("kind", "total", "currency", "category", mode="before")
    @classmethod
    def optional_text(cls, value):
        return "" if value is None else str(value)


class CategoryChoice(BaseModel):
    """Выбирает категорию расхода из списка FinFly."""

    category: Literal[CATEGORY_NAMES]


class ReceiptState(TypedDict, total=False):
    user_id: int
    trace_id: str
    deadline: float
    image: bytes | None
    raw_text: str
    focused_text: str
    checked_date: date | None
    receipt: ParsedReceipt | None
    category: str | None
    description: str
    errors: list[str]
    action: str
    retries: int

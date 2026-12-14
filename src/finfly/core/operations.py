import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import StrEnum

from finfly.core.constants import CATEGORY_NAMES, CURRENCY_SYMBOLS
from finfly.core.texts import NO_MERCHANT


CLARIFICATION_VALUES = {
    "kind": (None,),
    "merchant": ("", NO_MERCHANT),
    "amount": (None,),
    "currency": (None,),
    "purchase_date": (None,),
    "category": (None, ""),
}


def missing_fields(tx):
    return [
        field
        for field, values in CLARIFICATION_VALUES.items()
        if getattr(tx, field) in values
    ]


class OperationType(StrEnum):
    EXPENSE = "expense"
    INCOME = "income"
    OWN_TRANSFER = "own_transfer"
    REFUND = "refund"


TYPE_LABELS = {
    OperationType.EXPENSE: "Расход",
    OperationType.INCOME: "Доход",
    OperationType.OWN_TRANSFER: "Свой перевод",
    OperationType.REFUND: "Возврат",
}
FIXED_CATEGORIES = {
    OperationType.INCOME: "Доход",
    OperationType.OWN_TRANSFER: "Свой перевод",
}
MAX_MINOR = 2**63 - 1
CENT = Decimal("0.01")


def normalize_currency(value: str | None) -> str:
    code = (value or "").strip().upper()
    if code not in CURRENCY_SYMBOLS:
        raise ValueError("Валюта: " + ", ".join(CURRENCY_SYMBOLS))
    return code


def to_minor(value, *, allow_zero=False) -> int:
    try:
        cleaned = "".join(str(value).split()).replace(",", ".")
        number = Decimal(cleaned)
        if not number.is_finite() or not 0 <= number <= MAX_MINOR:
            raise ValueError
        minor = int(number.quantize(CENT, rounding=ROUND_HALF_UP) * 100)
        if not (0 if allow_zero else 1) <= minor <= MAX_MINOR:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError(
            "Укажи положительную сумму, например 125,50."
        ) from None
    return minor


def operation_category(kind, category):
    if kind in FIXED_CATEGORIES:
        return FIXED_CATEGORIES[kind]
    return category if category in CATEGORY_NAMES else None


DATE_TOKENS = re.compile(
    r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4})(?!\d)"
)


def explicit_date(raw: str) -> date | None:
    candidates = set()
    for token in DATE_TOKENS.findall(raw):
        try:
            if "/" in token:
                day, month, _ = token.split("/")
                if int(day) <= 12 and int(month) <= 12 and day != month:
                    continue
            candidates.add(input_date(token.replace("/", ".")))
        except ValueError:
            continue
    return next(iter(candidates)) if len(candidates) == 1 else None


def input_date(value: str) -> date:
    parts = value.split(".")
    if len(parts) == 3 and len(parts[2]) == 4:
        day, month, year = parts
        value = f"{year}-{month.zfill(2)}-{day.zfill(2)}"
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
    except ValueError:
        raise ValueError("Укажи дату ДД.ММ.ГГГГ или ГГГГ-ММ-ДД.") from None
    return parsed

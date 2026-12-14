import re
from datetime import timedelta
from decimal import Decimal

from finfly.core.constants import CURRENCY_SYMBOLS
from finfly.core.operations import input_date, normalize_currency, to_minor
from finfly.core.texts import NO_MERCHANT
from finfly.services.stats import get_options, local_today, user_timezone

SYMBOLS = {symbol: code for code, symbol in CURRENCY_SYMBOLS.items()}
SYMBOLS["руб"] = "RUB"
CODES = "|".join(re.escape(code) for code in (*CURRENCY_SYMBOLS, *SYMBOLS))
MANUAL_LINE = re.compile(
    r"(?P<merchant>.+?)\s+"
    r"(?P<amount>[+−-]?[0-9]+(?:[ \u00a0][0-9]{3})*(?:[.,][0-9]+)?)"
    rf"(?:\s*(?P<currency>{CODES}))?"
    r"(?:\s+(?P<day>сегодня|[0-9./-]{3,}))?",
    re.I,
)
MANUAL_HINT = "Напиши «Кофе 350 ₽ сегодня» или заполни поля по шагам."
PROMPTS = {
    "merchant": "Введи название операции.",
    "amount": "Введи сумму, например 350 или 125,50.",
    "currency": "Введи валюту: RUB, USD, EUR, GBP, CNY или KZT.",
    "purchase_date": "Напиши «сегодня» или дату, например 12.12.2026.",
}


async def field_value(user_id, field, value):
    value = value.strip()
    if field == "merchant":
        if not (0 < len(value) <= 128 and value != NO_MERCHANT):
            raise ValueError("Введи название длиной до 128 символов.")
        return value
    if field == "amount":
        return Decimal(to_minor(value)).scaleb(-2)
    if field == "currency":
        return normalize_currency(SYMBOLS.get(value.casefold(), value))
    if field == "purchase_date":
        if value.casefold() in {"сегодня", "вчера"}:
            options = await get_options(user_id)
            today = local_today(
                user_timezone(options.get("timezone", "+00:00"))
            )
            return today - timedelta(days=value.casefold() == "вчера")
        return input_date(value)
    raise ValueError("Выбери поле для изменения.")


async def parse_manual_line(user_id, text):
    match = MANUAL_LINE.fullmatch(text.strip())
    if not match:
        raise ValueError("Проверь формат. " + MANUAL_HINT)
    fields = {
        "merchant": await field_value(user_id, "merchant", match["merchant"]),
        "amount": await field_value(user_id, "amount", match["amount"]),
    }
    if match["currency"]:
        fields["currency"] = await field_value(
            user_id, "currency", match["currency"]
        )
    if match["day"]:
        try:
            fields["purchase_date"] = await field_value(
                user_id,
                "purchase_date",
                match["day"],
            )
        except ValueError:
            pass  # The preview offers a direct date prompt.
    return fields

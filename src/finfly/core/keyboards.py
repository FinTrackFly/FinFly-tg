from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

from finfly.core.texts import (
    BTN_ADVICE,
    BTN_MORE,
    BTN_HISTORY,
    BTN_STATS,
    MENU_PLACEHOLDER,
)
from finfly.core.operations import OperationType, missing_fields
from finfly.core.utils import format_money
from finfly.db.models import Transaction

###
### Callback data
###


class TxAction(CallbackData, prefix="tx2"):
    """Действие с операцией: open, category, card, delete, count, back."""

    action: str
    tx_id: int


class HistoryAction(CallbackData, prefix="hist"):
    owner: int
    view: str
    page: int


class AnalysisAction(CallbackData, prefix="an"):
    owner: int
    action: str
    value: str = ""


PERIOD_INCOME_VIEW = "income_period"
HISTORY_FILTER_LABELS = {
    "all": "Все",
    "income": "Доходы",
    "expense": "Расходы",
}


class ManualAction(CallbackData, prefix="man"):
    owner: int
    action: str


class TxCategory(CallbackData, prefix="txcat"):
    """Выбор категории операции (индекс в CATEGORY_NAMES)."""

    tx_id: int
    index: int


class TxCard(CallbackData, prefix="txcard"):
    """Выбор карты операции (0 — без карты)."""

    tx_id: int
    card_id: int


class StatsPeriod(CallbackData, prefix="stats"):
    """Период сводки в днях (0 — всё время)."""

    days: int


class CardAction(CallbackData, prefix="card2"):
    """Действие с картами: add, delete."""

    action: str
    card_id: int = 0


SKIP_CALLBACK = "skip"

###
### Клавиатуры
###


def main_menu_kb() -> ReplyKeyboardMarkup:
    """Главное меню под полем ввода."""
    builder = ReplyKeyboardBuilder()
    for text in (BTN_HISTORY, BTN_STATS, BTN_ADVICE, BTN_MORE):
        builder.button(text=text)
    builder.adjust(2)
    return builder.as_markup(
        resize_keyboard=True,
        input_field_placeholder=MENU_PLACEHOLDER,
    )


FIELD_LABELS = {
    "kind": "Тип",
    "merchant": "Название",
    "amount": "Сумма",
    "currency": "Валюта",
    "purchase_date": "Дата",
    "category": "Категория",
    "card_id": "Карта",
}
CLARIFY_LABELS = {
    "kind": "Выбрать тип",
    "merchant": "Указать название",
    "amount": "Ввести сумму",
    "currency": "Указать валюту",
    "purchase_date": "Указать дату",
    "category": "Выбрать категорию",
}


def with_history(action, history):
    if history:
        view, page = history
        return f"{action}~{view}~{page}"
    return action


def tx_callback(tx_id, action, history=None):
    return TxAction(action=with_history(action, history), tx_id=tx_id)


def transaction_kb(tx: Transaction, history=None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    pending = missing_fields(tx)
    if pending:
        label = (
            CLARIFY_LABELS[pending[0]]
            if len(pending) == 1
            else "Заполнить недостающие поля"
        )
        builder.button(
            text=label,
            style="primary",
            callback_data=tx_callback(tx.id, "complete", history),
        )
    for title, action in (("Изменить", "edit"), ("Подробнее", "details")):
        builder.button(
            text=title,
            callback_data=tx_callback(tx.id, action, history),
            style="primary" if action == "edit" and not pending else None,
        )
    if history:
        view, page = history
        builder.button(
            text="← К списку",
            callback_data=HistoryAction(
                owner=tx.user_id, view=view, page=page
            ),
        )
    builder.adjust(*(1, 2, 1) if pending else (2, 1))
    return builder.as_markup()


def short_amount(tx):
    if tx.amount is None:
        return "сумма?"
    number, _, symbol = format_money(tx.amount, tx.currency or "?").rpartition(
        " "
    )
    number = number.removesuffix(".00").replace(".", ",")
    sign = {
        OperationType.EXPENSE: "−",
        OperationType.INCOME: "+",
        OperationType.REFUND: "+",
    }.get(tx.kind, "")
    return f"{sign}{number} {symbol}"


def history_kb(
    transactions,
    user_id,
    view,
    page,
    last_page,
    pending=0,
    *,
    card_names=None,
    has_draft=False,
):
    builder = InlineKeyboardBuilder()
    if view == PERIOD_INCOME_VIEW:
        builder.button(
            text="← К сводке",
            callback_data=AnalysisAction(owner=user_id, action="summary"),
        )
    else:
        builder.button(
            text="Добавить вручную",
            style="primary",
            callback_data=ManualAction(
                owner=user_id, action=with_history("open", (view, page))
            ),
        )
        if view not in HISTORY_FILTER_LABELS:
            builder.button(
                text="Все операции",
                callback_data=HistoryAction(owner=user_id, view="all", page=0),
            )
        if has_draft:
            builder.button(
                text="Продолжить черновик",
                callback_data=ManualAction(owner=user_id, action="resume"),
            )
        if view != "pending" and pending:
            builder.button(
                text=f"Нужно уточнить · {pending}",
                callback_data=HistoryAction(
                    owner=user_id, view="pending", page=0
                ),
            )
        builder.button(
            text="Поиск по магазину",
            callback_data=ManualAction(owner=user_id, action="search"),
        )
    builder.adjust(1)
    if view in HISTORY_FILTER_LABELS:
        filters = InlineKeyboardBuilder()
        for kind, label in HISTORY_FILTER_LABELS.items():
            filters.button(
                text=f"✓ {label}" if kind == view else label,
                callback_data=HistoryAction(owner=user_id, view=kind, page=0),
            )
        filters.adjust(len(HISTORY_FILTER_LABELS))
        builder.attach(filters)
    entries = InlineKeyboardBuilder()
    card_names = card_names or {}
    for tx in transactions:
        day = (
            tx.purchase_date.strftime("%d.%m.%Y")
            if tx.purchase_date
            else "Дата?"
        )
        name = " ".join(tx.merchant.split())[:24]
        card = " ".join(card_names.get(tx.card_id, "").split())[:18]
        refund = "↩ " if tx.kind == OperationType.REFUND else ""
        label = f"{refund}{short_amount(tx)} · {name} · {day}"
        entries.button(
            text=f"{label} · {card}" if card else label,
            callback_data=tx_callback(tx.id, "open", (view, page)),
        )
    builder.attach(entries.adjust(1))
    navigation = InlineKeyboardBuilder()
    if page:
        navigation.button(
            text="← Новее",
            callback_data=HistoryAction(
                owner=user_id, view=view, page=page - 1
            ),
        )
    if page < last_page:
        navigation.button(
            text="Раньше →",
            callback_data=HistoryAction(
                owner=user_id, view=view, page=page + 1
            ),
        )
    builder.attach(navigation)
    return builder.as_markup()

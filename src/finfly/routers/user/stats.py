"""Интерфейс аналитики: данные и кнопки привязаны к владельцу."""

from __future__ import annotations

from datetime import timedelta

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import func, or_, select

from finfly.core import state as forms
from finfly.core.keyboards import (
    PERIOD_INCOME_VIEW,
    AnalysisAction,
    HistoryAction,
    StatsPeriod,
)
from finfly.core.texts import (
    BTN_ADVICE,
    BTN_CARDS,
    BTN_HELP,
    BTN_HISTORY,
    BTN_MORE,
    BTN_STATS,
    HELP_TEXT,
    NO_MERCHANT,
)
from finfly.db import engine as db_engine
from finfly.db.models import Transaction
from finfly.db.requests import get_cards
from finfly.routers.user.screens import render
from finfly.services.stats import (
    PERIODS,
    allow_action,
    amounts_text,
    build_summary,
    cashback_estimate,
    chart_svg,
    clear_option,
    csv_bytes,
    currency_groups,
    detect_anomalies,
    detect_subscriptions,
    display_money,
    forecast_month,
    format_comparison,
    format_metrics,
    format_summary,
    get_options,
    is_financial,
    is_purchase,
    load_transactions,
    local_today,
    operation_kind,
    owned,
    parse_cashback_rule,
    period_bounds,
    period_title,
    positive_int,
    read_view,
    select_transactions,
    set_option,
    signed_amount,
    split_text,
    stable_key,
    time_series,
    transaction_category,
    transaction_currency,
    transaction_date,
    user_timezone,
    xlsx_bytes,
)

router_stats = Router()
PAGE_SIZE = 8
FILTER_PAGE_SIZE = 12
EXPORT_LIMIT = 20_000
MENU_BUTTONS = {
    "📊 Сводка",
    "🧾 История",
    "💡 Рекомендации",
    BTN_STATS,
    BTN_ADVICE,
    BTN_CARDS,
    BTN_HISTORY,
    BTN_HELP,
    BTN_MORE,
}
FILTERS = {
    "category": "категорию",
    "card_id": "карту",
    "currency": "валюту",
    "merchant": "магазин",
}
REPORT_COMMANDS = (
    "compare",
    "daily",
    "weekly",
    "merchants",
    "forecast",
    "top",
    "details",
    "chart",
    "categories",
    "subscriptions",
    "security",
    "cashback_calc",
    "metrics",
)


def back_to(section):
    return ("Назад", section, "")


SECTIONS = {
    "menu": [
        ("Период", "periods", ""),
        ("Фильтры", "filters", ""),
        ("Отчёты", "reports", ""),
        (BTN_MORE, "more", ""),
    ],
    "reports": [
        ("Сравнить", "compare", ""),
        ("Список расходов", "details", 0),
        ("По дням", "daily", ""),
        ("По неделям", "weekly", ""),
        ("График", "chart", ""),
        ("Диаграмма категорий", "categories", ""),
        ("Крупнейшие покупки", "top", ""),
        ("Магазины", "merchants", ""),
        ("Прогноз месяца", "forecast", ""),
        ("Расчёт кэшбэка", "cashback_calc", ""),
        ("Экспорт", "export", ""),
        back_to("summary"),
    ],
    "more": [
        ("Карты", "cards", ""),
        ("Настройки", "settings", ""),
        ("Проверить операции", "security", ""),
        ("Подписки", "subscriptions", ""),
        ("Условия кэшбэка", "cashback", ""),
        ("Часовой пояс", "timezone", ""),
        ("Метрики", "metrics", ""),
        ("Помощь", "help", ""),
        back_to("summary"),
    ],
    "settings": [
        ("Часовой пояс", "timezone", "settings"),
        ("Данные и конфиденциальность", "privacy", ""),
        back_to("more"),
    ],
    "privacy": [
        ("Удалить мои данные", "delete_data", ""),
        back_to("settings"),
    ],
}

HELP = """Аналитика FinFly
/timezone — часовой пояс для границ периода
/stats — сводка, периоды, фильтры и меню
/history — операции и их исправление
/more — карты, настройки и помощь
/compare — сравнение с предыдущим периодом
/daily, /weekly — динамика по дням и неделям
/top — крупнейшие покупки по валютам
/merchants — магазины по сумме
/details — расходы и возвраты по страницам
/search магазин — поиск в выбранном периоде
/chart, /categories — изображения диаграмм SVG
/forecast — оценка расходов к концу месяца
/export — расходы и возвраты в CSV или Excel
/security — необычные операции
/subscriptions — вероятные подписки и отметка «важна»
/cashback — ставки и лимиты твоих карт
/cashback_calc — оценка кэшбэка за выбранный период
/advice — рекомендации, тема, краткость, объяснения
/ask вопрос — уточнение по имеющимся фактам
/preferences — пожелания и категории, на которых не экономить
/cancel_advice — остановить подготовку рекомендации
/analysis_cancel — отменить ввод даты/фильтра/условий
/metrics — показатели обработки операций

Сигналы основаны только на добавленных операциях.
Бот не получает списания из банка автоматически и не отменяет подписки сам."""


class AnalysisInput(StatesGroup):
    dates = State()
    merchant = State()
    cashback = State()
    timezone = State()


class LeaveAnalysisInput(BaseMiddleware):
    """Переход к картам/истории завершает только наш ввод, не FSM команды."""

    async def __call__(self, handler, event, data):
        text = (event.text or "").strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
        if text in {BTN_CARDS, BTN_HISTORY, "🧾 История"} or command in {
            "/cards",
            "/history",
            "/operations",
        }:
            state = data.get("state")
            if state is not None:
                current = await state.get_state() or ""
                if current.startswith(("AnalysisInput:", "AdviceInput:")):
                    await state.clear()
        return await handler(event, data)


router_stats.message.outer_middleware(LeaveAnalysisInput())


def keyboard(user_id: int, buttons: list[tuple], columns=2):
    builder = InlineKeyboardBuilder()
    for label, action, value in buttons:
        builder.button(
            text=label if len(label) <= 60 else label[:59] + "…",
            callback_data=AnalysisAction(
                owner=user_id, action=action, value=str(value)
            ),
        )
    builder.adjust(columns)
    return builder.as_markup()


def menu(user_id, section="menu"):
    columns = 1 if section in {"settings", "privacy"} else 2
    return keyboard(user_id, SECTIONS[section], columns)


def summary_menu(user_id, *, income, undated, incomplete=False):
    # КП-3 · Пётр обрабатывает HistoryAction, включая страницы и карточки.
    # Для доходов нужен именно income_period. Обычный income берёт все даты.
    builder = InlineKeyboardBuilder.from_markup(menu(user_id))
    links = InlineKeyboardBuilder()
    if income:
        links.button(
            text="Доходы",
            callback_data=HistoryAction(
                owner=user_id, view=PERIOD_INCOME_VIEW, page=0
            ),
        )
    if undated:
        links.button(
            text="Указать даты",
            callback_data=HistoryAction(owner=user_id, view="undated", page=0),
        )
    if incomplete:
        links.button(
            text="Уточнить операции",
            callback_data=HistoryAction(owner=user_id, view="pending", page=0),
        )
    return builder.attach(links).as_markup()


async def send_text(message, text, reply_markup=None, *, edit=False):
    parts = split_text(text)
    # У документа с графиком или экспортом есть подпись вместо текста.
    if edit and getattr(message, "text", None) and len(parts) == 1:
        await render(message.edit_text, text, reply_markup)
        return
    for index, part in enumerate(parts):
        await message.answer(
            part,
            parse_mode=None,
            reply_markup=reply_markup if index == len(parts) - 1 else None,
        )


async def user_cards(user_id):
    return [c for c in await get_cards(user_id) if c.user_id == user_id]


async def transactions_for(user_id, view, purpose=""):
    tz = user_timezone(view.get("timezone", "+00:00"))
    today = local_today(tz)
    start, end = (None, today + timedelta(days=1))
    if purpose == "subscriptions":
        start = today - timedelta(days=800)
    elif purpose == "security":
        start = today - timedelta(days=210)
    else:
        start, end = period_bounds(view, today)
        if purpose == "compare" and start is not None:
            try:
                start -= end - start
            except OverflowError as error:
                raise ValueError(
                    "Для сравнения выбери более позднюю дату начала."
                ) from error
    return owned(
        await load_transactions(user_id, start=start, end=end, tz=tz), user_id
    )


async def incomplete_counts(user_id):
    # КП-3 · Граф может подтвердить дату, но отклонить сумму, тип или
    # валюту. Не считаем одну запись дважды и не загружаем исходные чеки.
    day = Transaction.purchase_date
    missing_money_or_kind = or_(
        Transaction.amount_minor.is_(None),
        Transaction.currency.is_(None),
        Transaction.kind.is_(None),
    )
    query = select(
        func.count().filter(day.is_(None)),
        func.count().filter(day.is_not(None), missing_money_or_kind),
    ).where(Transaction.user_id == user_id)
    async with db_engine.session_maker() as session:
        return (await session.execute(query)).one()


def filter_text(view, cards):
    active = []
    for name, label in (
        ("currency", "Валюта"),
        ("category", "Категория расходов"),
        ("merchant", "Магазин"),
    ):
        if view.get(name):
            active.append(f"{label}: {view[name]}")
    if "card_id" in view:
        names = {card.id: card.name for card in cards} | {None: "Без карты"}
        active.append("Карта: " + names.get(view["card_id"], "Удалена"))
    return "\n\nФильтры\n" + "\n".join(active) if active else ""


async def leave_operation_form(user_id, options=None):
    # КП-3 · Убираем флаг ожидания текста при переходе из формы операции.
    # Сохранённый черновик остаётся доступен в «Операциях».
    pending = getattr(forms, "OPERATION_FORM_PENDING", None)
    if pending is None:
        return
    if options is None:
        options = await get_options(user_id, snapshot=pending)
    if options.get(pending):
        await clear_option(user_id, pending)


async def show_stats(message, user_id, *, edit=False):
    # КП-3 · Сохраняем только параметры. При возврате из карточки читаем
    # актуальные записи, в том числе после смены типа, даты или удаления.
    options = await get_options(user_id)
    await leave_operation_form(user_id, options)
    view = read_view(options)
    transactions = await transactions_for(user_id, view)
    cards = await user_cards(user_id)
    selected = select_transactions(transactions, view, user_id=user_id)
    summary = build_summary(selected)
    text = format_summary(summary, cards, period_title(view))
    text += filter_text(view, cards)
    text += f"\n\nГраницы периода по UTC{view['timezone']}."
    undated, incomplete = await incomplete_counts(user_id)
    if undated:
        text += (
            f"\nОпераций без даты в истории: {undated}."
            " До уточнения даты они не участвуют в расчётах."
        )
    if incomplete:
        text += (
            "\nОпераций с датой, но без суммы, валюты или типа в истории: "
            f"{incomplete}. Они пока не участвуют в расчётах."
        )
    await send_text(
        message,
        text,
        summary_menu(
            user_id,
            income=bool(summary.income),
            undated=undated,
            incomplete=incomplete,
        ),
        edit=edit,
    )


def with_period(view, period):
    if period not in PERIODS:
        raise ValueError("Неизвестный период.")
    result = dict(view, period=period)
    result.pop("start", None)
    result.pop("end", None)
    return result


async def save_view(user_id, view):
    # Часовой пояс — отдельная настройка для всех разделов FinFly.
    await set_option(
        user_id,
        "stats_view",
        {k: v for k, v in view.items() if k != "timezone"},
    )


async def build_stats_text(user_id: int, days: int) -> str:
    view = with_period(
        read_view(await get_options(user_id)),
        "all" if days == 0 else str(days),
    )
    transactions = await transactions_for(user_id, view)
    cards = await user_cards(user_id)
    return format_summary(
        build_summary(
            select_transactions(transactions, view, user_id=user_id)
        ),
        cards,
        period_title(view),
    )


@router_stats.message(Command("stats"))
@router_stats.message(F.text.in_({BTN_STATS, "📊 Сводка"}))
async def cmd_stats(message: Message, state: FSMContext):
    await state.clear()
    await show_stats(message, message.from_user.id)


async def show_more(message, user_id, *, edit=False):
    await leave_operation_form(user_id)
    await send_text(message, BTN_MORE, menu(user_id, "more"), edit=edit)


@router_stats.message(Command("more"))
@router_stats.message(F.text == BTN_MORE)
async def cmd_more(message: Message, state: FSMContext):
    await state.clear()
    await show_more(message, message.from_user.id)


@router_stats.message(
    StateFilter(forms.CardForm), F.text.in_({BTN_HISTORY, "🧾 История"})
)
@router_stats.message(
    StateFilter(forms.CardForm), Command("history", "operations")
)
async def history_from_card(message: Message, state: FSMContext):
    # Карты зарегистрированы раньше истории и принимают любое название.
    # Передаём кнопку «Операции» штатному обработчику до разбора названия.
    from finfly.routers.user.receipts import cmd_history

    await cmd_history(message, state)


@router_stats.callback_query(StatsPeriod.filter())
async def legacy_period(
    callback: CallbackQuery, callback_data: StatsPeriod, state: FSMContext
):
    await callback.answer()
    # Кнопки старого интерфейса допустимы только в личном чате владельца.
    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.id != callback.from_user.id
    ):
        return
    if callback_data.days not in {0, 7, 30}:
        return
    await state.clear()
    user_id = callback.from_user.id
    view = read_view(await get_options(user_id))
    period = "all" if callback_data.days == 0 else str(callback_data.days)
    await save_view(user_id, with_period(view, period))
    await show_stats(callback.message, user_id, edit=True)


async def purchase_history(user_id, view, purpose):
    # КП-3 · Для регулярности и аномалий нужна история длиннее периода
    # сводки. Окно задаёт transactions_for, фильтры остаются прежними.
    rows = await transactions_for(user_id, view, purpose)
    selected = select_transactions(
        rows, with_period(view, "all"), user_id=user_id
    )
    return [
        tx
        for tx in selected
        if is_purchase(tx)
        and (
            purpose != "subscriptions"
            or tx.merchant not in (None, "", NO_MERCHANT)
        )
    ]


async def show_subscriptions(
    message, user_id, transactions, options, subscriptions=None
):
    if subscriptions is None:
        subscriptions = detect_subscriptions(
            transactions, tz=user_timezone(options.get("timezone", "+00:00"))
        )
    await send_text(
        message,
        "Вероятные подписки по регулярным списаниям. Это совпадения в истории,"
        " а не подтверждение договора. После одного платежа подписку"
        " определить нельзя. Учитываются фильтры сводки и история"
        " списаний за последние 800 дней.",
    )
    if not subscriptions:
        await send_text(
            message,
            "Регулярных списаний пока не обнаружено. Для месячной подписки"
            " нужны хотя бы два похожих платежа в разные месяцы.",
            keyboard(user_id, [back_to("more")], 1),
        )
    for sub in subscriptions:
        status = options.get("subscription:" + sub["key"], "review")
        label = {
            "important": "Важная — не предлагать отмену",
            "dismissed": "Отмечена как не подписка",
            "review": "Проверь, нужна ли эта подписка",
        }.get(status, "Проверь, нужна ли эта подписка")
        text = (
            f"{sub['merchant']}\n"
            f"{display_money(sub['amount'], sub['currency'])},"
            f" {sub['cadence']}\nПовторений: {sub['count']}; последнее"
            f" списание: {sub['last']}\nОжидаемая следующая дата:"
            f" {sub['next']} (оценка)\n{label}"
        )
        if sub["trial"]:
            text += (
                "\nПеред серией найден небольшой платёж: возможно, пробный"
                " период сменился подпиской."
            )
        if status == "review":
            buttons = [
                ("Важна — оставить", "important", sub["key"]),
                ("Это не подписка", "dismiss", sub["key"]),
            ]
        else:
            buttons = [("Вернуть на проверку", "review", sub["key"])]
        await send_text(
            message, text, keyboard(user_id, buttons + [back_to("more")], 1)
        )


async def show_security(message, user_id, transactions, options):
    acknowledged = [
        int(key.split(":", 1)[1])
        for key, value in options.items()
        if key.startswith("ack:")
        and key.split(":", 1)[1].isascii()
        and key.split(":", 1)[1].isdecimal()
        and value
    ]
    alerts = detect_anomalies(
        transactions,
        acknowledged=acknowledged,
        tz=user_timezone(options.get("timezone", "+00:00")),
    )
    await send_text(
        message,
        "Проверка операций за последние 30 дней. Сигнал означает отличие от"
        " доступной истории, а не доказательство мошенничества. Проверь"
        " покупку сам. Если не узнаёшь её, свяжись с банком."
        " Применены фильтры сводки.",
    )
    if not alerts:
        await send_text(
            message,
            "Новых сигналов нет. При короткой истории сравнение ограничено;"
            " отсутствие сигналов не подтверждает безопасность всех операций.",
        )
    for alert in alerts:
        text = (
            f"{alert['date']} ·"
            f" {alert['merchant'] or NO_MERCHANT}\n"
            f"{display_money(alert['amount'], alert['currency'])}\n"
            + "\n".join(alert["reasons"])
        )
        await send_text(
            message,
            text,
            keyboard(user_id, [("Это моя покупка", "ack", alert["id"])], 1),
        )
    await send_text(
        message,
        "Регулярные списания проверяются отдельно в списке подписок.",
        keyboard(
            user_id,
            [("Проверить подписки", "subscriptions", ""), back_to("more")],
            1,
        ),
    )


def build_top_text(transactions, tz=None) -> str:
    tz = tz or user_timezone("+00:00")
    purchases = {}
    for tx in transactions:
        if is_purchase(tx):
            purchases.setdefault(transaction_currency(tx), []).append(tx)
    lines = ["Крупнейшие покупки выбранного периода"]
    for currency, rows in sorted(purchases.items()):
        lines.append("\n" + currency)
        largest = sorted(
            rows,
            key=lambda tx: (-signed_amount(tx), tx.id),
        )[:5]
        for number, tx in enumerate(largest, 1):
            lines.append(
                f"{number}. {transaction_date(tx, tz):%d.%m.%Y} —"
                f" {tx.merchant or NO_MERCHANT}: "
                f"{display_money(signed_amount(tx), currency)}"
            )
    return (
        "\n".join(lines) if purchases else "Покупок за выбранный период нет."
    )


def expense_rows(selected, tz):
    # Один и тот же порядок для страниц и ограничения размера выгрузки.
    return sorted(
        (tx for tx in selected if is_financial(tx)),
        key=lambda tx: (transaction_date(tx, tz), tx.id),
        reverse=True,
    )


def comparison_text(view, current, previous):
    start, end = period_bounds(view)
    lines = [
        f"Предыдущий период · {start - (end - start):%d.%m.%Y}"
        f" — {start - timedelta(days=1):%d.%m.%Y}",
        "Выбранный период · " + period_title(view),
    ]
    for code in sorted(previous.balance.keys() | current.balance.keys()):
        lines.append("\n" + code)
        for label, before, now in (
            ("Доходы", previous.income, current.income),
            ("Расходы с учётом возвратов", previous.totals, current.totals),
            ("Разница", previous.balance, current.balance),
        ):
            lines.append(
                f"{label}: {display_money(before.get(code, 0), code)} → "
                f"{display_money(now.get(code, 0), code)}"
            )
    lines += ["", format_comparison(current, previous)]
    return "\n".join(lines)


def cashback_text(selected, cards, options, tz):
    if not cards:
        return "Сначала добавь карту в разделе «Ещё» → «Карты»."
    card_ids = {card.id for card in cards}
    rules = [
        rule
        for rule in options.get("cashback_rules", [])
        if rule["card_id"] in card_ids
    ]
    if not rules:
        return "Укажи ставки и лимиты в разделе «Условия кэшбэка»."
    try:
        result = cashback_estimate(selected, cards, rules, tz)
    except ValueError as error:
        # При возвратах сервис не угадывает условия конкретного банка.
        return str(error)
    if not result["actual"]:
        return "За выбранный период нет покупок по этим фильтрам."
    return (
        "По использованным картам · "
        + amounts_text(result["actual"])
        + "\nЕсли выбирать карту с наибольшим кэшбэком для каждой покупки · "
        + amounts_text(result["planned"])
        + "\n\nОценка учитывает только выбранные покупки и заданные ставки."
        " Расходы вне выборки тоже могут уменьшить месячный лимит."
    )


async def report(message, user_id, action, value=""):
    if action == "metrics":
        # КП-3 · Для метрик нужны и черновики без даты, суммы или типа.
        # Фильтры сводки и выбранный период на этот отчёт не влияют.
        rows = await load_transactions(user_id, include_incomplete=True)
        back = keyboard(user_id, [back_to("more")], 1)
        await send_text(message, format_metrics(owned(rows, user_id)), back)
        return
    options = await get_options(user_id)
    view = read_view(options)
    if action in {"subscriptions", "security"}:
        history = await purchase_history(user_id, view, action)
        if action == "subscriptions":
            await show_subscriptions(message, user_id, history, options)
        else:
            await show_security(message, user_id, history, options)
        return
    if action == "compare" and view.get("period") == "all":
        await send_text(
            message,
            "Для сравнения выбери ограниченный период.",
            keyboard(user_id, [("Период", "periods", ""), back_to("reports")]),
        )
        return
    tz = user_timezone(view["timezone"])
    if action == "forecast":
        view = with_period(view, "month")
    transactions = await transactions_for(user_id, view, action)
    selected = select_transactions(transactions, view, user_id=user_id)
    summary = build_summary(selected)
    parent = "export" if action in {"csv", "xlsx"} else "reports"
    back = keyboard(user_id, [back_to(parent)], 1)
    if action == "compare":
        previous = build_summary(
            select_transactions(
                transactions, view, user_id=user_id, previous=True
            )
        )
        await send_text(
            message,
            comparison_text(view, summary, previous),
            back,
        )
    elif action in {"daily", "weekly"}:
        groups = time_series(selected, weekly=action == "weekly", tz=tz)
        lines = [
            (
                "Расходы по неделям (с понедельника)"
                if action == "weekly"
                else "Расходы по дням"
            ),
            period_title(view),
        ]
        for currency, points in groups.items():
            lines += ["\n" + currency] + [
                f"{day:%d.%m.%Y}: {display_money(amount, currency)}"
                for day, amount in points.items()
            ]
        await send_text(
            message,
            "\n".join(lines) if groups else "Расходов за период нет.",
            back,
        )
    elif action == "top":
        await send_text(
            message,
            period_title(view) + "\n" + build_top_text(selected, tz),
            back,
        )
    elif action == "merchants":
        lines = ["Магазины по сумме расходов", period_title(view)]
        for currency in sorted(summary.totals):
            merchants = currency_groups(summary.by_merchant, currency)
            if not merchants:
                continue
            lines.append("\n" + currency)
            lines += [
                f"{name}: {display_money(amount, currency)}"
                for name, amount in merchants
            ]
        await send_text(
            message,
            "\n".join(lines)
            if len(lines) > 2
            else "Расходов по магазинам нет.",
            back,
        )
    elif action == "forecast":
        try:
            forecast = forecast_month(selected, local_today(tz), tz)
        except ValueError as error:
            await send_text(message, str(error), back)
            return
        await send_text(
            message,
            "Оценка расходов к концу текущего месяца: "
            + amounts_text(forecast)
            + ".\nПо расходам после возвратов при сохранении темпа."
            " Разовые покупки и неполная история могут сильно изменить"
            " результат. Применены выбранные фильтры.",
            back,
        )
    elif action == "cashback_calc":
        cards = await user_cards(user_id)
        await send_text(
            message,
            "Оценка кэшбэка · "
            + period_title(view)
            + "\n"
            + cashback_text(selected, cards, options, tz)
            + filter_text(view, cards),
            keyboard(
                user_id,
                [
                    ("Условия кэшбэка", "cashback", "cashback_calc"),
                    back_to("reports"),
                ],
                1,
            ),
        )
    elif action == "details":
        expenses = expense_rows(selected, tz)
        pages = max(1, (len(expenses) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(
            positive_int(
                value or "0",
                "Страница должна быть целым неотрицательным числом.",
            ),
            pages - 1,
        )
        lines = [
            f"Расходы и возвраты · страница {page + 1}/{pages}",
            period_title(view),
        ]
        for tx in expenses[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
            label = {
                "refund": "Возврат · ",
                "transfer_out": "Исходящий перевод · ",
            }.get(operation_kind(tx), "")
            lines.append(
                f"{transaction_date(tx, tz):%d.%m.%Y} ·"
                f" {tx.merchant or NO_MERCHANT}\n{label}"
                f"{transaction_category(tx)} · "
                f"{display_money(signed_amount(tx), transaction_currency(tx))}"
            )
        if not expenses:
            lines.append("По выбранным фильтрам операций нет.")
        buttons = []
        if page:
            buttons.append(("← Ранее", "details", page - 1))
        if page + 1 < pages:
            buttons.append(("Далее →", "details", page + 1))
        await send_text(
            message,
            "\n\n".join(lines),
            keyboard(user_id, buttons + [back_to("reports")]),
        )
    elif action in {"chart", "categories"}:
        if action == "chart":
            groups = time_series(selected, tz=tz)
        else:
            # При полном возврате сумма категории может стать нулевой.
            groups = {
                code: dict(items)
                for code in sorted(summary.totals)
                if (items := currency_groups(summary.by_category, code))
            }
        title = (
            "Расходы по датам"
            if action == "chart"
            else "Расходы по категориям"
        )
        if not groups:
            await send_text(
                message,
                "Нет ненулевых расходов или возвратов для диаграммы.",
                back,
            )
        for currency, values in groups.items():
            items = list(values.items())
            total = sum(values.values()) if min(values.values()) >= 0 else 0
            for offset in range(0, len(items), 60):
                picture = chart_svg(
                    dict(items[offset : offset + 60]),
                    currency,
                    title,
                    group_total=total,
                )
                await message.answer_document(
                    BufferedInputFile(
                        picture,
                        filename=f"{action}_{currency}_{offset // 60 + 1}.svg",
                    ),
                    caption=f"{title} · {currency} · {period_title(view)}",
                    parse_mode=None,
                    reply_markup=back,
                )
    elif action in {"csv", "xlsx"}:
        cards = await user_cards(user_id)
        expenses = expense_rows(selected, tz)
        exported = expenses[:EXPORT_LIMIT]
        content = (
            csv_bytes(exported, cards, tz)
            if action == "csv"
            else xlsx_bytes(exported, cards, tz)
        )
        if len(content) > 45 * 1024 * 1024:
            raise ValueError(
                "Файл слишком большой. Выбери более короткий период."
            )
        caption = (
            f"{period_title(view)} · выгружено {len(exported)} из"
            f" {len(expenses)} операций (расходы и возвраты)"
        )
        if len(exported) < len(expenses):
            caption += (
                ". Взяты последние операции; сузь период для полной выгрузки."
            )
        await message.answer_document(
            BufferedInputFile(content, filename=f"finfly_expenses.{action}"),
            caption=caption,
            parse_mode=None,
            reply_markup=back,
        )
    else:
        raise ValueError("Неизвестное действие. Открой /stats заново.")


async def filter_choices(user_id, view, choice):
    """Одни значения для кнопок и повторной проверки при нажатии."""
    if choice == "card":
        cards = await user_cards(user_id)
        return {str(c.id): c.name for c in cards} | {"none": "Без карты"}
    if choice not in {"category", "currency"}:
        raise ValueError("Неизвестный фильтр.")
    # КП-3 · Категория у возврата бывает пустой. В фильтре показываем
    # то же название, что и в сводке, и отправляем только короткий ключ.
    full_view = {"period": "all", "timezone": view["timezone"]}
    rows = await transactions_for(user_id, full_view)
    rows = select_transactions(rows, full_view, user_id=user_id)
    if choice == "category":
        names = {transaction_category(tx) for tx in rows if is_financial(tx)}
        return {stable_key(name): name for name in sorted(names)}
    codes = {
        transaction_currency(tx)
        for tx in rows
        if operation_kind(tx) != "own_transfer"
    }
    return {code: code for code in sorted(codes)}


async def filters_menu(message, user_id, choice="", page=0, *, view=None):
    edit = view is not None
    if view is None:
        view = read_view(await get_options(user_id))
    if not choice:
        buttons = [
            ("Категория", "choose", "category"),
            ("Карта", "choose", "card"),
            ("Валюта", "choose", "currency"),
            ("Магазин", "search", ""),
        ]
        for key, label in FILTERS.items():
            if key in view:
                buttons.append(("Сбросить " + label, "unfilter", key))
        buttons += [("Сбросить все фильтры", "reset", ""), back_to("summary")]
        await send_text(
            message,
            "Валюта и карта применяются ко всем операциям."
            " Магазин и категория влияют только на расходы и возвраты.",
            keyboard(user_id, buttons),
            edit=edit,
        )
        return
    choices = await filter_choices(user_id, view, choice)
    action = "cat" if choice == "category" else choice
    buttons = [(label, action, key) for key, label in choices.items()]
    pages = max(1, (len(buttons) + FILTER_PAGE_SIZE - 1) // FILTER_PAGE_SIZE)
    page = min(positive_int(page, "Неверный номер страницы."), pages - 1)
    visible = buttons[page * FILTER_PAGE_SIZE : (page + 1) * FILTER_PAGE_SIZE]
    if page:
        visible.append(("← Ранее", "filterpage", f"{choice}|{page - 1}"))
    if page + 1 < pages:
        visible.append(("Далее →", "filterpage", f"{choice}|{page + 1}"))
    await send_text(
        message,
        (
            f"Выбери фильтр · страница {page + 1}/{pages}"
            if choices
            else "Пока нет значений для этого фильтра."
        ),
        keyboard(user_id, visible + [back_to("filters")]),
        edit=edit,
    )


async def cashback_menu(message, user_id, state, parent="more"):
    cards = await user_cards(user_id)
    options = await get_options(user_id)
    if not cards:
        await send_text(
            message,
            "Сначала добавь карту в разделе «Ещё» → «Карты».",
            keyboard(user_id, [back_to(parent)], 1),
        )
        return
    lines = ["Твои карты:"] + [f"{card.id}: {card.name}" for card in cards]
    rules = options.get("cashback_rules", [])
    for rule in rules:
        lines.append(
            f"Карта {rule['card_id']}: {rule['currency']}, {rule['category']},"
            f" {rule['rate']}%, лимит"
            f" {rule['cap'] if rule['cap'] is not None else 'нет'}"
        )
    lines += [
        "",
        (
            "Введи правило: ID карты; валюта; категория или *; процент;"
            " месячный лимит кэшбэка или нет"
        ),
        (
            "Пример (можно скопировать и заменить значения):\n1; RUB;"
            " Продукты; 5; 1000"
        ),
        (
            "Лимит относится к этому правилу. * — общая ставка с общим лимитом"
            " для остальных категорий."
        ),
        (
            "Для сложных условий банка расчёт будет приближённым. Указывай"
            " только действующие условия."
        ),
        "Удалить правило: удалить; ID карты; валюта; категория",
        "Отмена: /analysis_cancel",
    ]
    await state.set_state(AnalysisInput.cashback)
    await send_text(
        message, "\n".join(lines), keyboard(user_id, [back_to(parent)], 1)
    )


async def more_action(message, user_id, action, state):
    if action == "more":
        await show_more(message, user_id, edit=True)
    elif action == "settings":
        view = read_view(await get_options(user_id))
        await send_text(
            message,
            f"Настройки\nЧасовой пояс · UTC{view['timezone']}",
            menu(user_id, "settings"),
            edit=True,
        )
    elif action == "privacy":
        await send_text(
            message,
            "Данные и конфиденциальность\n\n"
            "FinFly хранит операции, карты, настройки и сохранённые советы."
            " Удаление данных потребует отдельного подтверждения.",
            menu(user_id, "privacy"),
            edit=True,
        )
    elif action == "delete_data":
        # КП-3 · Запрос подтверждения и проверка токена остаются в basic_cmd.
        # Автор сообщения с кнопкой — бот. Передаём ID нажавшего пользователя.
        from finfly.routers.user.basic_cmd import ask_delete_data

        await ask_delete_data(message, state, user_id=user_id, edit=True)
    elif action == "cards":
        from finfly.routers.user.cards import send_cards

        await send_cards(message, user_id)
        await send_text(
            message,
            "Кэшбэк по картам",
            keyboard(
                user_id,
                [("Условия кэшбэка", "cashback", "cards"), back_to("more")],
            ),
        )
    elif action == "help":
        from finfly.routers.user.basic_cmd import help_keyboard

        await send_text(
            message,
            HELP_TEXT.strip() + "\n\n" + HELP,
            help_keyboard(user_id, from_more=True),
            edit=True,
        )


@router_stats.callback_query(AnalysisAction.filter())
async def analysis_action(
    callback: CallbackQuery, callback_data: AnalysisAction, state: FSMContext
):
    if callback_data.owner != callback.from_user.id:
        await callback.answer(
            "Эта кнопка принадлежит другому пользователю.", show_alert=True
        )
        return
    user_id, action, value = (
        callback.from_user.id,
        callback_data.action,
        callback_data.value,
    )
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer()
        return
    # Быстрое «Назад» не должно блокироваться после перехода в отчёт.
    if action in {"csv", "xlsx", "chart", "categories"} and not allow_action(
        "analysis:" + action, user_id, interval=0.25
    ):
        await callback.answer("Подожди немного и нажми кнопку ещё раз.")
        return
    await callback.answer()
    await state.clear()
    try:
        if action in {"menu", "summary"}:
            await show_stats(message, user_id, edit=True)
            return
        if action in REPORT_COMMANDS or action in {"csv", "xlsx"}:
            await report(message, user_id, action, value)
            return
        if action in {
            "more",
            "settings",
            "privacy",
            "delete_data",
            "cards",
            "help",
        }:
            await more_action(message, user_id, action, state)
            return
        view = read_view(await get_options(user_id))
        if action == "reports":
            await send_text(
                message,
                "Отчёты · " + period_title(view),
                menu(user_id, action),
                edit=True,
            )
        elif action == "timezone":
            parent = "settings" if value == "settings" else "more"
            await timezone_prompt(message, state, user_id, parent)
        elif action == "unfilter":
            if value not in FILTERS:
                raise ValueError("Неизвестный фильтр.")
            view.pop(value, None)
            await save_view(user_id, view)
            await show_stats(message, user_id, edit=True)
        elif action == "filterpage":
            choice, separator, page = value.partition("|")
            if not separator or choice not in {"category", "card", "currency"}:
                raise ValueError("Неизвестная страница фильтра.")
            await filters_menu(
                message,
                user_id,
                choice,
                positive_int(page, "Неверный номер страницы."),
                view=view,
            )
        elif action == "periods":
            buttons = [
                (label, "period", key) for key, label in PERIODS.items()
            ] + [("Свои даты", "dates", ""), back_to("summary")]
            await send_text(
                message, "Выбери период", keyboard(user_id, buttons), edit=True
            )
        elif action == "period":
            await save_view(user_id, with_period(view, value))
            await show_stats(message, user_id, edit=True)
        elif action in {"filters", "choose"}:
            await filters_menu(message, user_id, value, view=view)
        elif action in {"cat", "currency", "card"}:
            choice = "category" if action == "cat" else action
            choices = await filter_choices(user_id, view, choice)
            if action == "card" and value != "none":
                positive_int(value, "ID должен быть целым числом.")
            if value not in choices:
                raise ValueError("Значение фильтра больше не найдено.")
            if action == "cat":
                view["category"] = choices[value]
            elif action == "currency":
                view["currency"] = value
            else:
                view["card_id"] = None if value == "none" else int(value)
            await save_view(user_id, view)
            await show_stats(message, user_id, edit=True)
        elif action == "reset":
            for name in FILTERS:
                view.pop(name, None)
            await save_view(user_id, view)
            await show_stats(message, user_id, edit=True)
        elif action == "dates":
            await state.set_state(AnalysisInput.dates)
            await send_text(
                message,
                "Введи начало и конец: 2026-10-01 2026-10-31. Обе даты"
                " включены. Отмена: /analysis_cancel",
                keyboard(user_id, [back_to("periods")], 1),
            )
        elif action == "search":
            await state.set_state(AnalysisInput.merchant)
            await send_text(
                message,
                "Введи название магазина или часть названия. Отмена:"
                " /analysis_cancel",
                keyboard(user_id, [back_to("filters")], 1),
            )
        elif action == "export":
            await show_export(message, user_id, view, edit=True)
        elif action in {"important", "dismiss", "review"}:
            transactions = await purchase_history(
                user_id, view, "subscriptions"
            )
            subscriptions = detect_subscriptions(
                transactions, tz=user_timezone(view["timezone"])
            )
            if value not in {sub["key"] for sub in subscriptions}:
                raise ValueError(
                    "Подписка больше не найдена. Открой /subscriptions заново."
                )
            status = {
                "important": "important",
                "dismiss": "dismissed",
                "review": "review",
            }[action]
            await set_option(user_id, "subscription:" + value, status)
            await set_option(user_id, "last_advice", None)
            await send_text(
                message,
                {
                    "important": (
                        "Подписка отмечена важной. Предлагать её отмену больше"
                        " не буду."
                    ),
                    "dismiss": "Отмечено: это не подписка.",
                    "review": "Подписка снова включена в проверку.",
                }[action],
                keyboard(user_id, [back_to("subscriptions")], 1),
            )
        elif action == "ack":
            tx_id = positive_int(value, "ID должен быть целым числом.")
            transactions = await purchase_history(user_id, view, "security")
            alerts = detect_anomalies(
                transactions, tz=user_timezone(view["timezone"])
            )
            if tx_id not in {alert["id"] for alert in alerts}:
                raise ValueError("Сигнал больше не найден. Открой /security.")
            await set_option(user_id, f"ack:{tx_id}", True)
            await send_text(
                message,
                "Покупка отмечена твоей. Этот сигнал больше не показывается.",
                keyboard(user_id, [back_to("security")], 1),
            )
        elif action == "cashback":
            parent = value if value in {"cashback_calc", "cards"} else "more"
            await cashback_menu(message, user_id, state, parent)
        else:
            raise ValueError("Неизвестное действие. Открой /stats заново.")
    except (ValueError, KeyError) as error:
        await send_text(
            message, str(error), keyboard(user_id, [back_to("summary")], 1)
        )


@router_stats.message(Command("analysis_cancel"))
async def cancel_input(message: Message, state: FSMContext):
    await state.clear()
    await send_text(
        message,
        "Ввод отменён.",
        keyboard(message.from_user.id, [("К сводке", "summary", "")]),
    )


@router_stats.message(
    AnalysisInput.dates,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(MENU_BUTTONS),
)
async def dates_input(message: Message, state: FSMContext):
    try:
        values = message.text.split()
        if len(values) != 2:
            raise ValueError("Нужны две даты в формате ГГГГ-ММ-ДД.")
        options = await get_options(message.from_user.id)
        view = dict(
            read_view(options),
            period="custom",
            start=values[0],
            end=values[1],
        )
        period_bounds(view)
        await save_view(message.from_user.id, view)
    except ValueError as error:
        await send_text(message, str(error))
        return
    await state.clear()
    await show_stats(message, message.from_user.id)


@router_stats.message(
    AnalysisInput.merchant,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(MENU_BUTTONS),
)
async def merchant_input(message: Message, state: FSMContext):
    query = message.text.strip()
    if not query or len(query) > 128:
        await send_text(message, "Нужно название от 1 до 128 символов.")
        return
    options = await get_options(message.from_user.id)
    view = dict(read_view(options), merchant=query)
    await save_view(message.from_user.id, view)
    await state.clear()
    await show_stats(message, message.from_user.id)


@router_stats.message(
    AnalysisInput.cashback,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(MENU_BUTTONS),
)
async def cashback_input(message: Message, state: FSMContext):
    user_id = message.from_user.id
    try:
        cards = await user_cards(user_id)
        options = await get_options(user_id)
        rules = options.get("cashback_rules", [])
        parts = [part.strip() for part in message.text.split(";")]
        if parts[0].lower() == "удалить":
            if len(parts) != 4 or positive_int(
                parts[1], "ID карты должен быть целым числом."
            ) not in {card.id for card in cards}:
                raise ValueError(
                    "Формат: удалить; ID своей карты; валюта; категория"
                )
            key = (
                positive_int(parts[1], "ID карты должен быть целым числом."),
                parts[2].upper(),
                parts[3],
            )
            rule = None
        else:
            rule = parse_cashback_rule(message.text, cards)
            key = (rule["card_id"], rule["currency"], rule["category"])
        rules = [
            r
            for r in rules
            if (r["card_id"], r["currency"], r["category"]) != key
        ]
        if rule:
            rules.append(rule)
        await set_option(user_id, "cashback_rules", rules)
        await set_option(user_id, "last_advice", None)
    except (ValueError, KeyError) as error:
        await send_text(message, str(error))
        return
    await state.clear()
    await send_text(
        message,
        "Условия кэшбэка сохранены.",
        keyboard(
            user_id,
            [("Расчёт кэшбэка", "cashback_calc", ""), back_to("more")],
        ),
    )


@router_stats.message(Command(*REPORT_COMMANDS))
async def report_command(
    message: Message, command: CommandObject, state: FSMContext
):
    await state.clear()
    try:
        await report(
            message, message.from_user.id, command.command, command.args or ""
        )
    except ValueError as error:
        await send_text(message, str(error))


def export_menu(user_id):
    return keyboard(
        user_id,
        [("CSV", "csv", ""), ("Excel", "xlsx", ""), back_to("reports")],
    )


async def show_export(message, user_id, view, *, edit=False):
    cards = await user_cards(user_id) if "card_id" in view else []
    await send_text(
        message,
        "Экспорт расходов и возвратов · "
        + period_title(view)
        + filter_text(view, cards)
        + "\n\nВозвраты указаны со знаком минус. Выбери формат.",
        export_menu(user_id),
        edit=edit,
    )


@router_stats.message(Command("export"))
async def export_command(
    message: Message, command: CommandObject, state: FSMContext
):
    await state.clear()
    user_id = message.from_user.id
    kind = (command.args or "").strip().lower()
    if kind in {"csv", "xlsx"}:
        try:
            await report(message, user_id, kind)
        except ValueError as error:
            await send_text(message, str(error), export_menu(user_id))
    else:
        await show_export(
            message, user_id, read_view(await get_options(user_id))
        )


@router_stats.message(Command("search"))
async def search_command(
    message: Message, command: CommandObject, state: FSMContext
):
    await state.clear()
    if command.args and command.args.strip():
        query = command.args.strip()
        if len(query) > 128:
            await send_text(
                message, "Название магазина должно быть короче 129 символов."
            )
            return
        options = await get_options(message.from_user.id)
        view = dict(read_view(options), merchant=query)
        await save_view(message.from_user.id, view)
        await show_stats(message, message.from_user.id)
    else:
        await state.set_state(AnalysisInput.merchant)
        await send_text(
            message,
            "Введи магазин. Отмена: /analysis_cancel",
            keyboard(message.from_user.id, [back_to("filters")], 1),
        )


@router_stats.message(Command("cashback"))
async def cashback_command(message: Message, state: FSMContext):
    await state.clear()
    await cashback_menu(message, message.from_user.id, state)


@router_stats.message(Command("analysis", "analysis_help"))
async def help_command(message: Message, state: FSMContext):
    await state.clear()
    await send_text(
        message, HELP, keyboard(message.from_user.id, [back_to("more")], 1)
    )


async def timezone_prompt(message, state, user_id, parent="settings"):
    await state.set_state(AnalysisInput.timezone)
    await send_text(
        message,
        "Укажи смещение от UTC, например +03:00 для Москвы или +05:30. По"
        " умолчанию UTC+00:00. При сезонном переводе часов смещение нужно"
        " изменить. Отмена: /analysis_cancel",
        keyboard(user_id, [back_to(parent)], 1),
    )


async def save_timezone(message, value, state):
    try:
        tz = user_timezone(value)
    except ValueError as error:
        await send_text(message, str(error))
        return
    minutes = int(tz.utcoffset(None).total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    offset = f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
    await set_option(message.from_user.id, "timezone", offset)
    await set_option(message.from_user.id, "last_advice", None)
    await state.clear()
    await show_stats(message, message.from_user.id)


@router_stats.message(Command("timezone"))
async def timezone_command(
    message: Message, command: CommandObject, state: FSMContext
):
    await state.clear()
    if command.args:
        await save_timezone(message, command.args, state)
    else:
        await timezone_prompt(message, state, message.from_user.id)


@router_stats.message(
    AnalysisInput.timezone,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(MENU_BUTTONS),
)
async def timezone_input(message: Message, state: FSMContext):
    await save_timezone(message, message.text, state)

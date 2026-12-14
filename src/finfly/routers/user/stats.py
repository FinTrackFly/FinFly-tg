"""Интерфейс аналитики: данные и кнопки привязаны к владельцу."""

from __future__ import annotations

from secrets import token_hex

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from finfly.core.keyboards import (
    PERIOD_INCOME_VIEW,
    AnalysisAction,
    HistoryAction,
    StatsPeriod,
)
from finfly.core.texts import (
    BTN_STATS,
    BTN_ADVICE,
    BTN_CARDS,
    BTN_HISTORY,
    BTN_HELP,
    BTN_MORE,
    HELP_TEXT,
)
from datetime import timedelta
from html import escape
from finfly.db.requests import (
    count_undated,
    get_cards,
    get_transactions_since,
    update_cashback_rule,
)
from finfly.core.operations import input_date, missing_fields
from finfly.routers.user.basic_cmd import ask_delete_data, help_keyboard
from finfly.routers.user.cards import send_cards
from finfly.routers.user.screens import editor, render
from finfly.services.stats import (
    PERIODS,
    allow_action,
    load_transactions,
    local_today,
    read_view,
    user_timezone,
    positive_int,
    is_financial,
    signed_amount,
    amounts_text,
    build_summary,
    chart_svg,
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
    is_purchase,
    owned,
    parse_cashback_rule,
    period_bounds,
    period_title,
    select_income,
    select_transactions,
    set_option,
    split_text,
    stable_key,
    time_series,
    transaction_date,
    transaction_category,
    xlsx_bytes,
)

router_stats = Router()
PAGE_SIZE = 8
FILTER_PAGE_SIZE = 12
EXPORT_LIMIT = 20_000


def back_to(section):
    return ("Назад", section, "")


SECTIONS = {
    "menu": [
        ("Период", "periods", ""),
        ("Фильтры", "filters", ""),
        ("Отчёты", "reports", ""),
        ("Ещё", "more", ""),
    ],
    "reports": [
        ("Список расходов", "details", 0),
        ("Экспорт", "export", ""),
        ("Сравнить", "compare", ""),
        ("По дням", "daily", ""),
        ("По неделям", "weekly", ""),
        ("График", "chart", ""),
        ("Диаграмма категорий", "categories", ""),
        ("Крупнейшие покупки", "top", ""),
        ("Магазины", "merchants", ""),
        ("Прогноз месяца", "forecast", ""),
        ("Проверить операции", "security", ""),
        ("Подписки", "subscriptions", ""),
        ("Метрики", "metrics", ""),
        ("← К сводке", "summary", ""),
    ],
    "more": [
        ("Проверить операции", "security", ""),
        ("Подписки", "subscriptions", ""),
        ("Условия кэшбэка", "cashback", ""),
        ("Часовой пояс", "timezone", ""),
        ("Метрики", "metrics", ""),
        ("Все команды", "help", ""),
        back_to("menu"),
    ],
}

HELP = """Аналитика FinFly
/timezone — часовой пояс для времени добавления операций
/stats — сводка, периоды, фильтры и меню
/compare — сравнение с предыдущим периодом
/daily, /weekly — динамика по дням и неделям
/top — крупнейшие покупки по валютам
/merchants — магазины по сумме
/details — список покупок с переключением страниц
/search магазин — поиск в выбранном периоде
/chart, /categories — изображения диаграмм SVG
/forecast — оценка расходов к концу месяца
/export — CSV или Excel с выбранными покупками
/security — необычные операции
/subscriptions — вероятные подписки и отметка «важна»
/cashback — ставки и лимиты твоих карт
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
        text = event.text or ""
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text else ""
        if text in {BTN_CARDS, BTN_HISTORY} or command in {
            "/cards",
            "/history",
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
    return keyboard(user_id, SECTIONS[section])


async def send_text(message, text, reply_markup=None, *, edit=False):
    parts = split_text(text)
    if edit and len(parts) == 1:
        await render(message.edit_text, parts[0], reply_markup)
        return
    for index, part in enumerate(parts):
        await message.answer(
            part,
            parse_mode=None,
            reply_markup=reply_markup if index == len(parts) - 1 else None,
        )


async def data_for(user_id, view=None, purpose=""):
    tz = user_timezone((view or {}).get("timezone", "+00:00"))
    today = local_today(tz)
    start, end = (None, today + timedelta(days=1))
    if purpose == "subscriptions":
        start = today - timedelta(days=800)
    elif purpose == "security":
        start = today - timedelta(days=210)
    elif purpose == "forecast":
        start = today.replace(day=1)
    elif view is not None:
        start, end = period_bounds(view)
        if purpose == "compare" and start is not None:
            start -= end - start
    transactions = owned(
        await load_transactions(user_id, start=start, end=end, tz=tz), user_id
    )
    cards = [
        card for card in await get_cards(user_id) if card.user_id == user_id
    ]
    return transactions, cards


async def show_stats(message, user_id, *, edit=False, view=None, screen=None):
    if view is None:
        view = read_view(await get_options(user_id))
    transactions, cards = await data_for(user_id, view)
    selected = select_transactions(transactions, view, user_id=user_id)
    summary = build_summary(selected)
    income_totals = build_summary(
        select_income(transactions, view, user_id=user_id)
    ).income
    lines = [f"Сводка · {period_title(view)}"]
    currencies = sorted(income_totals.keys() | summary.totals.keys())
    if not currencies:
        lines.append("За этот период нет доходов и расходов.")
    for currency in currencies:
        income = income_totals[currency]
        expense = summary.totals[currency]
        lines.extend(
            [
                "",
                currency,
                f"Доходы · {display_money(income, currency)}",
                "Расходы за вычетом возвратов · "
                + display_money(expense, currency),
                "Разница · "
                + ("+" if income > expense else "")
                + display_money(income - expense, currency),
            ]
        )
    active = view_filters(view, cards)
    if active:
        lines.extend(["", "Фильтры", *active])
        if view.get("category") or view.get("merchant"):
            lines.append("Категория и магазин применяются к расходам.")
    builder = InlineKeyboardBuilder.from_markup(
        keyboard(
            user_id,
            [
                (
                    f"✓ {label}" if key == view.get("period", "30") else label,
                    "period",
                    key,
                )
                for key, label in (
                    ("7", "7 дней"),
                    ("30", "30 дней"),
                    ("month", "Этот месяц"),
                )
            ],
            3,
        )
    )
    for button in builder.buttons:
        if button.text.startswith("✓"):
            button.style = "primary"
    builder.row(
        InlineKeyboardButton(
            text="Доходы",
            callback_data=HistoryAction(
                owner=user_id, view=PERIOD_INCOME_VIEW, page=0
            ).pack(),
        ),
        *keyboard(user_id, [("Расходы", "details", 0)]).inline_keyboard[0],
    )
    builder.row(
        *keyboard(
            user_id,
            [
                ("Период", "periods", ""),
                ("Фильтры", "filters", ""),
                ("Отчёты", "reports", "summary"),
            ],
            3,
        ).inline_keyboard[0]
    )
    if not currencies:
        builder.row(
            *keyboard(
                user_id,
                [
                    ("Сбросить фильтры", "reset", "")
                    if active
                    else ("К операциям", "history", ""),
                ],
            ).inline_keyboard[0]
        )
    if undated := await count_undated(user_id):
        lines.extend(["", f"Операции без даты · {undated}"])
        builder.row(
            *keyboard(
                user_id, [(f"Указать даты · {undated}", "undated", "")]
            ).inline_keyboard[0]
        )
    styled = [
        f"<b>{escape(line)}</b>"
        if index == 0 or line.startswith("Разница · ")
        else escape(line)
        for index, line in enumerate(lines)
    ]
    send = message.edit_text if edit else message.answer
    if screen:
        send = editor(message, screen)
    await render(
        send,
        "\n".join(styled),
        builder.as_markup(),
        parse_mode="HTML",
    )


def view_filters(view, cards):
    labels = [
        f"{label} · {view[name]}"
        for name, label in (
            ("category", "Категория"),
            ("currency", "Валюта"),
            ("merchant", "Магазин"),
        )
        if view.get(name)
    ]
    if "card_id" in view:
        card_id = view["card_id"]
        name = next(
            (card.name for card in cards if card.id == card_id),
            "Карта удалена",
        )
        labels.append(
            "Карта · " + (name if card_id is not None else "Без карты")
        )
    return labels


def more_keyboard(user_id):
    return keyboard(
        user_id,
        [
            ("Карты", "cards", ""),
            ("Настройки", "settings", ""),
            ("Отчёты", "reports", ""),
            ("Помощь", "quick_help", ""),
        ],
    )


def settings_keyboard(user_id):
    return keyboard(
        user_id,
        [
            ("Часовой пояс", "timezone", ""),
            ("Карты и кэшбэк", "cards", ""),
            ("Данные и конфиденциальность", "privacy", ""),
            ("← Ещё", "more", ""),
        ],
        1,
    )


@router_stats.message(Command("more"))
@router_stats.message(F.text == BTN_MORE)
async def more_menu(message: Message, state: FSMContext):
    await state.clear()
    await render(message.answer, "Ещё", more_keyboard(message.from_user.id))


async def build_stats_text(user_id: int, days: int) -> str:
    transactions, cards = await data_for(user_id)
    view = {"period": "all" if days == 0 else str(days)}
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
    await set_option(
        callback.from_user.id,
        "stats_view",
        {
            "period": (
                "all" if callback_data.days == 0 else str(callback_data.days)
            )
        },
    )
    await show_stats(callback.message, callback.from_user.id, edit=True)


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
        " определить нельзя.",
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
        if sub["date_estimated"]:
            text += (
                "\nНекоторые даты взяты из времени загрузки, поэтому ритм"
                " может быть неточным."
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
        " покупку сам; если не узнаёшь её — свяжись с банком.",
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
            f" {alert['merchant']}\n"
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
    currencies = sorted(
        {tx.currency for tx in transactions if is_purchase(tx)}
    )
    lines = ["Крупнейшие покупки выбранного периода"]
    for currency in currencies:
        lines.append("\n" + currency)
        largest = sorted(
            [
                tx
                for tx in transactions
                if is_purchase(tx) and tx.currency == currency
            ],
            key=lambda tx: (-signed_amount(tx), tx.id),
        )[:5]
        for number, tx in enumerate(largest, 1):
            lines.append(
                f"{number}. {transaction_date(tx, tz):%d.%m.%Y} —"
                f" {tx.merchant}: {display_money(signed_amount(tx), currency)}"
            )
    return (
        "\n".join(lines) if currencies else "Покупок за выбранный период нет."
    )


async def report(message, user_id, action, value="", *, edit=False, view=None):
    async def show(text, markup):
        await send_text(message, text, markup, edit=edit)

    options = await get_options(user_id)
    if view is None:
        view = read_view(options)
    if action == "metrics":
        rows = owned(await get_transactions_since(user_id), user_id)
        recognized = [tx for tx in rows if tx.processing_time > 0]
        pending = {tx.id for tx in recognized if missing_fields(tx)}
        unmeasured = len(rows) - len(recognized)
        await show(
            format_metrics(recognized, pending=pending)
            + f"\nРаспознано и требует уточнения: {len(pending)}"
            + f"\nРучных или без замера распознавания: {unmeasured}",
            keyboard(user_id, [back_to("reports")], 1),
        )
        return
    if action == "compare" and view.get("period") == "all":
        await show(
            "Для сравнения выбери ограниченный период.",
            keyboard(user_id, [("Период", "periods", ""), back_to("reports")]),
        )
        return
    tz = user_timezone(view["timezone"])
    transactions, cards = await data_for(user_id, view, action)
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
        await show(
            period_title(view) + "\n" + format_comparison(summary, previous),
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
        await show(
            "\n".join(lines) if groups else "Расходов за период нет.",
            back,
        )
    elif action == "top":
        await show(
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
        await show(
            "\n".join(lines)
            if len(lines) > 2
            else "Расходов по магазинам нет.",
            back,
        )
    elif action == "forecast":
        forecast = forecast_month(
            select_transactions(
                transactions, dict(view, period="month"), user_id=user_id
            ),
            local_today(tz),
            tz,
        )
        await show(
            "Оценка расходов к концу текущего месяца: "
            + amounts_text(forecast)
            + ".\nПо расходам после возвратов при сохранении темпа."
            " Разовые покупки и неполная история могут сильно изменить"
            " результат. Применены выбранные фильтры.",
            back,
        )
    elif action == "details":
        expenses = sorted(
            [tx for tx in selected if is_financial(tx)],
            key=lambda tx: (transaction_date(tx, tz), tx.id),
            reverse=True,
        )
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
            label = "Возврат · " if signed_amount(tx) < 0 else ""
            lines.append(
                f"{transaction_date(tx, tz):%d.%m.%Y} ·"
                f" {tx.merchant}\n{label}{tx.category} ·"
                f" {display_money(signed_amount(tx), tx.currency)}"
            )
        if not expenses:
            lines.append("По выбранным фильтрам операций нет.")
        buttons = []
        if page:
            buttons.append(("← Ранее", "details", page - 1))
        if page + 1 < pages:
            buttons.append(("Далее →", "details", page + 1))
        await show(
            "\n\n".join(lines),
            keyboard(user_id, buttons + [("← К сводке", "summary", "")]),
        )
    elif action in {"chart", "categories"}:
        groups = (
            time_series(selected, tz=tz)
            if action == "chart"
            else {
                currency: dict(currency_groups(summary.by_category, currency))
                for currency in summary.totals
            }
        )
        title = (
            "Расходы по датам"
            if action == "chart"
            else "Расходы по категориям"
        )
        groups = {
            currency: values for currency, values in groups.items() if values
        }
        if not groups:
            await show(
                "Нет данных для диаграммы. Измени период или фильтры."
                if not summary.count and not summary.refunds
                else "Чистые расходы по всем группам равны нулю.",
                back,
            )
        for currency, values in groups.items():
            items = list(values.items())
            for offset in range(0, len(items), 60):
                picture = chart_svg(
                    dict(items[offset : offset + 60]),
                    currency,
                    title,
                    group_total=sum(values.values()),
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
        expenses = sorted(
            [tx for tx in selected if is_financial(tx)],
            key=lambda tx: (transaction_date(tx, tz), tx.id),
            reverse=True,
        )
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
            f" {len(expenses)} операций"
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
    elif action == "subscriptions":
        await show_subscriptions(message, user_id, transactions, options)
    elif action == "security":
        await show_security(message, user_id, transactions, options)
    else:
        raise ValueError("Неизвестное действие. Открой /stats заново.")


async def filters_menu(message, user_id, choice="", page=0, *, edit=False):
    if not choice:
        view = read_view(await get_options(user_id))
        buttons = [
            ("Категория", "choose", "category"),
            ("Карта", "choose", "card"),
            ("Валюта", "choose", "currency"),
            ("Магазин", "search", ""),
        ]
        for key, label in (
            ("category", "категорию"),
            ("card_id", "карту"),
            ("currency", "валюту"),
            ("merchant", "магазин"),
        ):
            if key in view:
                buttons.append(("Сбросить " + label, "unfilter", key))
        buttons += [
            ("Сбросить все фильтры", "reset", ""),
            ("← К сводке", "summary", ""),
        ]
        await send_text(
            message, "Фильтры", keyboard(user_id, buttons), edit=edit
        )
        return
    transactions, cards = await data_for(user_id)
    if choice == "category":
        buttons = [
            (name, "cat", stable_key(name))
            for name in sorted(
                {transaction_category(tx) for tx in transactions}
            )
        ]
    elif choice == "currency":
        buttons = [
            (code, "currency", code)
            for code in sorted({tx.currency for tx in transactions})
        ]
    elif choice == "card":
        buttons = [(card.name, "card", card.id) for card in cards] + [
            ("Без карты", "card", "none")
        ]
    else:
        raise ValueError("Неизвестный фильтр.")
    pages = max(1, (len(buttons) + FILTER_PAGE_SIZE - 1) // FILTER_PAGE_SIZE)
    page = min(positive_int(page, "Неверный номер страницы."), pages - 1)
    visible = buttons[page * FILTER_PAGE_SIZE : (page + 1) * FILTER_PAGE_SIZE]
    if page:
        visible.append(("← Ранее", "filterpage", f"{choice}|{page - 1}"))
    if page + 1 < pages:
        visible.append(("Далее →", "filterpage", f"{choice}|{page + 1}"))
    await send_text(
        message,
        f"Выбери фильтр · страница {page + 1}/{pages}",
        keyboard(user_id, visible + [back_to("filters")]),
        edit=edit,
    )


async def cashback_menu(message, user_id, state):
    cards = [c for c in await get_cards(user_id) if c.user_id == user_id]
    options = await get_options(user_id)
    if not cards:
        await send_text(
            message,
            "Сначала добавь карту через меню карт.",
            keyboard(user_id, [back_to("more")], 1),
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
        message, "\n".join(lines), keyboard(user_id, [back_to("more")], 1)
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
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    user_id, action, value = (
        callback.from_user.id,
        callback_data.action,
        callback_data.value,
    )
    message = callback.message
    if action not in {"period", "summary"} and not allow_action(
        "analysis", user_id, interval=0.25
    ):
        await send_text(message, "Подожди немного и нажми кнопку ещё раз.")
        return
    if action == "set_tz":
        data = await state.get_data()
        if await state.get_state() != AnalysisInput.timezone.state or (
            data.get("timezone_screen") not in {None, message.message_id}
        ):
            await message.answer(
                "Выбор часового пояса завершён. Открой настройки."
            )
            return
        await save_timezone(message, value, state, user_id=user_id, edit=True)
        return
    await state.clear()
    edit = not message.document
    send = message.edit_text if edit else message.answer
    if action == "more":
        await render(send, "Ещё", more_keyboard(user_id))
        return
    if action == "cards":
        await send_cards(message, user_id, edit=edit)
        return
    if action == "settings":
        await render(send, "Настройки", settings_keyboard(user_id))
        return
    if action == "reports":
        await render(send, "Отчёты", menu(user_id, "reports"))
        return
    if action == "privacy":
        await render(
            send,
            "Данные и конфиденциальность\n\n"
            "FinFly хранит операции, карты, настройки и советы. "
            "После удаления данных в боте сообщения в Telegram "
            "и скачанные файлы остаются у тебя.",
            keyboard(
                user_id,
                [
                    ("Удалить мои данные", "delete_data", ""),
                    back_to("settings"),
                ],
                1,
            ),
        )
        return
    if action == "delete_data":
        await ask_delete_data(message, state, user_id=user_id, edit=edit)
        return
    if action == "quick_help":
        await render(
            send,
            HELP_TEXT,
            help_keyboard(user_id, from_more=True),
        )
        return
    if action in {"undated", "history"}:
        from finfly.routers.user.receipts import show_history

        await show_history(
            send, user_id, "undated" if action == "undated" else "all"
        )
        return
    try:
        options = await get_options(user_id)
        view = read_view(options)
        if action in {"menu", "summary"}:
            await show_stats(message, user_id, edit=edit, view=view)
        elif action == "timezone":
            await timezone_prompt(message, state, user_id, edit=edit)
        elif action == "unfilter":
            if value not in {"category", "card_id", "currency", "merchant"}:
                raise ValueError("Неизвестный фильтр.")
            view.pop(value, None)
            await set_option(user_id, "stats_view", view)
            await show_stats(message, user_id, edit=edit)
        elif action == "filterpage":
            choice, separator, page = value.partition("|")
            if not separator or choice not in {"category", "card", "currency"}:
                raise ValueError("Неизвестная страница фильтра.")
            await filters_menu(
                message,
                user_id,
                choice,
                positive_int(page, "Неверный номер страницы."),
                edit=edit,
            )
        elif action == "periods":
            buttons = [
                (label, "period", key) for key, label in PERIODS.items()
            ] + [("Свой период", "dates", ""), ("← К сводке", "summary", "")]
            await send_text(
                message,
                "Выбери период.",
                keyboard(user_id, buttons),
                edit=edit,
            )
        elif action == "period":
            if value not in PERIODS:
                raise ValueError("Неизвестный период.")
            if view.get("period", "30") != value:
                view["period"] = value
                view.pop("start", None)
                view.pop("end", None)
                await set_option(user_id, "stats_view", view)
            await show_stats(message, user_id, edit=edit, view=view)
        elif action in {"filters", "choose"}:
            await filters_menu(message, user_id, value, edit=edit)
        elif action in {"cat", "currency", "card"}:
            transactions, cards = await data_for(user_id)
            if action == "cat":
                categories = {
                    stable_key(transaction_category(tx)): transaction_category(
                        tx
                    )
                    for tx in transactions
                }
                if value not in categories:
                    raise ValueError("Категория больше не найдена.")
                view["category"] = categories[value]
            elif action == "currency":
                if value not in {tx.currency for tx in transactions}:
                    raise ValueError("Валюта не найдена.")
                view["currency"] = value
            else:
                if value != "none" and positive_int(
                    value, "ID должен быть целым числом."
                ) not in {card.id for card in cards}:
                    raise ValueError("Карта не найдена.")
                view["card_id"] = (
                    None
                    if value == "none"
                    else positive_int(value, "ID должен быть целым числом.")
                )
            await set_option(user_id, "stats_view", view)
            await show_stats(message, user_id, edit=edit)
        elif action == "reset":
            await set_option(
                user_id,
                "stats_view",
                {
                    "period": view.get("period", "30"),
                    **(
                        {"start": view["start"], "end": view["end"]}
                        if view.get("period") == "custom"
                        else {}
                    ),
                },
            )
            await show_stats(message, user_id, edit=edit)
        elif action == "dates":
            await state.set_state(AnalysisInput.dates)
            await state.update_data(analysis_screen=message.message_id)
            await send_text(
                message,
                "Введи начало и конец: 01.10.2026 31.10.2026. Обе даты"
                " включены. Отмена: /analysis_cancel",
                keyboard(user_id, [("Отмена", "periods", "")], 1),
                edit=edit,
            )
        elif action == "search":
            await state.set_state(AnalysisInput.merchant)
            await state.update_data(analysis_screen=message.message_id)
            await send_text(
                message,
                "Введи название магазина или часть названия. Отмена:"
                " /analysis_cancel",
                keyboard(user_id, [("Отмена", "filters", "")], 1),
                edit=edit,
            )
        elif action == "export":
            await show_export_menu(message, user_id, view, edit=edit)
        elif action in {"csv", "xlsx"}:
            snapshot = options.get("export_view")
            if not (
                isinstance(snapshot, dict)
                and value == snapshot.get("token")
                and isinstance(snapshot.get("view"), dict)
            ):
                await show_export_menu(message, user_id, view, edit=edit)
                return
            await report(message, user_id, action, view=snapshot["view"])
        elif action in {"important", "dismiss", "review"}:
            transactions, _ = await data_for(user_id, view, "subscriptions")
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
            transactions, _ = await data_for(user_id)
            if positive_int(value, "ID должен быть целым числом.") not in {
                tx.id for tx in transactions
            }:
                raise ValueError("Операция не найдена.")
            await set_option(user_id, "ack:" + value, True)
            await send_text(
                message,
                "Покупка отмечена твоей. Этот сигнал больше не показывается.",
                keyboard(user_id, [back_to("security")], 1),
            )
        elif action == "cashback":
            await cashback_menu(message, user_id, state)
        elif action == "help":
            await send_text(
                message, HELP, keyboard(user_id, [back_to("more")])
            )
        else:
            await report(message, user_id, action, value, edit=edit)
    except (ValueError, KeyError) as error:
        await send_text(message, str(error))


@router_stats.message(Command("analysis_cancel"))
async def cancel_input(message: Message, state: FSMContext):
    await state.clear()
    await send_text(message, "Ввод отменён. Открой /stats, чтобы продолжить.")


@router_stats.message(
    AnalysisInput.dates,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(
        {BTN_STATS, BTN_ADVICE, BTN_CARDS, BTN_HISTORY, BTN_HELP, BTN_MORE}
    ),
)
async def dates_input(message: Message, state: FSMContext):
    try:
        values = message.text.split()
        if len(values) != 2:
            raise ValueError("Введи две даты, например 01.10.2026 31.10.2026.")
        options = await get_options(message.from_user.id)
        view = dict(
            read_view(options),
            period="custom",
            start=input_date(values[0]).isoformat(),
            end=input_date(values[1]).isoformat(),
        )
        period_bounds(view)
        await set_option(message.from_user.id, "stats_view", view)
    except ValueError as error:
        await send_text(message, str(error))
        return
    screen = (await state.get_data()).get("analysis_screen")
    await state.clear()
    await show_stats(message, message.from_user.id, screen=screen)


@router_stats.message(
    AnalysisInput.merchant,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(
        {BTN_STATS, BTN_ADVICE, BTN_CARDS, BTN_HISTORY, BTN_HELP, BTN_MORE}
    ),
)
async def merchant_input(message: Message, state: FSMContext):
    query = message.text.strip()
    if not query or len(query) > 128:
        await send_text(message, "Нужно название от 1 до 128 символов.")
        return
    options = await get_options(message.from_user.id)
    view = dict(read_view(options), merchant=query)
    await set_option(message.from_user.id, "stats_view", view)
    screen = (await state.get_data()).get("analysis_screen")
    await state.clear()
    await show_stats(message, message.from_user.id, screen=screen)


@router_stats.message(
    AnalysisInput.cashback,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(
        {BTN_STATS, BTN_ADVICE, BTN_CARDS, BTN_HISTORY, BTN_HELP, BTN_MORE}
    ),
)
async def cashback_input(message: Message, state: FSMContext):
    user_id = message.from_user.id
    try:
        cards = [c for c in await get_cards(user_id) if c.user_id == user_id]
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
        await update_cashback_rule(user_id, key, rule)
    except (ValueError, KeyError) as error:
        await send_text(message, str(error))
        return
    await state.clear()
    await send_text(
        message,
        "Условия кэшбэка сохранены. Анализ: /advice",
        keyboard(user_id, [back_to("more")]),
    )


@router_stats.message(
    Command(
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
        "metrics",
    )
)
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


def export_menu(user_id, token=""):
    return keyboard(
        user_id,
        [("CSV", "csv", token), ("Excel", "xlsx", token), back_to("reports")],
    )


async def show_export_menu(message, user_id, view=None, *, edit=False):
    if view is None:
        view = read_view(await get_options(user_id))
    today = local_today(user_timezone(view["timezone"]))
    view = dict(view, as_of=today.isoformat())
    filters = view_filters(view, await get_cards(user_id))
    text = (
        f"Экспорт · {period_title(view)}\n"
        "В файл войдут расходы и возвраты по выбранным фильтрам."
    )
    text += ("\n" + "\n".join(filters)) if filters else "\nФильтры не заданы."
    token = token_hex(8)
    await set_option(user_id, "export_view", {"token": token, "view": view})
    await send_text(message, text, export_menu(user_id, token), edit=edit)


@router_stats.message(Command("export"))
async def export_command(
    message: Message, command: CommandObject, state: FSMContext
):
    await state.clear()
    kind = (command.args or "").strip().lower()
    if kind in {"csv", "xlsx"}:
        await report(message, message.from_user.id, kind)
    else:
        await show_export_menu(message, message.from_user.id)


@router_stats.message(Command("search"))
async def search_command(
    message: Message, command: CommandObject, state: FSMContext
):
    if command.args:
        query = command.args.strip()
        if len(query) > 128:
            await send_text(
                message, "Название магазина должно быть короче 129 символов."
            )
            return
        options = await get_options(message.from_user.id)
        view = dict(
            options.get("stats_view", {"period": "30"}), merchant=query
        )
        await set_option(message.from_user.id, "stats_view", view)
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
    await cashback_menu(message, message.from_user.id, state)


@router_stats.message(Command("analysis", "analysis_help"))
async def help_command(message: Message, state: FSMContext):
    await state.clear()
    await send_text(
        message, HELP, keyboard(message.from_user.id, [back_to("more")], 1)
    )


async def timezone_prompt(message, state, user_id, *, edit=False, notice=""):
    options = await get_options(user_id)
    current = options.get("timezone", "+00:00")
    await state.set_state(AnalysisInput.timezone)
    await state.update_data(
        timezone_screen=message.message_id if edit else None
    )
    await send_text(
        message,
        (notice + "\n" if notice else "") + f"Часовой пояс · UTC{current}\n"
        "Выбери смещение или введи своё, например +05:30. "
        "При сезонном переводе часов смещение можно изменить здесь.",
        keyboard(
            user_id,
            [
                (f"UTC{offset}", "set_tz", offset)
                for offset in (
                    "+00:00",
                    "+02:00",
                    "+03:00",
                    "+05:00",
                    "+07:00",
                    "+10:00",
                )
            ]
            + [("Отмена", "settings", "")],
            2,
        ),
        edit=edit,
    )


async def save_timezone(message, value, state, *, user_id=None, edit=False):
    user_id = message.from_user.id if user_id is None else user_id
    try:
        tz = user_timezone(value)
    except ValueError as error:
        await send_text(message, str(error))
        return
    minutes = int(tz.utcoffset(None).total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    offset = f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"
    await set_option(user_id, "timezone", offset)
    await set_option(user_id, "last_advice", None)
    data = await state.get_data()
    await state.clear()
    screen = data.get("timezone_screen")
    send = (
        message.edit_text
        if edit
        else editor(message, screen)
        if screen
        else message.answer
    )
    await render(
        send,
        f"Настройки\n\nЧасовой пояс сохранён · UTC{offset}.",
        settings_keyboard(user_id),
    )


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
    ~F.text.in_(
        {BTN_STATS, BTN_ADVICE, BTN_CARDS, BTN_HISTORY, BTN_HELP, BTN_MORE}
    ),
)
async def timezone_input(message: Message, state: FSMContext):
    await save_timezone(message, message.text, state)

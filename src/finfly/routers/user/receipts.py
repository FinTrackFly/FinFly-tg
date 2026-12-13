import asyncio
import logging
from secrets import token_hex
from html import escape
from datetime import date
from decimal import Decimal
from time import perf_counter
from types import SimpleNamespace

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InputRichMessage,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from finfly.core.constants import (
    CATEGORY_NAMES,
    DEFAULT_CATEGORY,
    HISTORY_LIMIT,
)
from finfly.core.keyboards import (
    CLARIFY_LABELS,
    FIELD_LABELS,
    PERIOD_INCOME_VIEW,
    HistoryAction,
    ManualAction,
    TxAction,
    TxCard,
    TxCategory,
    history_kb,
    short_amount,
    transaction_kb,
    tx_callback,
    with_history,
)
from finfly.core.operations import (
    FIXED_CATEGORIES,
    TYPE_LABELS,
    OperationType,
    missing_fields,
)
from finfly.core.state import (
    MANUAL_DRAFT,
    OPERATION_FORM_PENDING,
    OperationForm,
)
from finfly.core.texts import (
    BTN_HISTORY,
    NO_MERCHANT,
    RECEIPT_ERROR,
    RECEIPT_PROCESSING,
    RECEIPT_TIMEOUT,
    TX_DELETED,
    TX_NOT_FOUND,
)
from finfly.core.utils import category_icon, format_money
from finfly.db.models import Card, Transaction
from finfly.db.requests import (
    add_transaction,
    delete_transaction,
    get_cards,
    get_remembered_category,
    get_source_transaction,
    get_transaction,
    history_page,
    update_transaction,
)
from finfly.routers.user.operation_input import (
    MANUAL_HINT,
    PROMPTS,
    field_value,
    parse_manual_line,
)
from finfly.routers.user.screens import editor, render, render_rich
from finfly.services import receipts
from finfly.services.receipt_images import (
    InvalidReceiptImageError,
    download_image,
)
from finfly.services.receipts import ReceiptJobs, ReceiptSource, timed
from finfly.services.stats import (
    build_summary,
    clear_option,
    display_money,
    get_options,
    load_transactions,
    period_bounds,
    period_title,
    read_view,
    select_income,
    set_option,
)

router_receipts = Router()
logger = logging.getLogger(__name__)
HISTORY_TITLES = {
    "all": "Операции",
    "income": "Доходы",
    "expense": "Расходы и возвраты",
    "pending": "Нужно уточнить",
    "undated": "Операции без даты",
    "search": "Поиск по магазину",
    PERIOD_INCOME_VIEW: "Доходы",
}
FORM_EXPIRED = "Сессия ввода завершилась. Начни новый ручной ввод."


def category_label(category):
    return "Прочее" if category == DEFAULT_CATEGORY else category


def format_transaction(tx: Transaction, cards: list[Card]) -> str:
    card = next((card for card in cards if card.id == tx.card_id), None)
    amount = (
        format_money(tx.amount, tx.currency or "?")
        if tx.amount is not None
        else "сумма?"
    )
    day = (
        tx.purchase_date.strftime("%d.%m.%Y") if tx.purchase_date else "дата?"
    )
    title = TYPE_LABELS.get(tx.kind, "Тип не определён")
    lines = [
        f"{' '.join(tx.merchant.split())} · {amount}",
        f"{title} · {day}",
        category_label(tx.category) or "Категория?",
    ]
    if card:
        suffix = f" •• {card.last4}" if card.last4 else ""
        lines.append("Карта · " + " ".join(card.name.split()) + suffix)
    if pending := missing_fields(tx):
        lines.append(
            "Требуется уточнение · "
            + ", ".join(FIELD_LABELS[field].lower() for field in pending)
        )
        if {"kind", "purchase_date", "amount", "currency"}.intersection(
            pending
        ):
            lines.append("Уточни данные, чтобы операция попала в сводку.")
    return "\n".join(lines)


def card_html(tx, cards):
    first, kind_date, category, *extras = format_transaction(tx, cards).split(
        "\n"
    )
    title, _, amount = first.rpartition(" · ")
    icon = {
        OperationType.EXPENSE: category_icon(tx.category),
        OperationType.INCOME: "↙",
        OperationType.REFUND: "↩",
        OperationType.OWN_TRANSFER: "↔",
    }.get(tx.kind, "📝")
    value = short_amount(tx) if tx.amount is not None else amount
    lines = [
        f"{icon} <b>{escape(title)}</b>",
        f"<b>{escape(value)}</b>",
        "",
        f"{escape(kind_date)} · {escape(category)}",
    ]
    lines.extend(escape(line) for line in extras)
    items = getattr(tx, "items", ())
    if items:
        lines.extend(["", f"🧾 Чек · позиций: {len(items)}"])
    return "\n".join(lines)


async def show_transaction(send, user_id, tx, history=None):
    cards = await get_cards(user_id) if tx.card_id else []
    await timed(
        "telegram_reply",
        render(
            send,
            ("<b>Сохранено</b>\n\n" if not missing_fields(tx) else "")
            + card_html(tx, cards),
            transaction_kb(tx, history),
            parse_mode="HTML",
        ),
    )


def message_source(message, media=None):
    return ReceiptSource(
        message.chat.id,
        message.message_id,
        media.file_unique_id if media is not None else None,
    )


def manual_button(user_id, *, retry=False):
    return buttons(
        [("Добавить вручную", ManualAction(owner=user_id, action="open"))]
        + (
            [
                (
                    "Повторить распознавание",
                    ManualAction(owner=user_id, action="retry"),
                )
            ]
            if retry
            else []
        ),
        1,
    )


async def handle_receipt(message: Message, media=None, text="", *, jobs=None):
    jobs = jobs if jobs is not None else ReceiptJobs()
    user_id = message.from_user.id
    source = message_source(message, media)
    reply = await timed("telegram_progress", message.reply(RECEIPT_PROCESSING))

    async def work():
        started = perf_counter()
        async with asyncio.timeout(receipts.RECEIPT_DEADLINE):
            if tx := await get_source_transaction(user_id, **source.fields()):
                logger.info("receipt outcome=duplicate")
                return tx
            image = None
            if media is not None:
                image = await timed(
                    "download_validate", download_image(message.bot, media)
                )
            await jobs.notify(user_id, message.answer)
            return await receipts.process_receipt(
                user_id, image=image, text=text, source=source, started=started
            )

    try:
        tx = await jobs.run(user_id, source, work)
    except InvalidReceiptImageError as error:
        note = f"{error} Операцию можно ввести вручную."
        retry = False
    except TimeoutError:
        note = RECEIPT_TIMEOUT
        retry = True
    except Exception as error:
        logger.warning("receipt outcome=error code=%s", type(error).__name__)
        note = RECEIPT_ERROR
        retry = True
    else:
        if tx is not None:
            await show_transaction(reply.edit_text, user_id, tx)
            return
        note = "Не удалось распознать операцию. Можно ввести её вручную."
        retry = True

    await timed(
        "telegram_reply",
        reply.edit_text(
            note, reply_markup=manual_button(user_id, retry=retry)
        ),
    )


@router_receipts.message(F.photo)
async def receipt_photo(message: Message, receipt_jobs: ReceiptJobs):
    await handle_receipt(message, media=message.photo[-1], jobs=receipt_jobs)


@router_receipts.message(F.document)
async def receipt_document(message: Message, receipt_jobs: ReceiptJobs):
    await handle_receipt(message, media=message.document, jobs=receipt_jobs)


def details(tx):
    lines = [f"Добавлено (UTC): {tx.created_at:%d.%m.%Y %H:%M}"]
    if tx.file_unique_id:
        lines.append("Источник · Фото чека")
    if tx.description:
        lines.append(tx.description[:300])
    if tx.edited_fields:
        lines.append(
            "Изменено: "
            + ", ".join(
                FIELD_LABELS[field]
                for field in tx.edited_fields
                if field in FIELD_LABELS
            )
        )
    if tx.items:
        lines.append("Позиции по распознанному чеку")
        for item in tx.items[:10]:
            name = str(item.get("name", ""))[:100]
            quantity = item.get("quantity", 1)
            lines.append(f"• {name} ×{quantity} · {item.get('price', '?')}")
        if len(tx.items) > 10:
            lines.append(f"Ещё позиций: {len(tx.items) - 10}")
    return "\n".join(lines)


def rich_details(tx):
    rows = []
    for item in tx.items[:10]:
        name = escape(str(item.get("name", ""))[:100])
        quantity = escape(str(item.get("quantity", 1)))
        price = escape(str(item.get("price", "?")))
        rows.append(
            f"<tr><td>{name}</td><td>{quantity}</td><td>{price}</td></tr>"
        )
    if len(tx.items) > 10:
        rows.append(
            "<tr><td>Ещё позиций</td>"
            + f"<td>{len(tx.items) - 10}</td><td>—</td></tr>"
        )
    heading = "<tr><th>Позиция</th><th>Кол-во</th><th>Сумма</th></tr>"
    metadata = "<br>".join(
        escape(line) for line in details(tx).split("\nПозиции")[0].splitlines()
    )
    return InputRichMessage(
        html="<h4>"
        + escape(tx.merchant)
        + "</h4>"
        + f"<p>{metadata}</p>"
        + "<details open><summary>Позиции чека</summary><table>"
        + heading
        + "".join(rows)
        + "</table></details>",
    )


def detail_buttons(tx, back):
    builder = InlineKeyboardBuilder()
    if tx.amount is not None and tx.currency:
        builder.button(
            text="Копировать сумму",
            copy_text=CopyTextButton(text=str(tx.amount)),
        )
    builder.button(text="Назад", callback_data=back)
    builder.adjust(1)
    return builder.as_markup()


def buttons(entries, columns=2):
    builder = InlineKeyboardBuilder()
    styles = {
        "Сохранить": "success",
        "Удалить окончательно": "danger",
        "Добавить вручную": "primary",
        "Заполнить по шагам": "primary",
    }
    for index, (title, action) in enumerate(entries):
        style = styles.get(title)
        if index == 0 and title in CLARIFY_LABELS.values():
            style = "primary"
        builder.button(text=title, callback_data=action, style=style)
    builder.adjust(columns)
    return builder.as_markup()


async def show_period_income(send, user_id, page):
    view = read_view(await get_options(user_id))
    start, end = period_bounds(view)
    transactions = await load_transactions(user_id, start=start, end=end)
    income = select_income(transactions, view, user_id=user_id)
    income.sort(key=lambda tx: (tx.purchase_date, tx.id), reverse=True)

    last_page = max(0, (len(income) - 1) // HISTORY_LIMIT)
    page = min(max(0, page), last_page)
    offset = page * HISTORY_LIMIT
    title = f"Доходы · {period_title(view)}"
    if last_page:
        title += f" · {page + 1}/{last_page + 1}"
    lines = [title]
    cards = {card.id: card.name for card in await get_cards(user_id)}
    if view.get("currency"):
        lines.append(f"Валюта · {view['currency']}")
    if "card_id" in view:
        card_id = view["card_id"]
        card = (
            "Без карты" if card_id is None else cards.get(card_id, "Удалена")
        )
        lines.append(f"Карта · {card}")
    totals = build_summary(income).income
    if totals:
        lines.extend(
            f"Итого · {code} · {display_money(total, code)}"
            for code, total in sorted(totals.items())
        )
    else:
        lines.append("За выбранный период доходов нет.")
    await render(
        send,
        "\n".join(lines),
        history_kb(
            income[offset : offset + HISTORY_LIMIT],
            user_id,
            PERIOD_INCOME_VIEW,
            page,
            last_page,
            card_names=cards,
        ),
    )


async def show_history(send, user_id, view="all", page=0):
    if view == PERIOD_INCOME_VIEW:
        await show_period_income(send, user_id, page)
        return
    options = await get_options(user_id)
    query = options.get("history_merchant", "") if view == "search" else ""
    transactions, page, last_page, pending = await history_page(
        user_id, view, page, HISTORY_LIMIT, query
    )
    text = f"Поиск · {query}" if query else HISTORY_TITLES[view]
    if last_page:
        text += f" · {page + 1}/{last_page + 1}"
    if not transactions:
        text += (
            "\nСовпадений нет. Попробуй другое название."
            if query
            else "\nЗдесь пока нет операций."
        )
        if view == "all":
            text += (
                " Пришли фото чека, перешли текст банка "
                "или добавь операцию вручную."
            )
    await render(
        send,
        text,
        history_kb(
            transactions,
            user_id,
            view,
            page,
            last_page,
            pending,
            has_draft=bool(options.get(MANUAL_DRAFT)),
        ),
    )


@router_receipts.message(Command("history", "operations"))
@router_receipts.message(F.text.in_({BTN_HISTORY, "🧾 История"}))
async def cmd_history(message: Message, state: FSMContext):
    await state.clear()
    await show_history(message.answer, message.from_user.id)


@router_receipts.callback_query(HistoryAction.filter())
async def go_history(
    callback: CallbackQuery, callback_data: HistoryAction, state: FSMContext
):
    if callback_data.owner != callback.from_user.id:
        await callback.answer(
            "Эта кнопка для другого пользователя.", show_alert=True
        )
        return
    if callback_data.view not in HISTORY_TITLES:
        await callback.answer()
        return
    await state.clear()
    await callback.answer()
    await show_history(
        callback.message.edit_text,
        callback.from_user.id,
        callback_data.view,
        callback_data.page,
    )


def manual_tx(fields):
    return SimpleNamespace(
        **(
            {
                "kind": None,
                "merchant": NO_MERCHANT,
                "amount": None,
                "currency": None,
                "purchase_date": None,
                "category": None,
                "card_id": None,
            }
            | fields
        )
    )


def manual_source(message, user_id):
    original = getattr(message, "reply_to_message", None)
    if original and original.from_user and original.from_user.id == user_id:
        media = original.photo[-1] if original.photo else original.document
        return message_source(original, media)
    return None


async def start_manual(
    send, state, user_id, screen=None, history=None, *, source=None
):
    await state.clear()
    await set_option(user_id, OPERATION_FORM_PENDING, True)

    def action(name):
        return ManualAction(owner=user_id, action=name)

    result = await render(
        send,
        MANUAL_HINT,
        buttons(
            [
                ("Заполнить по шагам", action("steps")),
                ("Отмена", action("cancel")),
            ],
            1,
        ),
    )
    screen = result if screen is None else screen
    if screen:
        await state.set_data(
            {
                "screen": screen.message_id,
                "draft": {},
                "source": source.fields() if source else None,
                "history": history,
            }
        )
        await state.set_state(OperationForm.manual_line)


async def cancel_operation(message, state, data):
    await state.clear()
    user_id = message.from_user.id
    send = editor(message, data["screen"])
    history = data.get("history")
    if tx_id := data.get("tx_id"):
        if tx := await get_transaction(user_id, tx_id):
            await show_transaction(send, user_id, tx, history)
            return
    if "draft" in data:
        await clear_option(user_id, MANUAL_DRAFT)
    await show_history(send, user_id, *(history or ("all", 0)))


@router_receipts.message(Command("manual"))
async def cmd_manual(message: Message, state: FSMContext):
    await start_manual(message.answer, state, message.from_user.id)


async def show_preview(send, state, user_id, data, *, edit=False):
    data = {key: value for key, value in data.items() if key != "field"}
    await state.set_state(OperationForm.preview)
    await state.set_data(data)
    await keep_manual_draft(user_id, data)
    tx = manual_tx(data["draft"])
    cards = await get_cards(user_id) if tx.card_id else []

    def action(name):
        return ManualAction(owner=user_id, action=name)

    if edit:
        entries = [
            (title, action(field))
            for field, title in FIELD_LABELS.items()
            if field != "category" or tx.kind not in FIXED_CATEGORIES
        ]
        entries += [("Назад", action("back")), ("Отмена", action("cancel"))]
    else:
        pending = missing_fields(tx)
        if pending:
            label = (
                CLARIFY_LABELS[pending[0]]
                if len(pending) == 1
                else "Заполнить недостающие поля"
            )
            primary = (label, action("steps"))
        else:
            source_id = data["source"]["message_id"]
            primary = (
                "Сохранить",
                action(
                    with_history(
                        f"save.{source_id}",
                        data.get("history"),
                    )
                ),
            )
        entries = [
            primary,
            ("Изменить", action("edit")),
            ("Отмена", action("cancel")),
        ]
    await render(
        send,
        "<b>Проверь перед сохранением</b>\n\n" + card_html(tx, cards),
        buttons(entries),
        parse_mode="HTML",
    )


async def keep_manual_draft(user_id, data):
    draft = data["draft"]
    if draft:
        await set_option(
            user_id,
            MANUAL_DRAFT,
            {
                "draft": {
                    key: str(value)
                    if isinstance(value, (date, Decimal))
                    else value
                    for key, value in draft.items()
                },
                "source": data.get("source"),
                "history": data.get("history"),
            },
        )


async def ask_field(
    send, state, user_id, data, tx, field, *, complete=False, error=None
):
    manual = "draft" in data
    step = data.get("field")
    if complete and step and step != field:
        data = data | {"step_back": [*data.get("step_back", ()), step]}
    data = data | {"field": field, "complete": complete}
    await state.set_data(data)
    await state.set_state(
        OperationForm.value if field in PROMPTS else OperationForm.choice
    )
    if manual:
        await keep_manual_draft(user_id, data)
    if field in PROMPTS:
        await set_option(user_id, OPERATION_FORM_PENDING, True)
    history = data.get("history")

    def action(name):
        if manual:
            return ManualAction(owner=user_id, action=name)
        return tx_callback(tx.id, name, history)

    entries = []
    if field == "purchase_date":
        entries.extend(
            (title, action(f"day.{value}"))
            for title, value in (("Сегодня", "today"), ("Вчера", "yesterday"))
        )
    if field == "kind":
        entries = [
            (label, action(f"type.{kind}"))
            for kind, label in TYPE_LABELS.items()
        ]
    elif field == "category":
        entries = [
            (category_label(label), action(f"cat.{index}"))
            for index, label in enumerate(CATEGORY_NAMES)
        ]
    elif field == "card_id":
        entries = [
            (card.name, action(f"card.{card.id}"))
            for card in await get_cards(user_id)
        ]
        entries.append(("Без карты", action("card.0")))
    entries.append(("Назад", action("back")))
    if manual:
        entries.append(("Отмена", action("cancel")))
    headline = format_transaction(tx, [])
    prompt = error or PROMPTS.get(
        field, f"Выбери поле «{FIELD_LABELS[field]}»."
    )
    if complete:
        remaining = missing_fields(tx)
        if remaining:
            prompt = f"Осталось полей · {len(remaining)}\n{prompt}"
    await render(
        send,
        headline + "\n\n" + prompt,
        buttons(entries, 2 if field in {"kind", "category"} else 1),
    )


async def continue_form(send, state, user_id, data, tx, *, complete):
    pending = missing_fields(tx)
    if complete and pending:
        await ask_field(
            send, state, user_id, data, tx, pending[0], complete=True
        )
    elif "draft" in data:
        await show_preview(send, state, user_id, data)
    else:
        await state.clear()
        await show_transaction(send, user_id, tx, data.get("history"))


async def apply_field(send, state, user_id, data, field, value):
    if "draft" in data:
        draft = data["draft"] | {field: value}
        if field == "kind":
            tx = manual_tx(data["draft"])
            if value != tx.kind:
                draft["category"] = FIXED_CATEGORIES.get(value)
        data = data | {"draft": draft}
        tx = manual_tx(draft)
    else:
        tx = await update_transaction(user_id, data["tx_id"], **{field: value})
        if tx is None:
            await state.clear()
            await render(send, TX_NOT_FOUND)
            return
    await continue_form(
        send,
        state,
        user_id,
        data,
        tx,
        complete=data.get("complete", False)
        or (field == "kind" and not tx.category),
    )


@router_receipts.message(
    StateFilter(OperationForm.manual_line, OperationForm.preview),
    F.text,
    ~F.text.startswith("/"),
)
async def manual_line(message: Message, state: FSMContext):
    data = await state.get_data()
    if "screen" not in data or "draft" not in data:
        return
    send = editor(message, data["screen"])
    uid = message.from_user.id
    try:
        draft = await parse_manual_line(uid, message.text)
    except ValueError as error:
        if data["draft"]:
            await message.answer(
                str(error) + " Можно нажать «Изменить» в карточке."
            )
            return
        await render(
            send,
            str(error),
            buttons(
                [
                    (
                        "Заполнить по шагам",
                        ManualAction(owner=uid, action="steps"),
                    ),
                    ("Отмена", ManualAction(owner=uid, action="cancel")),
                ],
                1,
            ),
        )
        return
    remembered = await get_remembered_category(uid, draft["merchant"])
    previous = data["draft"]
    kind = previous.get("kind") or OperationType.EXPENSE
    category = (
        previous.get("category")
        if draft["merchant"] == previous.get("merchant")
        else None
    )
    draft = previous | draft
    draft.update(
        kind=kind,
        category=FIXED_CATEGORIES.get(kind)
        or category
        or (remembered if remembered in CATEGORY_NAMES else DEFAULT_CATEGORY),
    )
    if not data["source"]:
        data["source"] = message_source(message).fields()
    await show_preview(send, state, uid, data | {"draft": draft})


@router_receipts.message(OperationForm.value, F.text, ~F.text.startswith("/"))
async def edit_value(message: Message, state: FSMContext):
    data = await state.get_data()
    if "screen" not in data or data.get("field") not in PROMPTS:
        return
    user_id = message.from_user.id
    field = data["field"]
    send = editor(message, data["screen"])
    try:
        value = await field_value(user_id, field, message.text)
    except ValueError as error:
        tx = (
            manual_tx(data["draft"])
            if "draft" in data
            else await get_transaction(user_id, data["tx_id"])
        )
        if tx is not None:
            await ask_field(
                send,
                state,
                user_id,
                data,
                tx,
                field,
                complete=data.get("complete", False),
                error=str(error),
            )
        return
    if "draft" in data and not data["source"]:
        data["source"] = message_source(message).fields()
    await apply_field(send, state, user_id, data, field, value)


def pick_field(action):
    mode, dot, value = action.partition(".")
    if dot and mode == "day" and value in {"today", "yesterday"}:
        return "purchase_date", {"today": "сегодня", "yesterday": "вчера"}[
            value
        ]
    if dot and mode == "type":
        return "kind", OperationType(value)
    if (
        dot
        and mode == "cat"
        and value.isdecimal()
        and int(value) < len(CATEGORY_NAMES)
    ):
        return "category", CATEGORY_NAMES[int(value)]
    if dot and mode == "card" and value.isdecimal():
        return "card_id", int(value) or None
    raise ValueError("Вариант недоступен.")


@router_receipts.callback_query(F.data == "manual")
async def manual_action(callback: CallbackQuery, state: FSMContext):
    original = getattr(callback.message, "reply_to_message", None)
    if (
        original
        and original.from_user
        and original.from_user.id != callback.from_user.id
    ):
        await callback.answer(
            "Эта кнопка для другого пользователя.", show_alert=True
        )
        return
    await manual_callback(
        callback,
        ManualAction(owner=callback.from_user.id, action="open"),
        state,
    )


@router_receipts.callback_query(ManualAction.filter())
async def manual_callback(
    callback: CallbackQuery,
    callback_data: ManualAction,
    state: FSMContext,
    receipt_jobs: ReceiptJobs = None,
):
    user_id = callback.from_user.id
    if callback_data.owner != user_id:
        await callback.answer(
            "Эта кнопка для другого пользователя.", show_alert=True
        )
        return
    await callback.answer()
    message = callback.message
    send = message.edit_text
    action, history = action_history(callback_data.action)
    if action == "search":
        await state.set_data({"history_search_screen": message.message_id})
        await state.set_state(OperationForm.history_search)
        await render(
            send,
            "Введи название магазина или его часть.",
            buttons(
                [
                    (
                        "Отмена",
                        HistoryAction(owner=user_id, view="all", page=0),
                    ),
                ],
                1,
            ),
        )
        return
    if action == "resume":
        saved = (await get_options(user_id, snapshot=MANUAL_DRAFT)).get(
            MANUAL_DRAFT
        )
        if not saved:
            await show_history(send, user_id)
            return
        draft = saved["draft"]
        if draft.get("amount") is not None:
            draft["amount"] = Decimal(draft["amount"])
        if draft.get("purchase_date"):
            draft["purchase_date"] = date.fromisoformat(draft["purchase_date"])
        data = saved | {"screen": message.message_id}
        await set_option(user_id, OPERATION_FORM_PENDING, True)
        await show_preview(send, state, user_id, data)
        return
    if action == "retry":
        original = message.reply_to_message
        if manual_source(message, user_id) is None:
            await render(
                send, "Исходное сообщение недоступно. Пришли его ещё раз."
            )
            return
        media = original.photo[-1] if original.photo else original.document
        await handle_receipt(
            original, media=media, text=original.text or "", jobs=receipt_jobs
        )
        return
    if action == "open":
        await start_manual(
            send,
            state,
            user_id,
            message,
            history,
            source=manual_source(message, user_id),
        )
        return
    if action == "new":
        await start_manual(send, state, user_id, message, history)
        return

    data = await state.get_data()
    draft = (
        data.get("draft") if data.get("screen") == message.message_id else None
    )
    if action.startswith("save."):
        _, _, source_id = action.partition(".")
        if not source_id.isdecimal():
            return
        if (
            not draft
            or str((data.get("source") or {}).get("message_id")) != source_id
        ):
            origin = manual_source(message, user_id)
            source = (
                origin
                if origin and str(origin.message_id) == source_id
                else ReceiptSource(message.chat.id, int(source_id))
            )
            if tx := await get_source_transaction(user_id, **source.fields()):
                await show_transaction(send, user_id, tx, history)
            else:
                await show_expired_form(send, user_id)
            return
        tx = manual_tx(draft)
        if missing_fields(tx):
            await continue_form(send, state, user_id, data, tx, complete=True)
            return
        try:
            saved = await timed(
                "manual_write",
                add_transaction(
                    user_id=user_id, manual=True, **draft, **data["source"]
                ),
            )
        except ValueError as error:
            await ask_field(
                send,
                state,
                user_id,
                data,
                tx,
                "card_id",
                error=str(error),
            )
            return
        await state.clear()
        await clear_option(user_id, MANUAL_DRAFT)
        await show_transaction(send, user_id, saved, data.get("history"))
        return
    if draft is None:
        await show_expired_form(send, user_id)
        return
    tx = manual_tx(draft)
    if action == "cancel":
        await state.clear()
        await clear_option(user_id, MANUAL_DRAFT)
        await show_history(send, user_id, *(data.get("history") or ("all", 0)))
    elif action == "steps":
        await continue_form(send, state, user_id, data, tx, complete=True)
    elif action == "edit":
        await show_preview(send, state, user_id, data, edit=True)
    elif action == "back":
        if data.get("complete") and (steps := data.get("step_back")):
            data = {
                key: value for key, value in data.items() if key != "field"
            }
            await ask_field(
                send,
                state,
                user_id,
                data | {"step_back": steps[:-1]},
                tx,
                steps[-1],
                complete=True,
            )
        else:
            await show_preview(send, state, user_id, data)
    elif action in FIELD_LABELS:
        await ask_field(send, state, user_id, data, tx, action)
    else:
        try:
            field, value = pick_field(action)
            if field != data.get("field"):
                return
            if field == "purchase_date":
                value = await field_value(user_id, field, value)
            if field == "category" and tx.kind in FIXED_CATEGORIES:
                return
            await apply_field(send, state, user_id, data, field, value)
        except ValueError as error:
            await ask_field(
                send,
                state,
                user_id,
                data,
                tx,
                data.get("field") or "kind",
                complete=data.get("complete", False),
                error=str(error),
            )


async def show_expired_form(send, user_id):
    saved = await get_options(user_id, snapshot=MANUAL_DRAFT)
    entries = [("Новый ввод", ManualAction(owner=user_id, action="new"))]
    if saved.get(MANUAL_DRAFT):
        entries.insert(
            0,
            (
                "Продолжить черновик",
                ManualAction(owner=user_id, action="resume"),
            ),
        )
    await render(
        send,
        FORM_EXPIRED,
        buttons(entries, 1),
    )


@router_receipts.message(
    OperationForm.history_search, F.text, ~F.text.startswith("/")
)
async def history_search_input(message: Message, state: FSMContext):
    query = message.text.strip()
    if not 0 < len(query) <= 128:
        await message.answer("Введи до 128 символов названия магазина.")
        return
    data = await state.get_data()
    await set_option(message.from_user.id, "history_merchant", query)
    await state.clear()
    await show_history(
        editor(message, data["history_search_screen"]),
        message.from_user.id,
        "search",
    )


@router_receipts.message(OperationForm.choice, F.text, ~F.text.startswith("/"))
async def operation_choice_input(message: Message):
    await message.answer("Выбери вариант кнопкой под карточкой операции.")


@router_receipts.message(StateFilter(None), F.text, ~F.text.startswith("/"))
async def receipt_text(message: Message, receipt_jobs: ReceiptJobs = None):
    user_id = message.from_user.id
    options = await get_options(user_id, snapshot=OPERATION_FORM_PENDING)
    if options.get(OPERATION_FORM_PENDING):
        await show_expired_form(message.answer, user_id)
        await clear_option(user_id, OPERATION_FORM_PENDING)
        return
    await handle_receipt(message, text=message.text, jobs=receipt_jobs)


@router_receipts.callback_query(TxCategory.filter())
async def tx_set_category(
    callback: CallbackQuery, callback_data: TxCategory, state: FSMContext
):
    await tx_action(
        callback,
        TxAction(
            action=f"cat.{callback_data.index}",
            tx_id=callback_data.tx_id,
        ),
        state,
    )


@router_receipts.callback_query(TxCard.filter())
async def tx_set_card(
    callback: CallbackQuery, callback_data: TxCard, state: FSMContext
):
    await tx_action(
        callback,
        TxAction(
            action=f"card.{callback_data.card_id}",
            tx_id=callback_data.tx_id,
        ),
        state,
    )


def action_history(action):
    action, *location = action.split("~")
    if (
        len(location) == 2
        and location[0] in HISTORY_TITLES
        and location[1].isdecimal()
    ):
        return action, (location[0], int(location[1]))
    return action, None


@router_receipts.callback_query(TxAction.filter())
async def tx_action(
    callback: CallbackQuery, callback_data: TxAction, state: FSMContext
):
    user_id = callback.from_user.id
    tx = await get_transaction(user_id, callback_data.tx_id)
    action, history = action_history(callback_data.action)
    if tx is None:
        await callback.answer(TX_NOT_FOUND, show_alert=True)
        return
    message = callback.message
    send = message.edit_text
    data = {"screen": message.message_id, "tx_id": tx.id, "history": history}
    previous = await state.get_data()
    confirming = action.startswith("confirm.")
    if confirming and not (
        previous.get("delete_token") == action.removeprefix("confirm.")
        and previous.get("screen") == message.message_id
        and previous.get("tx_id") == tx.id
    ):
        await callback.answer("Подтверждение уже недоступно.", show_alert=True)
        return
    await callback.answer()
    if action in {"open", "back", "cancel_delete"}:
        await state.clear()
        await show_transaction(send, user_id, tx, history)
    elif action in {"details", "delete"}:
        await state.clear()
        back = tx_callback(tx.id, "back", history)
        if action == "details":
            markup = detail_buttons(tx, back)
            if tx.items:
                await render_rich(send, rich_details(tx), details(tx), markup)
            else:
                await render(send, details(tx), markup)
        else:
            token = token_hex(4)
            await state.set_data(data | {"delete_token": token})
            confirm = tx_callback(tx.id, f"confirm.{token}", history)
            await render(
                send,
                f"Удалить «{tx.merchant}» · {short_amount(tx)}?",
                buttons([("Удалить окончательно", confirm), ("Отмена", back)]),
            )
    elif confirming:
        await state.clear()
        await delete_transaction(user_id, tx.id)
        if history:
            await show_history(send, user_id, *history)
        else:
            await render(send, TX_DELETED)
    elif action == "edit":
        await state.clear()
        entries = [
            (title, tx_callback(tx.id, field, history))
            for field, title in FIELD_LABELS.items()
            if field != "category" or tx.kind not in FIXED_CATEGORIES
        ]
        entries.extend(
            [
                ("Удалить", tx_callback(tx.id, "delete", history)),
                ("Назад", tx_callback(tx.id, "back", history)),
            ]
        )
        await render(
            send,
            format_transaction(tx, []) + "\n\nЧто изменить?",
            buttons(entries),
        )
    elif action == "complete":
        await continue_form(send, state, user_id, data, tx, complete=True)
    elif action in FIELD_LABELS or action == "card":
        await ask_field(
            send,
            state,
            user_id,
            data,
            tx,
            "card_id" if action == "card" else action,
        )
    else:
        if (
            previous.get("screen") == message.message_id
            and previous.get("tx_id") == tx.id
        ):
            data["complete"] = previous.get("complete", False)
        if action.startswith(("type_", "set_")) or action == "count":
            value = "expense" if action == "count" else action.split("_", 1)[1]
            action = f"type.{value}"
        try:
            field, value = pick_field(action)
            if not (
                previous.get("screen") == message.message_id
                and previous.get("tx_id") == tx.id
                and previous.get("field") == field
            ):
                await render(
                    send, "Этот шаг уже завершён.", transaction_kb(tx, history)
                )
                return
            if field == "purchase_date":
                value = await field_value(user_id, field, value)
            if (
                field != "category"
                or tx.kind
                and tx.kind not in FIXED_CATEGORIES
            ):
                await apply_field(send, state, user_id, data, field, value)
        except ValueError as error:
            await render(
                send,
                str(error),
                buttons(
                    [
                        ("Назад", tx_callback(tx.id, "back", history)),
                    ]
                ),
            )

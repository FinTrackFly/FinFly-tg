from secrets import token_hex

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from finfly.core.constants import CATEGORY_NAMES, CURRENCY_SYMBOLS
from finfly.core.keyboards import AnalysisAction, CardAction, SKIP_CALLBACK
from finfly.core.state import CardForm
from finfly.core.texts import (
    BTN_ADVICE,
    BTN_CARDS,
    BTN_HELP,
    BTN_HISTORY,
    BTN_MORE,
    BTN_STATS,
)
from finfly.db.requests import (
    add_card,
    delete_card,
    get_cards,
    update_card,
    update_cashback_rule,
)
from finfly.routers.user.screens import editor, render
from finfly.services.stats import get_options, parse_cashback_rule

router_cards = Router()
PAGE_SIZE = 8
CARD_INPUT = (
    F.text
    & ~F.text.startswith("/")
    & ~F.text.in_(
        {BTN_ADVICE, BTN_CARDS, BTN_HELP, BTN_HISTORY, BTN_MORE, BTN_STATS}
    )
)


def keyboard(entries, columns=1):
    builder = InlineKeyboardBuilder()
    for title, action in entries:
        style = None
        if isinstance(action, CardAction):
            if action.action.startswith("confirm."):
                style = "danger"
            elif action.action in {"add", "rule"}:
                style = "primary"
        builder.button(text=title, callback_data=action, style=style)
    return builder.adjust(columns).as_markup()


def card_button(title, action, card_id=0):
    return title, CardAction(action=action, card_id=card_id)


def card_title(card):
    return card.name + (f" •• {card.last4}" if card.last4 else "")


async def send_cards(message, user_id, *, edit=False, page=0):
    cards = await get_cards(user_id)
    last = max(0, (len(cards) - 1) // PAGE_SIZE)
    page = min(page, last)
    title = "Мои карты" if cards else "Карт пока нет"
    if last:
        title += f" · {page + 1}/{last + 1}"
    entries = [card_button("Добавить карту", "add")]
    entries.extend(
        card_button(card_title(card), "open", card.id)
        for card in cards[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    )
    if page:
        entries.append(card_button("← Новее", "list", page - 1))
    if page < last:
        entries.append(card_button("Раньше →", "list", page + 1))
    entries.append(("← Ещё", AnalysisAction(owner=user_id, action="more")))
    await render(
        message.edit_text if edit else message.answer, title, keyboard(entries)
    )


async def show_card(send, user_id, card, *, notice="", page=0):
    options = await get_options(user_id)
    rules = [
        r
        for r in options.get("cashback_rules", [])
        if isinstance(r, dict) and r.get("card_id") == card.id
    ]
    lines = [card_title(card)]
    if notice:
        lines.append(notice)
    lines += ["", "Кэшбэк в расчёте"]
    last = max(0, (len(rules) - 1) // PAGE_SIZE)
    page = min(page, last)
    if last:
        lines[-1] += f" · {page + 1}/{last + 1}"
    for rule in rules[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        category = (
            rule["category"]
            if rule["category"] != "*"
            else "Остальные покупки"
        )
        limit = rule.get("cap")
        limit_label = (
            f"до {limit} в месяц" if limit is not None else "без лимита"
        )
        lines.append(
            f"{category} · {rule['currency']} · "
            f"{rule['rate']}% · {limit_label}"
        )
    if not rules:
        lines.append("Ставки пока не заданы.")
    if card.cashback:
        lines.extend(["", "Заметка о карте · " + card.cashback[:400]])
    entries = []
    if page:
        entries.append(
            card_button("← Предыдущие ставки", f"open.{page - 1}", card.id)
        )
    if page < last:
        entries.append(
            card_button("Следующие ставки →", f"open.{page + 1}", card.id)
        )
    entries += [
        card_button("Настроить кэшбэк", "rule", card.id),
        card_button("Изменить название", "name", card.id),
        card_button("Изменить последние цифры", "last4", card.id),
        card_button("Удалить карту", "delete", card.id),
        card_button("← К картам", "list"),
    ]
    await render(send, "\n".join(lines), keyboard(entries))


@router_cards.message(Command("cards"))
@router_cards.message(F.text == BTN_CARDS)
async def cmd_cards(message: Message, state: FSMContext):
    await state.clear()
    await send_cards(message, message.from_user.id)


async def card_field(send, state, screen, field, card_id=0, **data):
    token = token_hex(4)
    await state.set_data(
        {
            "card_screen": screen,
            "card_id": card_id,
            "card_token": token,
            **data,
        }
    )
    await state.set_state(field)
    if field == CardForm.name:
        prompt = (
            "Введи название карты."
            if card_id
            else "Шаг 1 из 2 · Введи название карты."
        )
        entries = []
    else:
        prompt = "Введи только последние четыре цифры карты."
        if not card_id:
            prompt = "Шаг 2 из 2 · " + prompt
        entries = [
            card_button(
                "Убрать цифры" if card_id else "Пропустить",
                f"skip.{token}",
                card_id,
            )
        ]
    entries.append(
        card_button("Отмена", "open" if card_id else "list", card_id)
    )
    await render(send, prompt, keyboard(entries))


async def finish_card(message, state, user_id, data, **fields):
    card_id = data["card_id"]
    send = editor(message, data["card_screen"])
    current = await state.get_state()
    if current not in {CardForm.last4.state, CardForm.name.state} or (
        (await state.get_data()).get("card_token") != data["card_token"]
    ):
        return
    await state.clear()
    try:
        if card_id:
            card = await update_card(user_id, card_id, **fields)
            notice = "Изменения сохранены."
        else:
            card = await add_card(user_id, data["name"], fields["last4"], "")
            notice = "Карта добавлена."
    except Exception:
        if await state.get_state() is None:
            await state.set_data(data)
            await state.set_state(current)
        raise
    if card:
        await show_card(send, user_id, card, notice=notice)
    else:
        await render(
            send,
            "Карта больше недоступна.",
            keyboard([card_button("К картам", "list")]),
        )


@router_cards.message(CardForm.name, CARD_INPUT)
async def card_name(message: Message, state: FSMContext):
    name = " ".join(message.text.split())
    if not 0 < len(name) <= 64:
        await message.answer("Введи название карты длиной до 64 символов.")
        return
    data = await state.get_data()
    if data["card_id"]:
        await finish_card(
            message, state, message.from_user.id, data, name=name
        )
        return
    await card_field(
        editor(message, data["card_screen"]),
        state,
        data["card_screen"],
        CardForm.last4,
        name=name,
    )


@router_cards.message(CardForm.last4, CARD_INPUT)
async def card_last4(message: Message, state: FSMContext):
    last4 = message.text.strip()
    if not (len(last4) == 4 and last4.isascii() and last4.isdigit()):
        await message.answer("Введи ровно четыре цифры, например 1234.")
        return
    await finish_card(
        message,
        state,
        message.from_user.id,
        await state.get_data(),
        last4=last4,
    )


def rule_entries(card_id, currency):
    return [
        card_button(label, f"rates.{currency}.{index}", card_id)
        for index, label in enumerate((*CATEGORY_NAMES, "Остальные покупки"))
    ] + [card_button("Назад", "rule", card_id)]


@router_cards.callback_query(F.data == SKIP_CALLBACK)
async def expired_skip(callback: CallbackQuery):
    await callback.answer(
        "Этот шаг уже завершён. Открой карты, чтобы продолжить.",
        show_alert=True,
    )


@router_cards.callback_query(CardAction.filter())
async def card_action(
    callback: CallbackQuery, callback_data: CardAction, state: FSMContext
):
    user_id = callback.from_user.id
    action, card_id = callback_data.action, callback_data.card_id
    message = callback.message
    send = message.edit_text
    data = await state.get_data()
    screen = message.message_id
    same_form = (
        data.get("card_screen") == screen and data.get("card_id") == card_id
    )
    step, _, token = action.partition(".")
    if step in {"skip", "confirm"} and (
        not same_form
        or token != data.get("card_token")
        or await state.get_state()
        != (CardForm.last4.state if step == "skip" else CardForm.delete.state)
    ):
        await callback.answer("Этот шаг уже завершён.", show_alert=True)
        return
    await callback.answer()
    if action == "list":
        await state.clear()
        await send_cards(message, user_id, edit=True, page=max(0, card_id))
        return
    if action == "add":
        await card_field(send, state, screen, CardForm.name)
        return
    if step == "skip":
        await finish_card(message, state, user_id, data, last4=None)
        return
    card = next(
        (card for card in await get_cards(user_id) if card.id == card_id), None
    )
    if card is None:
        await render(
            send,
            "Карта больше недоступна.",
            keyboard([card_button("К картам", "list")]),
        )
        return
    if step == "open":
        await state.clear()
        page = int(token) if token.isascii() and token.isdecimal() else 0
        await show_card(send, user_id, card, page=page)
    elif action in {"name", "last4"}:
        await card_field(
            send, state, screen, getattr(CardForm, action), card.id
        )
    elif action == "delete":
        token = token_hex(4)
        await state.set_data(
            {"card_screen": screen, "card_id": card.id, "card_token": token}
        )
        await state.set_state(CardForm.delete)
        await render(
            send,
            f"Удалить карту «{card_title(card)}»? "
            "Операции останутся в истории без привязки к карте.",
            keyboard(
                [
                    card_button("Удалить карту", f"confirm.{token}", card.id),
                    card_button("Отмена", "open", card.id),
                ]
            ),
        )
    elif step == "confirm":
        if (await state.get_data()).get("card_token") != token:
            return
        await state.clear()
        await delete_card(user_id, card.id)
        await send_cards(message, user_id, edit=True)
    elif action == "rule":
        await state.clear()
        await render(
            send,
            "Выбери валюту покупок.",
            keyboard(
                [
                    card_button(code, f"currency.{code}", card.id)
                    for code in CURRENCY_SYMBOLS
                ]
                + [card_button("Назад", "open", card.id)],
                2,
            ),
        )
    elif action.startswith("currency."):
        currency = action.split(".", 1)[1]
        if currency in CURRENCY_SYMBOLS:
            await render(
                send,
                f"{currency} · Выбери категорию.",
                keyboard(rule_entries(card.id, currency), 2),
            )
    elif action.startswith("rates."):
        _, _, parts = action.partition(".")
        currency, _, index = parts.partition(".")
        if (
            currency not in CURRENCY_SYMBOLS
            or not index.isdecimal()
            or int(index) > len(CATEGORY_NAMES)
        ):
            return
        category = (*CATEGORY_NAMES, "*")[int(index)]
        await state.set_data(
            {
                "card_screen": screen,
                "card_id": card.id,
                "currency": currency,
                "category": category,
            }
        )
        await state.set_state(CardForm.rule)
        await render(
            send,
            "Введи процент и месячный лимит через пробел. "
            "Например, «5 1000» или «5 нет». "
            "Чтобы убрать ставку, напиши «удалить».",
            keyboard(
                [
                    card_button("Назад", f"currency.{currency}", card.id),
                    card_button("Отмена", "open", card.id),
                ]
            ),
        )


@router_cards.message(CardForm.rule, CARD_INPUT)
async def card_rule(message: Message, state: FSMContext):
    data = await state.get_data()
    user_id = message.from_user.id
    card_id, currency, category = (
        data[key] for key in ("card_id", "currency", "category")
    )
    cards = await get_cards(user_id)
    card = next((item for item in cards if item.id == card_id), None)
    if card is None:
        await state.clear()
        await send_cards(message, user_id)
        return
    value = message.text.strip().casefold()
    rule = None
    if value != "удалить":
        rate, _, cap = value.partition(" ")
        try:
            rule = parse_cashback_rule(
                f"{card_id}; {currency}; {category}; {rate}; {cap.strip()}",
                cards,
            )
        except ValueError as error:
            await message.answer(str(error))
            return
    try:
        await update_cashback_rule(
            user_id, (card_id, currency, category), rule
        )
    except ValueError as error:
        await state.clear()
        await message.answer(str(error))
        return
    await state.clear()
    await show_card(
        editor(message, data["card_screen"]),
        user_id,
        card,
        notice="Условия сохранены.",
    )

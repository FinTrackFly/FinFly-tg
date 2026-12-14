"""Рекомендации: ожидание, отмена, темы, настройки и обратная связь."""

from __future__ import annotations

import asyncio
import logging
import secrets
from time import perf_counter

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.chat_action import ChatActionSender
from aiogram.utils.keyboard import InlineKeyboardBuilder

from finfly.core.texts import (
    BTN_ADVICE,
    BTN_CARDS,
    BTN_HELP,
    BTN_HISTORY,
    BTN_MORE,
    BTN_STATS,
)
from finfly.routers.user.screens import render
from finfly.services.agents.recommender import (
    AdviceResult,
    GOALS,
    current_saved_advice,
    eligible_for_advice,
    generate_advice,
)
from finfly.services.stats import (
    get_options,
    load_transactions,
    local_today,
    owned,
    positive_int,
    set_option,
    split_text,
    stable_key,
    transaction_category,
    user_timezone,
)

router_advice = Router()
logger = logging.getLogger(__name__)
pending_advice: dict[int, tuple[asyncio.Task, str]] = {}
TOTAL_TIMEOUT = 30
PREFERENCE_PAGE_SIZE = 12
BACK_TO_MORE = ("Назад", "more", "")
BACK_TO_ADVICE = ("Назад", "result", "")
# КП-3 · Главное меню и старые клавиатуры не являются ответом на /ask
# или вводом предпочтений. «Ещё» обслуживает роутер аналитики.
MENU_BUTTONS = {
    BTN_STATS,
    BTN_ADVICE,
    BTN_CARDS,
    BTN_HISTORY,
    BTN_HELP,
    BTN_MORE,
    "🧾 История",
    "📊 Сводка",
    "💡 Рекомендации",
}


class AdviceAction(CallbackData, prefix="adv"):
    owner: int
    action: str
    value: str = ""


class AdviceInput(StatesGroup):
    preference = State()
    question = State()


def keyboard(user_id, buttons, columns=2):
    builder = InlineKeyboardBuilder()
    for label, action, value in buttons:
        builder.button(
            text=label if len(label) <= 60 else label[:59] + "…",
            style="primary" if action == "refresh" else None,
            callback_data=AdviceAction(
                owner=user_id, action=action, value=str(value)
            ),
        )
    builder.adjust(columns)
    return builder.as_markup()


def result_menu(user_id, result):
    token = result.button_token
    return keyboard(
        user_id,
        [
            (
                "Почему?"
                if len(result.actions) == 1
                else f"Почему? · {index + 1}",
                "reason",
                f"{token}.{index}",
            )
            for index in range(len(result.actions))
        ]
        + [
            ("Задать вопрос", "ask", token),
            ("Обновить", "refresh", token),
            ("Настроить", "configure", ""),
        ],
        3 if len(result.actions) == 3 else 2,
    )


def advice_text(result, *, detailed=False, question=False):
    if not result.actions:
        return result.render()
    period = "Расходы за 30 дней"
    if question:
        period = "По данным твоих операций"
    elif result.goal == "subscriptions":
        period = "Повторяющиеся платежи из истории"
    elif result.goal == "cashback":
        period = "Условия карт с начала месяца"
    if detailed or question:
        return period + "\n\n" + result.render(detailed=True)
    lines = [result.title, period]
    if result.note:
        lines.append(result.note)
    for index, item in enumerate(result.actions, 1):
        lines.append(f"{index}. {item['title']}\n{item['detail']}")
    return "\n\n".join(lines)


def more_menu(user_id, token):
    buttons = [
        ("Выбрать цель", "goals", ""),
        ("Мои предпочтения", "preferences", ""),
        ("Задать вопрос", "ask", ""),
    ]
    if token:
        buttons += [
            ("Кратко", "short", token),
            ("Подробнее", "long", token),
            ("Полезно 👍", "up", token),
            ("Не полезно 👎", "down", token),
        ]
    return keyboard(user_id, buttons + [BACK_TO_ADVICE])


async def send_text(message, text, reply_markup=None):
    parts = split_text(text)
    for index, part in enumerate(parts):
        await message.answer(
            part,
            parse_mode=None,
            reply_markup=reply_markup if index == len(parts) - 1 else None,
        )


async def produce_advice(
    message,
    user_id,
    token,
    *,
    force=False,
    question="",
    refresh=False,
):
    started = perf_counter()
    outcome = "error"
    progress = None
    try:
        options = await get_options(user_id)
        if not options.get("advice_notice"):
            await send_text(
                message,
                "Для советов FinFly может передать в GigaChat вопрос, твои"
                " пожелания и расчётные факты о расходах.",
            )
            await set_option(user_id, "advice_notice", True)
        # При обновлении оставляем прежний экран до получения результата.
        if not refresh:
            progress = await message.answer(
                "Готовлю рекомендации…",
                parse_mode=None,
                reply_markup=keyboard(
                    user_id, [("Отменить", "cancel", token)], 1
                ),
            )
        async with ChatActionSender.typing(
            bot=message.bot, chat_id=message.chat.id
        ):
            result = await asyncio.wait_for(
                generate_advice(user_id, force=force, question=question),
                timeout=TOTAL_TIMEOUT,
            )
        send = message.edit_text if refresh else progress.edit_text
        if result is None:
            await render(
                send,
                "За последние 30 дней нет расходов с заполненными данными. "
                "Добавь покупку или уточни данные в «Операциях».",
                keyboard(
                    user_id,
                    [
                        ("Обновить", "retry", ""),
                        ("Настроить", "configure", ""),
                    ],
                ),
            )
            outcome = "empty"
            return
        text = advice_text(
            result,
            detailed=options.get("advice_detail") == "long",
            question=bool(question),
        )
        if question:
            # Ответ уже содержит основание. Он не меняет последний совет.
            markup = keyboard(
                user_id, [("Ещё вопрос", "ask", ""), BACK_TO_ADVICE]
            )
        else:
            markup = result_menu(user_id, result)
        parts = split_text(text)
        for index, part in enumerate(parts):
            await render(
                send if index == 0 else message.answer,
                part,
                markup if index == len(parts) - 1 else None,
            )
        outcome = "cache" if result.cached else "generated"
    except asyncio.CancelledError:
        outcome = "cancelled"
        if progress is not None:
            await render(
                progress.edit_text, "Подготовка рекомендации отменена."
            )
        elif refresh:
            await send_text(message, "Обновление отменено.")
        raise
    except Exception as error:
        # Не журналируем вопросы, содержимое чеков или текст ответа провайдера.
        logger.info("advice code=%s", type(error).__name__)
        text = (
            "Время ожидания истекло."
            if isinstance(error, TimeoutError)
            else "Не удалось получить советы."
        )
        await render(
            progress.edit_text if progress else message.answer,
            text + " Попробуй ещё раз.",
            keyboard(user_id, [("Повторить", "retry", "")]),
        )
    finally:
        logger.info(
            "advice outcome=%s elapsed_ms=%.0f",
            outcome,
            (perf_counter() - started) * 1000,
        )


async def run_advice(
    message, user_id, *, force=False, question="", state=None, refresh=False
):
    active = pending_advice.get(user_id)
    if active is not None and not active[0].done():
        if refresh:
            return False
        await send_text(
            message,
            "Рекомендация уже готовится. Дождись ответа или отмени запрос."
            " Если отправлял вопрос, повтори его после завершения.",
            keyboard(user_id, [("Отменить", "cancel", active[1])], 1),
        )
        return False
    token = secrets.token_hex(4)
    task = asyncio.create_task(
        produce_advice(
            message,
            user_id,
            token,
            force=force,
            question=question,
            refresh=refresh,
        )
    )
    # До первого await запрос уже зарегистрирован, второй не запустится.
    pending_advice[user_id] = (task, token)
    try:
        if state is not None:
            await state.clear()
        await task
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if asyncio.current_task().cancelling():
            raise
    finally:
        if pending_advice.get(user_id, (None,))[0] is task:
            pending_advice.pop(user_id, None)
    return True


@router_advice.message(Command("advice"))
@router_advice.message(F.text.in_({BTN_ADVICE, "💡 Рекомендации"}))
async def cmd_advice(message: Message, state: FSMContext):
    await state.clear()
    await run_advice(message, message.from_user.id)


@router_advice.message(Command("cancel_advice"))
async def cancel_advice(message: Message):
    active = pending_advice.get(message.from_user.id)
    if active and not active[0].done():
        active[0].cancel()
    else:
        await send_text(message, "Сейчас нет запроса, который нужно отменить.")


async def preference_categories(user_id, options):
    # Один и тот же список при показе и обработке кнопки. Старую защиту
    # можно снять, даже если последнюю операцию этой категории удалили.
    today = local_today(user_timezone(options.get("timezone", "+00:00")))
    rows = owned(await load_transactions(user_id), user_id)
    return {
        transaction_category(row)
        for row in rows
        if eligible_for_advice(row, today)
    } | set(options.get("protected_categories", []))


async def show_preferences(message, user_id, page=0):
    options = await get_options(user_id)
    protected = set(options.get("protected_categories", []))
    text = "Пожелания: " + (options.get("preferences") or "не заданы")
    text += "\nНе предлагать экономить на: " + (
        ", ".join(sorted(protected)) or "не выбрано"
    )
    text += (
        "\nНажми категорию, чтобы включить или убрать защиту. Важные подписки"
        " отмечаются в /subscriptions."
    )
    categories = sorted(await preference_categories(user_id, options))
    pages = max(
        1, (len(categories) + PREFERENCE_PAGE_SIZE - 1) // PREFERENCE_PAGE_SIZE
    )
    page = min(positive_int(page, "Неверный номер страницы."), pages - 1)
    buttons = [
        ("Изменить пожелания", "editprefs", ""),
        ("Очистить пожелания", "clearprefs", ""),
    ]
    buttons += [
        (
            ("✓ " if category in protected else "") + category,
            "protect",
            stable_key(category),
        )
        for category in categories[
            page * PREFERENCE_PAGE_SIZE : (page + 1) * PREFERENCE_PAGE_SIZE
        ]
    ]
    if page:
        buttons.append(("← Ранее", "prefpage", page - 1))
    if page + 1 < pages:
        buttons.append(("Далее →", "prefpage", page + 1))
    buttons.append(BACK_TO_MORE)
    await send_text(
        message,
        text + f"\nКатегории · страница {page + 1}/{pages}",
        keyboard(user_id, buttons),
    )


@router_advice.callback_query(AdviceAction.filter())
async def advice_action(
    callback: CallbackQuery, callback_data: AdviceAction, state: FSMContext
):
    if callback_data.owner != callback.from_user.id:
        await callback.answer(
            "Эта кнопка принадлежит другому пользователю.", show_alert=True
        )
        return
    action = callback_data.action
    if action == "refresh":
        active = pending_advice.get(callback.from_user.id)
        await callback.answer(
            "Уже обновляю…" if active and not active[0].done() else "Обновляю…"
        )
    else:
        await callback.answer()
    if not isinstance(callback.message, Message):
        return
    user_id, action, value = (
        callback.from_user.id,
        callback_data.action,
        callback_data.value,
    )
    message = callback.message
    if action == "cancel":
        active = pending_advice.get(user_id)
        if active and active[1] == value and not active[0].done():
            active[0].cancel()
        else:
            await send_text(message, "Этот запрос уже завершён.")
        return
    await state.clear()
    if action == "refresh":
        await run_advice(message, user_id, force=True, refresh=True)
        return
    if action in {"retry", "result"}:
        await run_advice(message, user_id, force=action == "retry")
        return
    if action in {"configure", "more"}:
        # Старые adv:…:more остаются доступны. Никаких ссылок на
        # неактуальные оценки и объяснения в новых настройках.
        options = await get_options(user_id)
        saved = AdviceResult.from_saved(options.get("last_advice"))
        current = (
            await current_saved_advice(user_id, saved.button_token)
            if saved
            else None
        )
        await send_text(
            message,
            "Настройки советов",
            more_menu(user_id, current.button_token if current else ""),
        )
    elif action == "goals":
        await send_text(
            message,
            "Что разобрать?",
            keyboard(
                user_id,
                [(label, "goal", key) for key, label in GOALS.items()]
                + [BACK_TO_MORE],
                1,
            ),
        )
    elif action == "goal":
        if value not in GOALS:
            return
        options = await get_options(user_id)
        if value != options.get("goal", "general"):
            await set_option(user_id, "goal", value)
            await set_option(user_id, "last_advice", None)
        await run_advice(message, user_id)
    elif action in {"preferences", "prefpage"}:
        try:
            await show_preferences(
                message, user_id, value if action == "prefpage" else 0
            )
        except ValueError as error:
            await send_text(message, str(error))
    elif action == "protect":
        options = await get_options(user_id)
        categories = {
            stable_key(category): category
            for category in await preference_categories(user_id, options)
        }
        if value not in categories:
            await send_text(
                message,
                "Категория больше не найдена.",
                keyboard(user_id, [("Назад", "preferences", "")], 1),
            )
            return
        protected = set(options.get("protected_categories", []))
        category = categories[value]
        if category in protected:
            protected.remove(category)
        else:
            protected.add(category)
        await set_option(user_id, "protected_categories", sorted(protected))
        await set_option(user_id, "last_advice", None)
        await show_preferences(message, user_id)
    elif action == "editprefs":
        await state.set_state(AdviceInput.preference)
        await send_text(
            message,
            "Напиши пожелания к советам (до 1000 символов). Для строгого"
            " запрета экономить на категории используй её кнопку. Отмена:"
            " /analysis_cancel",
            keyboard(user_id, [("Назад", "preferences", "")], 1),
        )
    elif action == "clearprefs":
        await set_option(user_id, "preferences", "")
        await set_option(user_id, "last_advice", None)
        await show_preferences(message, user_id)
    elif action == "ask":
        await state.set_state(AdviceInput.question)
        await send_text(
            message,
            "Задай вопрос о расходах за последние 30 дней. Например, «Что"
            " изменилось в расходах на продукты?»",
            keyboard(user_id, [("Отмена", "result", "")], 1),
        )
    elif action in {"reason", "short", "long", "why", "up", "down"}:
        # КП-3 · Обе версии «Почему?» сверяются с актуальными операциями.
        # Старый снимок из advice:<id> не подтверждает текущие суммы.
        token, _, index = (
            value.partition(".") if action == "reason" else (value, "", "")
        )
        result = await current_saved_advice(user_id, token)
        if result is None or (
            action == "reason"
            and index not in {str(i) for i in range(len(result.actions))}
        ):
            await send_text(
                message,
                "Этот совет устарел. Открой /advice или обнови рекомендации.",
                keyboard(user_id, [("Обновить", "retry", "")], 1),
            )
            return
        if action in {"short", "long"}:
            await set_option(user_id, "advice_detail", action)
            await send_text(
                message,
                advice_text(result, detailed=action == "long"),
                result_menu(user_id, result),
            )
        elif action in {"why", "reason"}:
            if action == "reason":
                item = result.actions[int(index)]
                text = item["title"] + "\n" + item["evidence"]
            else:
                text = result.explanation()
            await send_text(
                message,
                text,
                keyboard(user_id, [BACK_TO_ADVICE], 1),
            )
        elif action in {"up", "down"}:
            await set_option(
                user_id,
                "feedback:last",
                {
                    "fingerprint": result.fingerprint,
                    "token": value,
                    "rating": action,
                },
            )
            await send_text(
                message,
                "Оценка сохранена. Спасибо!",
                keyboard(user_id, [BACK_TO_MORE], 1),
            )


@router_advice.message(Command("preferences"))
async def preference_command(
    message: Message, command: CommandObject, state: FSMContext
):
    await state.clear()
    if command.args:
        if len(command.args) > 1000:
            await send_text(message, "Сократи пожелания до 1000 символов.")
            return
        await set_option(
            message.from_user.id, "preferences", command.args.strip()
        )
        await set_option(message.from_user.id, "last_advice", None)
    await show_preferences(message, message.from_user.id)


@router_advice.message(
    AdviceInput.preference,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(MENU_BUTTONS),
)
async def preference_input(message: Message, state: FSMContext):
    if not message.text.strip():
        await send_text(message, "Напиши пожелания или нажми «Назад».")
        return
    if len(message.text.strip()) > 1000:
        await send_text(message, "Сократи пожелания до 1000 символов.")
        return
    await set_option(message.from_user.id, "preferences", message.text.strip())
    await set_option(message.from_user.id, "last_advice", None)
    await state.clear()
    await show_preferences(message, message.from_user.id)


@router_advice.message(Command("ask"))
async def ask_command(
    message: Message, command: CommandObject, state: FSMContext
):
    if not command.args:
        await state.set_state(AdviceInput.question)
        await send_text(
            message,
            "Напиши вопрос о своих расходах. Отмена: /analysis_cancel",
            keyboard(message.from_user.id, [BACK_TO_MORE], 1),
        )
        return
    if len(command.args) > 1000:
        await send_text(message, "Вопрос должен содержать до 1000 символов.")
        return
    await run_advice(
        message,
        message.from_user.id,
        force=True,
        question=command.args,
        state=state,
    )


@router_advice.message(
    AdviceInput.question,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(MENU_BUTTONS),
)
async def question_input(message: Message, state: FSMContext):
    if not message.text.strip():
        await send_text(message, "Введи вопрос или отмени ввод.")
        return
    if len(message.text) > 1000:
        await send_text(message, "Сократи вопрос до 1000 символов.")
        return
    await run_advice(
        message,
        message.from_user.id,
        force=True,
        question=message.text,
        state=state,
    )

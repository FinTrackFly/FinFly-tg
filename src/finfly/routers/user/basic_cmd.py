from secrets import token_hex

from aiogram import F, Router
from aiogram.filters.callback_data import CallbackData
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from finfly.core.keyboards import (
    AnalysisAction,
    HistoryAction,
    ManualAction,
    main_menu_kb,
)
from finfly.core.state import OPERATION_FORM_PENDING
from finfly.core.texts import (
    BTN_HELP,
    CANCEL_TEXT,
    HELP_TEXT,
    NOTHING_TO_CANCEL,
    START_TEXT,
)
from finfly.services.stats import clear_option
from finfly.routers.user.screens import render

router_basic_cmd = Router()


class DeleteData(CallbackData, prefix="erase"):
    owner: int
    token: str
    confirm: bool


@router_basic_cmd.message(Command("delete_data"))
async def ask_delete_data(
    message: Message,
    state: FSMContext,
    *,
    user_id=None,
    edit=False,
):
    user_id = message.from_user.id if user_id is None else user_id
    token = token_hex(8)
    await state.update_data(erase_token=token, erase_from_settings=edit)
    keyboard = InlineKeyboardBuilder()
    for label, confirm in (("Удалить мои данные", True), ("Отмена", False)):
        keyboard.button(
            text=label,
            style="danger" if confirm else None,
            callback_data=DeleteData(
                owner=user_id, token=token, confirm=confirm
            ),
        )
    await render(
        message.edit_text if edit else message.answer,
        "Удалить из FinFly все твои операции, карты, память категорий, "
        "настройки и сохранённые советы? Восстановление в боте невозможно. "
        "Сообщения в Telegram и скачанные файлы останутся у тебя.",
        keyboard.adjust(1).as_markup(),
    )


@router_basic_cmd.callback_query(DeleteData.filter())
async def confirm_delete_data(
    callback: CallbackQuery,
    callback_data: DeleteData,
    state: FSMContext,
    user_updates,
):
    user_id = callback.from_user.id
    data = await state.get_data()
    if (
        callback_data.owner != user_id
        or data.get("erase_token") != callback_data.token
    ):
        await callback.answer("Подтверждение недоступно.", show_alert=True)
        return
    if not callback_data.confirm:
        await state.update_data(erase_token=None)
        await callback.answer()
        markup = None
        if data.get("erase_from_settings"):
            builder = InlineKeyboardBuilder()
            builder.button(
                text="К настройкам",
                callback_data=AnalysisAction(owner=user_id, action="settings"),
            )
            markup = builder.as_markup()
        await render(callback.message.edit_text, "Удаление отменено.", markup)
        return
    await callback.answer()
    await user_updates.erase(user_id, state)
    await callback.message.edit_text("Твои данные удалены из FinFly.")


@router_basic_cmd.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await clear_option(message.from_user.id, OPERATION_FORM_PENDING)
    await message.answer(START_TEXT, reply_markup=main_menu_kb())
    builder = InlineKeyboardBuilder()
    builder.button(
        text="Добавить вручную",
        callback_data=ManualAction(owner=message.from_user.id, action="new"),
    )
    await message.answer(
        "Для ручного ввода подойдёт «Кофе 350 ₽ сегодня».",
        reply_markup=builder.as_markup(),
    )


@router_basic_cmd.message(Command("help"))
@router_basic_cmd.message(F.text == BTN_HELP)
async def get_help(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        HELP_TEXT,
        reply_markup=main_menu_kb(),
        disable_web_page_preview=True,
    )
    await message.answer(
        "Куда перейти?", reply_markup=help_keyboard(message.from_user.id)
    )


def help_keyboard(user_id, *, from_more=False):
    builder = InlineKeyboardBuilder()
    builder.button(
        text="Операции",
        callback_data=HistoryAction(owner=user_id, view="all", page=0),
    )
    builder.button(
        text="Ручной ввод",
        callback_data=ManualAction(owner=user_id, action="new"),
    )
    builder.button(
        text="Аналитика",
        callback_data=AnalysisAction(owner=user_id, action="summary"),
    )
    if from_more:
        builder.button(
            text="← Ещё",
            callback_data=AnalysisAction(owner=user_id, action="more"),
        )
    return builder.adjust(2).as_markup()


@router_basic_cmd.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    data = await state.get_data()
    if data.get("screen") and ("draft" in data or "tx_id" in data):
        from finfly.routers.user.receipts import cancel_operation

        await cancel_operation(message, state, data)
        return
    if await state.get_state() is None:
        await clear_option(message.from_user.id, OPERATION_FORM_PENDING)
        await message.answer(NOTHING_TO_CANCEL, reply_markup=main_menu_kb())
        return
    await state.clear()
    await message.answer(CANCEL_TEXT, reply_markup=main_menu_kb())

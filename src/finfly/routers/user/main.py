import asyncio
import logging
from collections import defaultdict

from aiogram import BaseMiddleware, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.types import CallbackQuery, Message

from finfly.core.state import OPERATION_FORM_PENDING, OperationForm
from finfly.db.requests import erase_user_data
from finfly.routers.user.advice import router_advice
from finfly.routers.user.basic_cmd import router_basic_cmd
from finfly.routers.user.cards import router_cards
from finfly.routers.user.receipts import router_receipts
from finfly.routers.user.stats import router_stats
from finfly.services.receipts import ReceiptJobs
from finfly.services.stats import clear_option, clear_throttle

logger = logging.getLogger(__name__)


class PrivateUserUpdates(BaseMiddleware):
    def __init__(self):
        self.jobs = ReceiptJobs()
        self.active = defaultdict(set)
        self.deleting = set()

    async def erase(self, user_id, state):
        self.deleting.add(user_id)
        try:
            current = asyncio.current_task()
            others = self.active[user_id] - {current}
            for task in others:
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)
            await self.jobs.cancel_user(user_id)
            await erase_user_data(user_id)
            await state.clear()
            clear_throttle(user_id)
        finally:
            self.deleting.remove(user_id)

    async def __call__(self, handler, event, data):
        callback = isinstance(event, CallbackQuery)
        message = event.message if callback else event
        if not isinstance(message, Message):
            if callback:
                await event.answer(
                    "Сообщение больше недоступно.", show_alert=True
                )
            return None
        if message.chat.type != ChatType.PRIVATE or not event.from_user:
            if callback:
                await event.answer("Доступно в личном чате с FinFly.")
            return None

        user_id = event.from_user.id
        if user_id in self.deleting:
            if callback:
                await event.answer("Удаление данных выполняется.")
            return None
        task = asyncio.current_task()
        active = self.active[user_id]
        active.add(task)
        data["receipt_jobs"] = self.jobs
        data["user_updates"] = self
        state = data["state"]
        before = data.get("raw_state") in OperationForm
        try:
            return await handler(event, data)
        except Exception as error:
            # Исключения внешних API иногда содержат тело запроса или URL.
            logger.warning(
                "user_update outcome=error update=%s code=%s",
                type(event).__name__,
                type(error).__name__,
            )
            try:
                await message.answer(
                    "Не удалось обновить экран. "
                    "Открой нужный раздел в меню и проверь результат.",
                    parse_mode=None,
                )
            except Exception:
                logger.info("user_update outcome=error_notice_failed")
            if callback:
                try:
                    await event.answer()
                except Exception:
                    pass
        finally:
            try:
                if user_id not in self.deleting:
                    after = await state.get_state() in OperationForm
                    if before and not after:
                        await clear_option(user_id, OPERATION_FORM_PENDING)
            except Exception as error:
                logger.warning(
                    "operation_form outcome=error code=%s",
                    type(error).__name__,
                )
            finally:
                active.remove(task)
                if not active:
                    self.active.pop(user_id, None)


def register_user_handlers(dp: Dispatcher) -> None:
    """Регистрирует пользовательские обработчики за общей проверкой чата."""
    user = Router(name="private_user")
    private = PrivateUserUpdates()
    user.message.outer_middleware(private)
    user.callback_query.outer_middleware(private)
    # router_receipts последний: он принимает любой текст как операцию.
    user.include_routers(
        router_basic_cmd,
        router_stats,
        router_advice,
        router_cards,
        router_receipts,
    )
    fallback = Router(name="user_fallback")

    @fallback.callback_query()
    async def expired_button(callback: CallbackQuery):
        await callback.answer(
            "Кнопка больше недоступна. Открой раздел в меню.", show_alert=True
        )

    @fallback.message(F.text.startswith("/"))
    async def unknown_command(message: Message):
        await message.answer(
            "Команда не найдена. Открой /help или выбери раздел в меню."
        )

    user.include_router(fallback)
    dp.include_router(user)

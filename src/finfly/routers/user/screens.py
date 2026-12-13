from functools import partial

from aiogram.exceptions import TelegramBadRequest


async def render(send, text, markup=None, *, parse_mode=None):
    try:
        return await send(text, parse_mode=parse_mode, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in error.message:
            raise


def editor(message, screen_id):
    return partial(
        message.bot.edit_message_text,
        chat_id=message.chat.id,
        message_id=screen_id,
    )


async def render_rich(send, rich_message, text, markup):
    try:
        return await send(rich_message=rich_message, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" in error.message:
            return None
    return await render(send, text, markup)

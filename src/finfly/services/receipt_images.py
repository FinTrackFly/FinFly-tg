import asyncio
from contextlib import aclosing
from io import BytesIO

from PIL import Image, UnidentifiedImageError

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 12_000_000
FORMATS = {"JPEG", "PNG"}


class InvalidReceiptImageError(ValueError):
    pass


def check_size(size):
    if size is not None and size > MAX_IMAGE_BYTES:
        raise InvalidReceiptImageError("Изображение больше 8 МиБ.")


def decode_image(data):
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format not in FORMATS or getattr(
                image, "is_animated", False
            ):
                raise InvalidReceiptImageError(
                    "Поддерживаются обычные JPEG и PNG."
                )
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise InvalidReceiptImageError(
                    "Изображение больше 12 мегапикселей."
                )
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except Image.DecompressionBombError:
        raise InvalidReceiptImageError(
            "Изображение больше 12 мегапикселей."
        ) from None
    except UnidentifiedImageError:
        raise InvalidReceiptImageError(
            "Ожидается читаемое изображение JPEG или PNG."
        ) from None
    except (OSError, SyntaxError, EOFError, ValueError) as error:
        if isinstance(error, InvalidReceiptImageError):
            raise
        raise InvalidReceiptImageError("Изображение повреждено.") from None


async def download_image(bot, media):
    check_size(media.file_size)
    remote = await bot.get_file(media.file_id)
    check_size(remote.file_size)
    if not remote.file_path:
        raise InvalidReceiptImageError("Telegram не предоставил файл.")

    data = bytearray()
    url = bot.session.api.file_url(bot.token, remote.file_path)
    async with aclosing(bot.session.stream_content(url=url)) as stream:
        async for chunk in stream:
            check_size(len(data) + len(chunk))
            data.extend(chunk)
    image = bytes(data)
    await asyncio.to_thread(decode_image, image)
    return image

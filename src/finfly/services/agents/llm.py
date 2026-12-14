import asyncio
import logging
from time import perf_counter

from gigachat.exceptions import RateLimitError
from langchain_core.runnables import Runnable
from langchain_gigachat import GigaChat

from finfly.core.config import (
    GIGACHAT_CREDENTIALS,
    GIGACHAT_MAX_CONCURRENCY,
    GIGACHAT_MODEL,
    GIGACHAT_SCOPE,
    GIGACHAT_TIMEOUT,
    GIGACHAT_VERIFY_SSL,
)

logger = logging.getLogger(__name__)

# Повторы при превышении лимита (429): паузы 2, 4, 8 секунд
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_DELAY = 2.0

# Общий клиент GigaChat для всех агентов
llm = GigaChat(
    credentials=GIGACHAT_CREDENTIALS,
    scope=GIGACHAT_SCOPE,
    model=GIGACHAT_MODEL,
    verify_ssl_certs=GIGACHAT_VERIFY_SSL,
    profanity_check=False,
    temperature=0.1,
    timeout=GIGACHAT_TIMEOUT,
    # Повторы SDK отключены: он повторяет и таймауты, из-за чего
    # пользователь ждёт ответа минутами. Повторяем только 429 — в ask().
    max_retries=0,
)

# Ограничивает число одновременных запросов к GigaChat на весь бот
llm_semaphore = asyncio.Semaphore(GIGACHAT_MAX_CONCURRENCY)

# Платный тариф: независимых агентов можно запускать параллельно
PARALLEL = GIGACHAT_MAX_CONCURRENCY > 1


async def model_call(action, call, *args):
    queued = perf_counter()
    async with llm_semaphore:
        started = perf_counter()
        outcome = "ok"
        try:
            return await call(*args)
        except BaseException as error:
            outcome = type(error).__name__
            raise
        finally:
            logger.info(
                "model action=%s outcome=%s wait_ms=%.0f request_ms=%.0f",
                action,
                outcome,
                (started - queued) * 1000,
                (perf_counter() - started) * 1000,
            )


async def ask(runnable: Runnable, messages: list):
    """Запрос к GigaChat с учётом лимита потоков и повтором при 429."""
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        try:
            return await model_call("invoke", runnable.ainvoke, messages)
        except RateLimitError:
            if attempt == RATE_LIMIT_RETRIES:
                raise
            delay = RATE_LIMIT_DELAY * 2**attempt
            logger.warning("GigaChat: лимит запросов, повтор через %gs", delay)
            await asyncio.sleep(delay)
    return None


async def upload_image(image: bytes) -> str:
    """Загружает изображение в GigaChat и возвращает id файла."""
    is_png = image.startswith(b"\x89PNG\r\n\x1a\n")
    filename = "receipt.png" if is_png else "receipt.jpg"
    uploaded = await model_call("upload", llm.aupload_file, (filename, image))
    return uploaded.id_

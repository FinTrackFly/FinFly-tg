import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from time import perf_counter
from uuid import uuid4

import httpx

from finfly.core.constants import DEFAULT_CATEGORY
from finfly.core.operations import (
    OperationType,
    TYPE_LABELS,
    missing_fields,
    normalize_currency,
    operation_category,
)
from finfly.core.texts import NO_MERCHANT
from finfly.db.models import Transaction
from finfly.db.requests import (
    add_transaction,
    get_cards,
    get_source_transaction,
    get_transactions_since,
)
from finfly.services.agents.graph import (
    receipt_graph,
    verified_amount,
)

logger = logging.getLogger(__name__)
RECEIPT_DEADLINE = 28


@dataclass(frozen=True)
class ReceiptSource:
    chat_id: int
    message_id: int
    file_unique_id: str | None = None

    def fields(self):
        return {
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "file_unique_id": self.file_unique_id,
        }


class ReceiptJobs:
    """Общая загрузка, модель и запись для параллельных доставок."""

    def __init__(self):
        self.active = {}
        self.notice_locks = defaultdict(asyncio.Lock)

    async def run(self, user_id, source, work):
        keys = [(user_id, "message", source.chat_id, source.message_id)]
        if source.file_unique_id:
            keys.append((user_id, "file", source.file_unique_id))
        task = next(
            (self.active[key] for key in keys if key in self.active), None
        )
        if task is None:
            task = asyncio.create_task(work())
            task.add_done_callback(self.finish)
        for key in keys:
            self.active.setdefault(key, task)
        started = perf_counter()
        try:
            return await asyncio.shield(task)
        finally:
            logger.info(
                "receipt stage=delivery_wait elapsed_ms=%.0f",
                (perf_counter() - started) * 1000,
            )

    def finish(self, task):
        user_ids = set()
        for key, active in list(self.active.items()):
            if active is task:
                del self.active[key]
                user_ids.add(key[0])
        for user_id in user_ids:
            if not any(key[0] == user_id for key in self.active):
                self.notice_locks.pop(user_id, None)
        if not task.cancelled():
            task.exception()

    async def cancel_user(self, user_id):
        tasks = {
            task for key, task in self.active.items() if key[0] == user_id
        }
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def notify(self, user_id, send):
        from finfly.services.stats import get_options, set_option

        notice = "recognition_notice"
        async with self.notice_locks[user_id]:
            if not (await get_options(user_id, snapshot=notice)).get(notice):
                await send(
                    "Для распознавания FinFly передаёт изображение или "
                    "текст операции в GigaChat. Для ввода без "
                    "распознавания используй /manual."
                )
                await set_option(user_id, notice, True)


async def timed(stage, work):
    started = perf_counter()
    outcome = "ok"
    try:
        return await work
    except BaseException as error:
        outcome = type(error).__name__
        raise
    finally:
        logger.info(
            "receipt stage=%s outcome=%s elapsed_ms=%.0f",
            stage,
            outcome,
            (perf_counter() - started) * 1000,
        )


async def find_card_id(user_id: int, last4: str) -> int | None:
    if last4:
        matches = [
            card.id for card in await get_cards(user_id) if card.last4 == last4
        ]
        if len(matches) == 1:
            return matches[0]
    return None


async def refund_category(user_id, merchant, amount, currency, day):
    from finfly.core.utils import normalize_merchant

    key = normalize_merchant(merchant)
    if not (key and amount and currency and day):
        return None
    matches = {
        tx.category
        for tx in await get_transactions_since(user_id)
        if tx.kind == OperationType.EXPENSE
        and tx.currency == currency
        and tx.amount_minor == amount
        and tx.purchase_date
        and tx.purchase_date <= day
        and normalize_merchant(tx.merchant) == key
        and tx.category
    }
    return next(iter(matches)) if len(matches) == 1 else None


async def save_parsed(user_id, state, source, started):
    receipt = state.get("receipt")
    if receipt is None or not receipt.is_receipt:
        return None
    errors = state.get("errors", ())
    kind = OperationType(receipt.kind) if receipt.kind else None
    amount = None if "total" in errors else verified_amount(receipt)
    currency = (
        None if "currency" in errors else normalize_currency(receipt.currency)
    )
    day = state.get("checked_date")
    merchant = (receipt.merchant.strip() or NO_MERCHANT)[:128]
    category = None
    if kind == OperationType.REFUND:
        category = operation_category(kind, receipt.category)
        if category is None:
            category = await refund_category(
                user_id, merchant, amount, currency, day
            )
    elif kind is not None:
        category = operation_category(
            kind, state.get("category") or DEFAULT_CATEGORY
        )

    card_id = await find_card_id(user_id, receipt.card_last4)
    if asyncio.current_task().cancelling():
        raise asyncio.CancelledError
    return await timed(
        "write",
        add_transaction(
            user_id=user_id,
            card_id=card_id,
            merchant=merchant,
            amount_minor=amount,
            currency=currency,
            kind=kind,
            purchase_date=day,
            category=category,
            description=state.get("description")
            or (f"{TYPE_LABELS[kind]} · {merchant}" if kind else merchant),
            items=[item.model_dump() for item in receipt.items],
            processing_time=perf_counter() - started,
            **source,
        ),
    )


async def process_receipt(
    user_id: int,
    image: bytes | None = None,
    text: str = "",
    *,
    source: ReceiptSource | None = None,
    started: float | None = None,
) -> Transaction | None:
    started = perf_counter() if started is None else started
    source_fields = source.fields() if source else {}
    trace_id = uuid4().hex
    outcome = "error"
    try:
        async with asyncio.timeout(
            RECEIPT_DEADLINE - (perf_counter() - started)
        ):
            saved = await get_source_transaction(user_id, **source_fields)
            if saved is not None:
                outcome = "duplicate"
                return saved
            state = await timed(
                "model_pipeline",
                receipt_graph.ainvoke(
                    {
                        "user_id": user_id,
                        "image": image,
                        "raw_text": text,
                        "trace_id": trace_id,
                        "deadline": started + RECEIPT_DEADLINE,
                    }
                ),
            )
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            if perf_counter() >= started + RECEIPT_DEADLINE:
                raise TimeoutError
            tx = await save_parsed(user_id, state, source_fields, started)
            outcome = (
                "unrecognized"
                if tx is None
                else "clarify"
                if needs_input(tx)
                else "saved"
            )
            return tx
    except (TimeoutError, httpx.TimeoutException):
        outcome = "timeout"
        raise TimeoutError from None
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    finally:
        logger.info(
            "receipt id=%s action=finish outcome=%s elapsed_ms=%.0f",
            trace_id,
            outcome,
            (perf_counter() - started) * 1000,
        )


def needs_input(tx):
    return tx is None or bool(missing_fields(tx))

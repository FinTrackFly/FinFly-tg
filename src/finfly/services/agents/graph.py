import asyncio
import logging
from time import perf_counter

from langgraph.graph import END, START, StateGraph

from finfly.core.operations import (
    OperationType,
    explicit_date,
    input_date,
    normalize_currency,
    to_minor,
)
from finfly.services.agents.categorizer import categorize_agent
from finfly.services.agents.describer import describer_agent
from finfly.services.agents.llm import PARALLEL
from finfly.services.agents.ocr import ocr_agent
from finfly.services.agents.parser import parser_agent
from finfly.services.agents.schemas import ReceiptState

logger = logging.getLogger(__name__)
MAX_RETRIES = 2


def verified_date(value, raw):
    try:
        proposed = input_date(value)
    except ValueError:
        return None
    return proposed if explicit_date(raw) == proposed else None


def receipt_date(state):
    raw = state.get("raw_text", "")
    if state.get("action") == "date":
        focus = state.get("focused_text", "")
        if explicit_date(focus) is not None:
            raw = focus
    return verified_date(state["receipt"].date, raw)


def verified_amount(receipt):
    total = to_minor(receipt.total)
    if (
        receipt.items
        and receipt.items_complete
        and receipt.discounts_accounted
        and receipt.comparable_item_total
    ):
        items_total = sum(
            to_minor(item.price, allow_zero=True) for item in receipt.items
        )
        if total != items_total:
            raise ValueError("item_total_mismatch")
    return total


async def validate(state: ReceiptState) -> ReceiptState:
    started = perf_counter()
    receipt = state.get("receipt")
    retries = state.get("retries", 0)
    errors = []
    day = None
    action = "save"
    if receipt is None or not receipt.is_receipt:
        errors.append("unrecognized")
    else:
        if not receipt.kind:
            errors.append("kind")
        day = receipt_date(state)
        if day is None:
            errors.append("date")
        try:
            normalize_currency(receipt.currency)
        except ValueError:
            errors.append("currency")
        try:
            verified_amount(receipt)
        except ValueError:
            errors.append("total")

    if errors:
        action = "clarify"
        if state.get("image") and retries < MAX_RETRIES:
            retryable = {"date", "total", "currency", "unrecognized"}
            if retryable.intersection(errors):
                if retries == 0 and receipt and receipt.is_receipt:
                    action = (
                        "total"
                        if {"total", "currency"}.intersection(errors)
                        else "date"
                    )
                else:
                    action = "preprocess"

    logger.info(
        "receipt id=%s pass=%d code=%s action=%s outcome=%s elapsed_ms=%.0f",
        state.get("trace_id"),
        retries,
        ",".join(errors) or "ok",
        action,
        "valid" if not errors else "invalid",
        (perf_counter() - started) * 1000,
    )
    return {
        "errors": errors,
        "checked_date": day,
        "action": action,
        "retries": retries + (action in {"date", "total", "preprocess"}),
    }


def route_input(state: ReceiptState) -> str:
    return "ocr" if state.get("image") else "parser"


def route_checked(state: ReceiptState) -> str:
    if state["action"] in {"date", "total", "preprocess"}:
        return "ocr"
    receipt = state.get("receipt")
    if (
        receipt
        and receipt.is_receipt
        and receipt.kind == OperationType.EXPENSE
    ):
        return "enrich"
    return END


async def enrich(state: ReceiptState) -> ReceiptState:
    async def limited(agent, seconds):
        remaining = state.get("deadline", float("inf")) - perf_counter()
        if remaining <= 0.4:
            return {}
        try:
            async with asyncio.timeout(min(seconds, remaining - 0.4)):
                return await agent(state)
        except Exception as error:
            logger.info(
                "receipt id=%s action=%s outcome=fallback code=%s",
                state.get("trace_id"),
                agent.__name__,
                type(error).__name__,
            )
            return {}

    if PARALLEL:
        category, description = await asyncio.gather(
            limited(categorize_agent, 4), limited(describer_agent, 2)
        )
    else:
        category = await limited(categorize_agent, 4)
        description = await limited(describer_agent, 2)
    return category | description


def build_receipt_graph():
    builder = StateGraph(ReceiptState)
    builder.add_node("ocr", ocr_agent)
    builder.add_node("parser", parser_agent)
    builder.add_node("validate", validate)
    builder.add_node("enrich", enrich)
    builder.add_conditional_edges(START, route_input, ["ocr", "parser"])
    builder.add_edge("ocr", "parser")
    builder.add_edge("parser", "validate")
    builder.add_conditional_edges(
        "validate", route_checked, ["ocr", "enrich", END]
    )
    builder.add_edge("enrich", END)
    return builder.compile()


receipt_graph = build_receipt_graph()

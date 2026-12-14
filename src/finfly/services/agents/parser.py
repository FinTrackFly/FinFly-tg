import re

from langchain_core.messages import HumanMessage, SystemMessage

from finfly.core.constants import CATEGORY_NAMES, CURRENCY_SYMBOLS
from finfly.core.operations import DATE_TOKENS, OperationType, explicit_date
from finfly.services.agents.llm import ask, llm
from finfly.services.agents.prompts import PARSER_PROMPT
from finfly.services.agents.schemas import ReceiptState, ParsedReceipt

parser_llm = llm.with_structured_output(ParsedReceipt)
OWN_ACCOUNT = re.compile(
    r"между\s+(?:своими|собственными)\s+(?:счетами|картами)"
    r"|(?:на|со)\s+сво(?:й|ю|его|ей)\s+(?:сч[её]т\w*|карт\w*|вклад\w*)"
    r"|собственн\w+\s+(?:сч[её]т\w*|карт\w*)"
)
INCOMING = re.compile(r"входящ|поступлен|зачислен|перевод\s+от\b|получен")
OUTGOING = re.compile(r"исходящ|списан|отправлен|перевод\s+(?:для|кому)")


def classify(raw_text, proposed, *, photo=False):
    if not photo:
        raw = raw_text.casefold()
        header = mask_bank_metadata(raw).lstrip(" |\t\n:;,.−-")
        if re.match(r"(?:возврат|refund)\b", header):
            return OperationType.REFUND
        if BANK_PAYMENT.match(header):
            return OperationType.EXPENSE
        if re.match(
            r"(?:стипенди\w*|зарплат\w*|заработн\w+ плат\w*)\b", header
        ):
            return OperationType.INCOME
        cutoff = BANK_AMOUNT.search(header)
        if cutoff:
            header = header[: cutoff.start()]
        if OWN_ACCOUNT.search(raw) and re.match(
            r"(?:перевод|пополнен)", header
        ):
            return OperationType.OWN_TRANSFER
        if re.match(r"(?:(?:входящ\w+|исходящ\w+)\s+)?перевод\b", header):
            incoming, outgoing = INCOMING.match(header), OUTGOING.match(header)
            if bool(incoming) == bool(outgoing):
                # Разрешаем исходящий «Перевод <имя>» при явном «для/кому».
                return None
            return OperationType.INCOME if incoming else OperationType.EXPENSE
        if INCOMING.match(header):
            return OperationType.INCOME
    if proposed == OperationType.OWN_TRANSFER:
        return None
    try:
        return OperationType(proposed)
    except ValueError:
        return None


BANK_PAYMENT = re.compile(r"\b(?:покупка|оплата|списание)\b", re.I)
MONEY_CODES = {
    **{code: code for code in CURRENCY_SYMBOLS},
    **{symbol: code for code, symbol in CURRENCY_SYMBOLS.items()},
    "РУБ": "RUB",
}
CURRENCY_CODE = "|".join(re.escape(code) for code in MONEY_CODES)
MONEY_BODY = (
    rf"(?P<amount>\d+(?:[ \u00a0]\d{{3}})*(?:[.,]\d{{1,2}})?)"
    rf"\s*(?P<currency>{CURRENCY_CODE})(?!\w)"
)
RECEIPT_AMOUNT = re.compile(r"(?<![\d-])" + MONEY_BODY, re.I)
BANK_AMOUNT = re.compile(r"(?<![\d.,])[+−-]?" + MONEY_BODY, re.I)
TIME_TOKEN = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")
CARD_TAIL = re.compile(
    r"(?:[*•·]{2,}\s*|(?:карт[аеуы]|сч[её]т\w*)\s*[:№]?\s*)"
    rf"(?P<last4>\d{{4}})(?!\d|\s*(?:{CURRENCY_CODE})(?!\w))",
    re.I,
)
BALANCE_HEADER = re.compile(
    r"(?<!\w)(?:баланс|остаток|доступно)(?=\s*[:=]|\s+\d)", re.I
)
TOTAL_LINE = re.compile(
    r"^\s*(?:итого?|к\s+оплате|total|amount\s+due)\s*[:=]?\s*",
    re.I,
)
SEPARATE_DISCOUNT = re.compile(r"^\s*(?:скидка|discount)\b", re.I | re.M)


def mask_bank_metadata(raw):
    for token in (DATE_TOKENS, TIME_TOKEN, CARD_TAIL):
        raw = token.sub(lambda matched: "|" * len(matched[0]), raw)
    return raw


def printed_total(raw, *, focused=False):
    candidates = set()
    for line in raw.splitlines():
        caption = TOTAL_LINE.match(line)
        if caption or focused:
            offset = (
                caption.end() if caption else len(line) - len(line.lstrip())
            )
            found = RECEIPT_AMOUNT.match(line, offset)
            if found:
                candidates.add(
                    (found["amount"], MONEY_CODES[found["currency"].upper()])
                )
    return next(iter(candidates)) if len(candidates) == 1 else None


def parse_bank(raw):
    kind = classify(raw, "")
    if kind is None and not re.match(
        r"(?:(?:входящ\w+|исходящ\w+)\s+)?перевод\b",
        mask_bank_metadata(raw).lstrip(" |\t\n:;,.−-"),
        re.I,
    ):
        return None
    card = CARD_TAIL.search(raw)
    balance = BALANCE_HEADER.search(raw)
    operation = raw[: balance.start()] if balance else raw
    matches = list(BANK_AMOUNT.finditer(mask_bank_metadata(operation)))
    currencies = {MONEY_CODES[m["currency"].upper()] for m in matches}
    amount = matches[0] if len(matches) == 1 else None
    merchant = ""
    if amount:
        before = BANK_PAYMENT.sub(
            "", operation[: amount.start()].lstrip(), count=1
        )
        after = operation[amount.end() :]
        for location in (after, before):
            location = CARD_TAIL.sub(
                "", DATE_TOKENS.sub("", TIME_TOKEN.sub("", location))
            )
            if location.strip(" .,:;−-\n"):
                merchant = location.strip(" .,:;−-\n").split("\n", 1)[0]
                break
    day = explicit_date(raw)
    category = ""
    if kind == OperationType.REFUND:
        label = re.search(
            r"категория исходного расхода\s*:\s*([^.;\n]+)", raw, re.I
        )
        if label:
            category = next(
                (
                    item
                    for item in CATEGORY_NAMES
                    if item.casefold() == label[1].strip().casefold()
                ),
                "",
            )
    return ParsedReceipt(
        is_receipt=True,
        kind=kind or "",
        total=amount["amount"] if amount else "",
        currency=(next(iter(currencies)) if len(currencies) == 1 else ""),
        date=day.isoformat() if day else "",
        category=category,
        merchant=merchant[:128],
        card_last4=card["last4"] if card else "",
    )


async def parser_agent(state: ReceiptState) -> ReceiptState:
    raw = state.get("raw_text")
    if not raw:
        return {"receipt": None}

    photo = bool(state.get("image"))
    if not photo and (bank_receipt := parse_bank(raw)):
        return {"receipt": bank_receipt}

    focus = state.get("focused_text", "")
    parser_text = raw
    if focus:
        parser_text += f"\nПовторное чтение ({state['action']}):\n{focus}"
    receipt = await ask(
        parser_llm, [SystemMessage(PARSER_PROMPT), HumanMessage(parser_text)]
    )
    if receipt is None:
        return {"receipt": None}
    receipt.kind = classify(raw, receipt.kind, photo=photo) or ""
    if photo:
        if state.get("action") == "date" and (day := explicit_date(focus)):
            receipt.date = day.isoformat()
        focused_total = (
            printed_total(focus, focused=True)
            if state.get("action") == "total"
            else None
        )
        if total := focused_total or printed_total(raw):
            receipt.total, receipt.currency = total
        if SEPARATE_DISCOUNT.search(raw):
            receipt.discounts_accounted = False
    receipt.card_last4 = (
        receipt.card_last4
        if re.fullmatch(r"[0-9]{4}", receipt.card_last4)
        else ""
    )
    return {"receipt": receipt}

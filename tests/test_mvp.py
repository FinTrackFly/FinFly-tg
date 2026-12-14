import asyncio
from datetime import date
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage, StorageKey
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from finfly.db import engine as db_engine
from finfly.db import requests as db
from finfly.routers.user import advice, receipts as router
from finfly.services import receipts, stats
from finfly.services.agents import graph, ocr, parser, recommender
from finfly.services.agents.schemas import ParsedReceipt, ReceiptItem


def parsed(**fields):
    defaults = {
        "is_receipt": True,
        "kind": "expense",
        "merchant": "Лавка Берёза",
        "total": "100.25",
        "currency": "RUB",
        "date": "2026-10-31",
    }
    return ParsedReceipt(**(defaults | fields))


@pytest.fixture
def model(monkeypatch):
    agent = AsyncMock(side_effect=lambda *args: parsed())
    monkeypatch.setattr(parser, "ask", agent)
    monkeypatch.setattr(
        graph,
        "categorize_agent",
        AsyncMock(return_value={"category": "Продукты"}),
    )
    monkeypatch.setattr(
        graph,
        "describer_agent",
        AsyncMock(return_value={"description": "Покупка"}),
    )
    return agent


def jpeg():
    file = BytesIO()
    Image.new("RGB", (30, 60), "white").save(file, format="JPEG")
    return file.getvalue()


@pytest.mark.asyncio
async def test_photo_repeat_describer_failure_and_old_month(
    database, model, monkeypatch, caplog
):
    responses = [
        SimpleNamespace(text="Чек\n01/02/2026\nИтого 100.25 RUB"),
        SimpleNamespace(text="Дата операции 31.10.2026"),
    ]
    extract = AsyncMock(side_effect=responses)
    monkeypatch.setattr(ocr, "ask", extract)
    monkeypatch.setattr(ocr, "upload_image", AsyncMock(return_value="file"))
    monkeypatch.setattr(graph, "describer_agent", broken_describer)
    caplog.set_level("INFO", "finfly")
    tx = await receipts.process_receipt(
        1, image=jpeg(), source=receipts.ReceiptSource(1, 2, "photo")
    )
    assert tx.purchase_date == date(2026, 10, 31)
    assert tx.created_at.date() != tx.purchase_date
    assert tx.amount == Decimal("100.25")
    assert tx.description.startswith("Расход")
    assert extract.await_count == 2
    assert "action=date outcome=invalid" in caplog.text
    assert "code=ok action=save outcome=valid" in caplog.text
    assert "Итого" not in caplog.text and "100.25" not in caplog.text
    assert not await stats.load_transactions(1, start=date(2026, 11, 1))
    assert await stats.load_transactions(1, end=date(2026, 11, 1))


async def broken_describer(state):
    raise ValueError(f"Sensitive: {state['raw_text']}")


@pytest.mark.parametrize(
    ("text", "expected", "category"),
    [
        ("Зачисление стипендии", "income", "Доход"),
        ("Зарплата за октябрь", "income", "Доход"),
        ("Входящий перевод от Ивана", "income", "Доход"),
        ("Исходящий перевод для Анны", "expense", "Продукты"),
        ("Перевод между своими счетами", "own_transfer", "Свой перевод"),
        ("Перевод на карту 1234", None, None),
        ("Возврат покупки", "refund", None),
    ],
)
@pytest.mark.asyncio
async def test_bank_flow(database, model, text, expected, category):
    tx = await receipts.process_receipt(
        1, text=f"{text} 100.25 RUB 31.10.2026"
    )
    assert tx.kind == expected
    assert tx.category == category
    assert tx.amount_minor == 10025
    assert tx.is_draft == (expected is None)


@pytest.mark.asyncio
async def test_refund_edit_summary_and_advice(database, model, monkeypatch):
    def payment(*args):
        return parsed(
            date="2026-11-01"
            if "Возврат" in args[1][-1].content
            else "2026-10-31"
        )

    model.side_effect = payment
    expense = await receipts.process_receipt(
        1, text="Покупка 100.25 RUB Лавка 31.10.2026"
    )
    refund = await receipts.process_receipt(
        1, text="Возврат 100.25 RUB Лавка 01.11.2026"
    )
    await receipts.process_receipt(1, text="Зарплата 100.25 RUB 31.10.2026")
    await receipts.process_receipt(
        1, text="Перевод между своими счетами 100.25 RUB 31.10.2026"
    )
    draft = await receipts.process_receipt(1, text="Покупка")
    assert draft.purchase_date is None
    assert "Требуется уточнение" in router.format_transaction(draft, [])
    assert refund.category == expense.category
    november = await stats.load_transactions(1, start=date(2026, 11, 1))
    assert stats.build_summary(november).totals == {"RUB": Decimal("-100.25")}

    current = await stats.load_transactions(1)
    summary = stats.build_summary(current)
    assert summary.totals == {"RUB": Decimal("0")}
    assert summary.income == {"RUB": Decimal("100.25")}
    assert summary.transfers == 1
    assert len(current) == 4

    monkeypatch.setattr(recommender, "utc_now", stats.utc_now)
    monkeypatch.setattr(
        recommender, "allow_action", lambda *args, **kwargs: False
    )
    first = await recommender.generate_advice(1)
    reason = advice.result_menu(1, first).inline_keyboard[0][0]
    button = advice.AdviceAction.unpack(reason.callback_data)
    assert button.action == "reason"
    assert await db.update_transaction(2, expense.id, amount="10") is None
    other_card = await db.add_card(2, "Чужая", "1111", "")
    with pytest.raises(ValueError, match="Карта"):
        await db.update_transaction(1, expense.id, card_id=other_card.id)
    edited = await db.update_transaction(
        1,
        expense.id,
        amount="120,335",
        currency="USD",
        kind="income",
        purchase_date=date(2026, 11, 1),
    )
    assert edited.edited_fields == [
        "amount",
        "category",
        "currency",
        "kind",
        "purchase_date",
    ]
    assert edited.category == "Доход"
    assert edited.amount == Decimal("120.34")
    no_change = await db.update_transaction(
        1, expense.id, merchant=edited.merchant
    )
    assert no_change.edited_fields == edited.edited_fields
    assert (await db.get_last_transactions(1, 10))[-1].currency == "USD"
    summary = stats.build_summary(await stats.load_transactions(1))
    assert summary.income == {
        "RUB": Decimal("100.25"),
        "USD": Decimal("120.34"),
    }
    assert summary.totals == {"RUB": Decimal("-100.25")}
    second = await recommender.generate_advice(1)
    assert first.fingerprint != second.fingerprint
    assert first.button_token != second.button_token
    msg = AsyncMock(spec=router.Message)
    msg.answer = AsyncMock()
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    await advice.advice_action(
        callback,
        button,
        AsyncMock(),
    )
    # КП-3 · Старый экран после правки больше не объясняет прежние суммы.
    assert "устарел" in msg.answer.await_args.args[0]
    assert first.actions[0]["evidence"] not in msg.answer.await_args.args[0]
    assert await recommender.current_saved_advice(1, second.button_token)


@pytest.mark.asyncio
async def test_retries_bounded_and_items_require_complete_discounts(
    database, model, monkeypatch
):
    sheet = parsed(
        items=[ReceiptItem(name="Товар", price="50")],
        items_complete=True,
        discounts_accounted=True,
        comparable_item_total=True,
    )
    model.side_effect = lambda *args: sheet.model_copy()
    extract = AsyncMock(return_value=SimpleNamespace(text="31.10.2026"))
    monkeypatch.setattr(ocr, "ask", extract)
    monkeypatch.setattr(ocr, "upload_image", AsyncMock(return_value="file"))
    tx = await receipts.process_receipt(1, image=jpeg())
    assert tx.is_draft and tx.amount is None
    assert extract.await_count == 3
    sheet.discounts_accounted = False
    tx = await receipts.process_receipt(1, image=jpeg())
    assert tx.amount_minor == 10025
    assert extract.await_count == 4


@pytest.mark.asyncio
async def test_parallel_delivery_and_restart(tmp_path, model, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path / 'bot.db'}"

    async def open_db():
        engine = create_async_engine(url)
        monkeypatch.setattr(db_engine, "engine", engine)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(db_engine, "session_maker", sessions)
        monkeypatch.setattr(db, "session_maker", sessions)
        await db_engine.init_db()
        return engine

    engine = await open_db()
    source = receipts.ReceiptSource(42, 3, "unique-photo")
    same_file = receipts.ReceiptSource(72, 5, "unique-photo")

    async def submit(src, user=1):
        return await receipts.process_receipt(
            user,
            text="Покупка 100.25 RUB Лавка 31.10.2026",
            source=src,
        )

    try:
        results = await asyncio.gather(
            submit(source), submit(source), submit(same_file)
        )
        assert len({tx.id for tx in results}) == 1
        assert (await submit(same_file, 2)).user_id == 2
    finally:
        await engine.dispose()
    engine = await open_db()
    try:
        model.reset_mock()
        duplicate = await submit(same_file)
        assert duplicate.amount_minor == 10025
        assert duplicate.id == results[0].id
        model.assert_not_awaited()
        assert len(await db.get_last_transactions(1, 10)) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_timeout_offers_manual_input(database, model, monkeypatch):
    async def slow_model(*args):
        async with asyncio.timeout(0):
            await asyncio.Future()

    fake_recognizer = AsyncMock(side_effect=slow_model)
    monkeypatch.setattr(parser, "ask", fake_recognizer)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=1),
        message_id=15,
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(),
        text="Банковская операция 31.10.2026",
        photo=None,
        document=None,
    )
    reply = SimpleNamespace(
        message_id=33,
        chat=message.chat,
        reply_to_message=message,
        edit_text=AsyncMock(),
        answer=AsyncMock(),
    )
    message.reply = AsyncMock(return_value=reply)
    await router.receipt_text(message)
    fake_recognizer.assert_awaited_once()
    assert "истекло" in reply.edit_text.await_args.args[0]
    assert not await db.get_last_transactions(1, 10)
    keyboard = reply.edit_text.await_args.kwargs["reply_markup"]
    manual = keyboard.inline_keyboard[0][0]
    assert manual.text == "Добавить вручную"
    action = router.ManualAction.unpack(manual.callback_data)
    fake_recognizer.side_effect = lambda *args: parsed()
    # The same Telegram delivery remains retryable until a transaction exists.
    saved = await receipts.process_receipt(
        1,
        text=message.text,
        source=router.message_source(message),
    )
    assert saved.amount_minor == 10025

    message.message_id = 16
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1)
    )
    cb = SimpleNamespace(
        message=reply, from_user=message.from_user, answer=AsyncMock()
    )
    message.bot = SimpleNamespace(edit_message_text=AsyncMock())
    await router.manual_callback(cb, action, state)
    assert len(await db.get_last_transactions(1, 10)) == 1

    async def tap(name):
        await router.manual_callback(
            cb,
            router.ManualAction(owner=1, action=name),
            state,
        )

    await tap("steps")
    await tap("type.expense")
    for value in ("Ручная покупка", "15,025", "EUR", "31.10.2026"):
        message.text = value
        await router.edit_value(message, state)
    await tap("cat.0")
    assert len(await db.get_last_transactions(1, 10)) == 1
    await tap("save.16")
    await tap("save.16")
    found = await db.get_last_transactions(1, 10)
    assert len(found) == 2
    tx = found[0]
    assert tx.message_id == 16
    assert (
        await receipts.process_receipt(
            1, text=message.text, source=router.message_source(message)
        )
    ).id == tx.id
    assert tx.amount == Decimal("15.03")
    assert tx.category == "Продукты"
    assert tx.purchase_date == date(2026, 10, 31)
    assert not tx.is_draft


@pytest.mark.asyncio
async def test_migration_with_linked_card_and_rounding(tmp_path):
    import sqlite3
    from contextlib import closing

    from finfly.db.migration import upgrade

    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript("""
            CREATE TABLE cards (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                name TEXT NOT NULL, last4 TEXT, cashback TEXT NOT NULL
            );
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
                merchant TEXT NOT NULL, amount FLOAT NOT NULL,
                currency TEXT NOT NULL, purchase_date DATE,
                category TEXT NOT NULL,
                description TEXT NOT NULL, items TEXT NOT NULL, raw_text TEXT,
                is_transfer BOOLEAN NOT NULL, category_edited BOOLEAN NOT NULL,
                processing_time FLOAT NOT NULL, created_at DATETIME NOT NULL
            );
            INSERT INTO cards VALUES (11, 1, 'Тестовая карта', '1234', '');
            INSERT INTO transactions VALUES (
                3, 1, 11, 'Тест', -10.025, 'USD', '2026-10-31', 'Другое',
                '', '[]', '', 1, 1, 0, '2026-11-01 12:00:00'
            );
            INSERT INTO transactions VALUES (
                4, 1, NULL, 'Тест', 0, 'RUB', NULL, 'Другое',
                '', '[]', '', 0, 0, 0, '2026-11-01 12:00:00'
            );
            INSERT INTO transactions VALUES (
                5, 1, NULL, 'Тест', 0.004, 'RUB', NULL, 'Другое',
                '', '[]', '', 0, 0, 0, '2026-11-01 12:00:00'
            );
        """)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        for _ in range(2):
            async with engine.begin() as conn:
                await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
                await conn.exec_driver_sql("BEGIN IMMEDIATE")
                await conn.run_sync(upgrade)
        async with engine.begin() as conn:
            fields = "id, amount_minor, currency, kind, card_id, purchase_date"
            rows = await conn.exec_driver_sql(
                f"SELECT {fields} FROM transactions ORDER BY id"
            )
            assert rows.all() == [
                (3, 1003, "USD", "own_transfer", 11, "2026-10-31"),
                (4, None, "RUB", "expense", None, None),
                (5, None, "RUB", "expense", None, None),
            ]
            await conn.exec_driver_sql("DELETE FROM cards WHERE id=11")
            unlink = await conn.exec_driver_sql(
                "SELECT card_id FROM transactions WHERE id=3"
            )
            assert unlink.one() == (None,)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_card_fix_and_delete_return_to_history_filter(database):
    for index in range(11):
        await db.add_transaction(
            user_id=1,
            merchant=f"Кофейня {index}",
            amount="350",
            kind="expense",
            currency="RUB",
            category="Другое",
        )
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1)
    )
    screen = SimpleNamespace(message_id=35, edit_text=AsyncMock())
    message = SimpleNamespace(
        text="31.10.2026",
        from_user=SimpleNamespace(id=1),
        chat=SimpleNamespace(id=1),
        bot=SimpleNamespace(edit_message_text=AsyncMock()),
    )
    callback = SimpleNamespace(
        from_user=message.from_user,
        message=screen,
        answer=AsyncMock(),
    )
    history = router.HistoryAction(owner=1, view="undated", page=1)
    await router.go_history(callback, history, state)
    markup = screen.edit_text.await_args.kwargs["reply_markup"]
    record = next(
        b for row in markup.inline_keyboard for b in row if "−350 ₽" in b.text
    )
    opened = router.TxAction.unpack(record.callback_data)
    assert opened.action == "open~undated~1"
    await router.tx_action(callback, opened, state)
    markup = screen.edit_text.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].text == "Указать дату"
    await router.tx_action(
        callback,
        router.TxAction.unpack(markup.inline_keyboard[0][0].callback_data),
        state,
    )
    await router.edit_value(message, state)
    edited = message.bot.edit_message_text.await_args
    assert edited.kwargs["message_id"] == 35
    assert "31.10.2026" in edited.args[0]
    footer = edited.kwargs["reply_markup"].inline_keyboard[-1][0]
    assert router.HistoryAction.unpack(footer.callback_data) == history
    await router.go_history(callback, history, state)
    # Once the final record on page two is dated, the undated view clamps.
    assert "2/2" not in screen.edit_text.await_args.args[0]

    rows = await db.get_last_transactions(1, 11)
    tx_id = rows[0].id
    edit = router.tx_callback(tx_id, "edit", ("undated", 0))
    await router.tx_action(callback, edit, state)
    assert rows[0].merchant in screen.edit_text.await_args.args[0]
    await router.tx_action(
        callback, router.tx_callback(tx_id, "delete", ("undated", 0)), state
    )
    assert rows[0].merchant in screen.edit_text.await_args.args[0]
    confirm = router.TxAction.unpack(
        screen.edit_text.await_args.kwargs["reply_markup"]
        .inline_keyboard[0][0]
        .callback_data
    )
    await router.tx_action(
        callback, router.tx_callback(tx_id, "back", ("undated", 0)), state
    )
    await router.tx_action(callback, confirm, state)
    assert await db.get_transaction(1, tx_id)
    await router.tx_action(
        callback, router.tx_callback(tx_id, "delete", ("undated", 0)), state
    )
    await router.tx_action(callback, confirm, state)
    assert await db.get_transaction(1, tx_id)
    confirm = router.TxAction.unpack(
        screen.edit_text.await_args.kwargs["reply_markup"]
        .inline_keyboard[0][0]
        .callback_data
    )
    await router.tx_action(callback, confirm, state)
    assert await db.get_transaction(1, tx_id) is None
    assert screen.edit_text.await_args.args[0].startswith("Операции без даты")


@pytest.mark.asyncio
async def test_refresh_failure_keeps_advice_on_screen(database, monkeypatch):
    from contextlib import asynccontextmanager

    await stats.set_option(1, "advice_notice", True)

    finished = asyncio.Event()
    entered = asyncio.Event()
    msg = AsyncMock(spec=router.Message)
    purchase = await db.add_transaction(
        user_id=1,
        merchant="Лавка",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 31),
    )
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: False)
    first = await recommender.generate_advice(1)
    msg.text = advice.advice_text(first)
    msg.chat = SimpleNamespace(id=1)
    msg.bot = object()
    msg.reply_markup = None
    msg.edit_text = AsyncMock()
    msg.answer = AsyncMock()

    @asynccontextmanager
    async def typing(**kwargs):
        yield

    from finfly.services.agents import llm

    async def unavailable(*args, **kwargs):
        entered.set()
        await finished.wait()
        raise TimeoutError

    monkeypatch.setattr(advice.ChatActionSender, "typing", typing)
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: True)
    monkeypatch.setattr(llm, "ask", unavailable)
    task = asyncio.create_task(
        advice.run_advice(msg, 1, force=True, refresh=True)
    )
    await asyncio.wait_for(entered.wait(), 1)
    msg.edit_text.assert_not_awaited()
    finished.set()
    await task
    text = msg.edit_text.await_args.args[0]
    assert first.actions[0]["title"] in text and "повторить" in text
    assert await recommender.current_saved_advice(1, first.button_token)
    msg.answer.assert_not_awaited()

    # При изменении фактов даже сбой модели не возвращает старый совет.
    await db.update_transaction(1, purchase.id, amount_minor=55500)
    await advice.run_advice(msg, 1, force=True, refresh=True)
    updated = (await stats.get_options(1))["last_advice"]
    assert updated["fingerprint"] != first.fingerprint
    assert "555.00 ₽" in updated["actions"][0]["evidence"]
    assert (
        await recommender.current_saved_advice(1, first.button_token) is None
    )


@pytest.mark.asyncio
async def test_manual_today_respects_timezone_and_ambiguous_date(
    database, monkeypatch
):
    from datetime import datetime

    from finfly.routers.user.operation_input import parse_manual_line

    monkeypatch.setattr(stats, "utc_now", lambda: datetime(2026, 10, 31, 22))
    await stats.set_option(1, "timezone", "+03:00")
    fields = await parse_manual_line(1, "Кофе 350 ₽ сегодня")
    assert fields["purchase_date"] == date(2026, 11, 1)
    assert fields["amount"] == Decimal("350")
    ambiguous = await parse_manual_line(1, "Кофе 350 ₽ 10/11/2026")
    assert "purchase_date" not in ambiguous


@pytest.mark.asyncio
async def test_receipt_design_supports_colour_and_falls_back_from_rich(
    database,
):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    tx = await db.add_transaction(
        user_id=1,
        merchant="Кофе < & >",
        amount="350",
        currency="RUB",
        category="Кафе и рестораны",
        items=[{"name": "Кофе < & >", "quantity": 1, "price": "350"}],
    )
    assert "&lt; &amp; &gt;" in router.card_html(tx, [])
    assert router.transaction_kb(tx).inline_keyboard[0][0].style == "primary"
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1)
    )
    refused = TelegramBadRequest(
        EditMessageText(chat_id=1, message_id=1, text="fallback"),
        "Rich messages are unsupported",
    )
    screen = SimpleNamespace(
        message_id=1, edit_text=AsyncMock(side_effect=[refused, True])
    )
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1),
        message=screen,
        answer=AsyncMock(),
    )
    await router.tx_action(
        callback, router.TxAction(action="details", tx_id=tx.id), state
    )
    rich, fallback = screen.edit_text.await_args_list
    assert "<table>" in rich.kwargs["rich_message"].html
    assert "Кофе < & >" in fallback.args[0]
    assert (
        fallback.kwargs["reply_markup"].inline_keyboard[0][0].copy_text.text
        == "350.00"
    )


@pytest.mark.asyncio
async def test_bank_balance_is_not_an_operation_amount(database, model):
    tx = await receipts.process_receipt(
        1,
        text="Покупка 31.10.2026. Остаток: 9800 RUB",
    )
    assert tx.is_draft and tx.amount_minor is None
    parsed_receipt = parser.parse_bank(
        "Покупка 350 RUB. 31.10.2026. Баланс: 9800 RUB"
    )
    assert parsed_receipt.total == "350"
    model.assert_not_awaited()


@pytest.mark.parametrize(
    ("first_pass", "focused", "expected_action"),
    [
        ("Дата 31.10.2026\nИтого 100.25 RUB", "30.10.2026", "date"),
        ("Дата 31.10.2026\nИтого 190.25 RUB", "Итого 100.25 RUB", "total"),
    ],
)
@pytest.mark.asyncio
async def test_focused_ocr_replaces_the_unreliable_field(
    database,
    model,
    monkeypatch,
    first_pass,
    focused,
    expected_action,
):
    first_date = "2026-10-29" if expected_action == "date" else "2026-10-31"
    model.side_effect = lambda *args: parsed(
        date=first_date,
        items=[
            ReceiptItem(name="Товар", price="100.25"),
            ReceiptItem(name="Подарок", price="0.00"),
        ],
        items_complete=True,
        discounts_accounted=True,
        comparable_item_total=True,
    )
    extract = AsyncMock(
        side_effect=[
            SimpleNamespace(text=first_pass),
            SimpleNamespace(text=focused),
        ]
    )
    monkeypatch.setattr(ocr, "ask", extract)
    monkeypatch.setattr(ocr, "upload_image", AsyncMock(return_value="file"))
    tx = await receipts.process_receipt(1, image=jpeg())
    assert extract.await_count == 2
    assert tx.amount == Decimal("100.25")
    assert tx.purchase_date == date(
        2026, 10, 30 if expected_action == "date" else 31
    )


@pytest.mark.asyncio
async def test_input_update_after_form_cancel_is_safe():
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1)
    )
    message = SimpleNamespace(answer=AsyncMock(), text="350 RUB")
    await router.manual_line(message, state)
    await router.edit_value(message, state)
    message.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_bank_does_not_confuse_timestamp_merchant_and_money(
    database, model
):
    payment = await receipts.process_receipt(
        1, text="Покупка 31.10.2026 10:30 250 RUB Зарплатный проект"
    )
    assert (payment.amount_minor, payment.kind, payment.merchant) == (
        25000,
        "expense",
        "Зарплатный проект",
    )
    ambiguous = await receipts.process_receipt(
        1, text="Покупка 250 RUB 450 RUB 31.10.2026"
    )
    assert ambiguous.amount_minor is None
    assert ambiguous.currency == "RUB"
    assert ambiguous.is_draft
    assert [tx.id for tx in await stats.load_transactions(1)] == [payment.id]
    await db.update_transaction(1, payment.id, category="Продукты")
    assert (
        await db.get_remembered_category(1, "Зарплатный проект") == "Продукты"
    )
    await db.delete_transaction(1, payment.id)
    await db.delete_transaction(1, ambiguous.id)
    next_tx = await db.add_transaction(
        user_id=1, merchant="После удаления", amount=10
    )
    assert next_tx.id > ambiguous.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"merchant": "Пятёрочка"},
        {"purchase_date": date(2026, 10, 28)},
        {"category": "Электроника"},
        {"amount_minor": 40001},
        {"kind": "income"},
        {"kind": "own_transfer"},
        {"currency": "USD"},
        {"kind": "refund"},
        "delete",
    ],
)
async def test_kp3_old_reason_after_edit_or_deletion(
    database, monkeypatch, change
):
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: False)
    fields = dict(
        user_id=1,
        merchant="УДО",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 27),
    )
    receipt = await db.add_transaction(**fields)
    await db.add_transaction(
        **(fields | {"merchant": "Второй", "amount_minor": 2000})
    )
    first = await recommender.generate_advice(1)
    assert (await recommender.generate_advice(1)).cached
    if change == "delete":
        await db.delete_transaction(1, receipt.id)
    else:
        await db.update_transaction(1, receipt.id, **change)
    assert (
        await recommender.current_saved_advice(1, first.button_token) is None
    )
    again = await recommender.generate_advice(1)
    assert again.button_token != first.button_token and not again.cached
    assert await recommender.current_saved_advice(1, again.button_token)
    if change == "delete" or change in (
        {"kind": "income"},
        {"kind": "own_transfer"},
    ):
        assert "20.00 ₽" in again.explanation()
        assert "420.00 ₽" not in again.explanation()


@pytest.mark.asyncio
async def test_kp3_cashback_preferences_and_replaced_receipt_refresh(
    database, monkeypatch
):
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: False)
    card = await db.add_card(1, "Студенческая", "1111", "")
    fields = dict(
        user_id=1,
        merchant="Бистро",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 11, 1),
    )
    old = await db.add_transaction(**fields)
    first = await recommender.generate_advice(1)
    await db.delete_transaction(1, old.id)
    replacement = await db.add_transaction(**fields)
    assert replacement.id != old.id
    assert (
        await recommender.generate_advice(1)
    ).fingerprint != first.fingerprint
    for name, value in (
        (
            "cashback_rules",
            [stats.parse_cashback_rule(f"{card.id};RUB;*;5;нет", [card])],
        ),
        ("preferences", "Учитывай расходы на питание"),
        ("protected_categories", ["Продукты"]),
        ("goal", "cashback"),
        ("timezone", "+03:00"),
    ):
        before = await recommender.generate_advice(1)
        await stats.set_option(1, name, value)
        assert not await recommender.current_saved_advice(
            1, before.button_token
        )
        after = await recommender.generate_advice(1)
        assert not after.cached and after.button_token != before.button_token
    assert "20.00 ₽" in after.explanation()
    await db.delete_card(1, card.id)
    assert not await recommender.current_saved_advice(1, after.button_token)
    assert (
        "20.00 ₽" not in (await recommender.generate_advice(1)).explanation()
    )


@pytest.mark.asyncio
async def test_kp3_question_does_not_replace_cache_or_invent_facts(
    database, monkeypatch
):
    from finfly.services.agents import llm

    ask = AsyncMock(return_value=SimpleNamespace(text='{"ids":["a0"]}'))
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: True)
    await db.add_transaction(
        user_id=1,
        merchant="Фрукты",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 24),
    )
    first = await recommender.generate_advice(1)
    answer = await recommender.generate_advice(1, question="Сколько за год?")
    assert not answer.actions and "нет подходящих данных" in answer.title
    ask.assert_awaited_once()
    ask.return_value = SimpleNamespace(text='{"ids":["f0"]}')
    answer = await recommender.generate_advice(
        1, question="Сколько потратил на продукты?"
    )
    assert "400.00 ₽" in answer.explanation()
    assert await recommender.current_saved_advice(1, first.button_token)
    saved = (await stats.get_options(1))["last_advice"]
    saved["actions"][0]["evidence"] = "Подменённая сумма 99 999 ₽"
    await stats.set_option(1, "last_advice", saved)
    assert (
        await recommender.current_saved_advice(1, first.button_token) is None
    )


@pytest.mark.asyncio
async def test_kp3_cancelled_provider_cannot_restore_advice(
    database, monkeypatch
):
    from finfly.services.agents import llm

    entered = asyncio.Event()

    async def late_answer(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return SimpleNamespace(text='{"ids":["a0"]}')

    monkeypatch.setattr(llm, "ask", late_answer)
    await db.add_transaction(
        user_id=1,
        merchant="Фрукты",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 24),
    )
    job = asyncio.create_task(recommender.generate_advice(1))
    await asyncio.wait_for(entered.wait(), 2)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job, 2)
    assert "last_advice" not in await stats.get_options(1)


@pytest.mark.asyncio
async def test_kp3_total_question_and_unsupported_period(
    database, monkeypatch
):
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: False)
    for category, amount in (("Продукты", 20001), ("Электроника", 30002)):
        await db.add_transaction(
            user_id=1,
            merchant="Лавка",
            amount_minor=amount,
            kind="expense",
            currency="RUB",
            category=category,
            purchase_date=date(2026, 10, 29),
        )
    answer = await recommender.generate_advice(
        1, question="Сколько я потратил за 30 дней?"
    )
    assert len(answer.actions) == 1
    assert "500.03 ₽" in answer.explanation()
    for question in (
        "Сколько за 7 дней?",
        "Траты за неделю?",
        "Сколько я получил?",
    ):
        answer = await recommender.generate_advice(1, question=question)
        assert not answer.actions
        assert "нет подходящих данных" in answer.title


@pytest.mark.asyncio
@pytest.mark.parametrize("serialized", [False, True])
async def test_kp3_langgraph_verified_metrics(model, serialized):
    # Результат парсера содержит правдоподобные значения. Граф отклоняет
    # дату без подтверждения и итог, расходящийся с проверяемыми позициями.
    model.side_effect = lambda *args: parsed(
        items=[ReceiptItem(name="Товар", price="50")],
        items_complete=True,
        discounts_accounted=True,
        comparable_item_total=True,
    )
    state = await graph.receipt_graph.ainvoke(
        {"user_id": 1, "raw_text": "Лавка Берёза 29.10.2026"}
    )
    assert state["action"] == "clarify"
    assert set(state["errors"]) == {"total", "date"}
    assert state["checked_date"] is None
    if serialized:
        state["receipt"] = state["receipt"].model_dump()
    tx = SimpleNamespace(
        extracted_fields=state,
        expected_fields={
            "amount_minor": 10025,
            "currency": "RUB",
            "purchase_date": "31.10.2026",
            "kind": "expense",
            "category": "Продукты",
            "merchant": "Лавка Берёза",
        },
    )
    report = stats.format_metrics([tx])
    assert "Верно извлечённые поля по разметке: 3 из 5" in report
    assert "Верная категория расхода по разметке: 1 из 1" in report


@pytest.mark.asyncio
async def test_kp3_langgraph_amount_and_shared_model_call(
    database, model, monkeypatch
):
    import json
    from finfly.services.agents import llm

    model.side_effect = lambda *args: parsed(
        total="1 234,565", currency=" rub "
    )
    state = await graph.receipt_graph.ainvoke(
        {"user_id": 1, "raw_text": "Лавка Берёза 31.10.2026"}
    )
    assert state["action"] == "save"
    assert state["checked_date"] == date(2026, 10, 31)
    tx = await receipts.save_parsed(1, state, {}, receipts.perf_counter())
    assert tx.amount_minor == 123457
    tx.extracted_fields = state
    tx.expected_fields = {
        "amount_minor": tx.amount_minor,
        "currency": tx.currency,
        "purchase_date": tx.purchase_date,
        "kind": tx.kind,
    }
    assert "4 из 4 полей (100%)" in stats.format_metrics([tx])

    # Проходим через штатный llm.ask, заменяем только границу запроса.
    calls = []

    async def offline_call(action, method, messages):
        payload = json.loads(messages[-1].content)
        calls.append((action, payload))
        first = payload["candidates"][0]
        return SimpleNamespace(text=json.dumps({"ids": [first["id"]]}))

    monkeypatch.setattr(llm, "model_call", offline_call)
    result = await recommender.generate_advice(1)
    assert result.actions and not result.refresh_failed
    assert len(calls) == 1 and calls[0][0] == "invoke"
    assert "1 234.57 ₽" in str(calls[0][1])
    assert "raw_text" not in str(calls[0][1])

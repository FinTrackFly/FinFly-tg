import asyncio
import csv
import sqlite3
from contextlib import closing
from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetFile,
    SendMessage,
    SendChatAction,
    SendDocument,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    Document,
    File,
    Message,
    Update,
    User,
)
from PIL import Image
from sqlalchemy.ext.asyncio import create_async_engine

from finfly.core.keyboards import TxAction
from finfly.core.operations import missing_fields
from finfly.core.texts import NO_MERCHANT
from finfly.db import engine as db_engine
from finfly.db import requests as db
from finfly.db.migration import SCHEMA_VERSION, SchemaError
from finfly.routers.user import main as routing
from finfly.routers.user import receipts as receipt_router
from finfly.services import receipt_images, receipts, stats
from finfly.services.agents import graph, ocr
from test_mvp import jpeg, model as model, parsed


class Telegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.messages = {}
        self.chunks = [jpeg()]
        self.remote_size = None
        self.downloads = 0
        self.stream_closed = 0
        self.chunks_yielded = 0
        self.fail_edit = False

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            reply_id = (
                method.reply_parameters and method.reply_parameters.message_id
            )
            message = Message(
                message_id=1000 + len(self.calls),
                date=datetime(2026, 11, 1),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
                reply_to_message=self.messages.get((method.chat_id, reply_id)),
            ).as_(bot)
            self.messages[method.chat_id, message.message_id] = message
            return message
        if isinstance(method, GetFile):
            return File(
                file_id=method.file_id,
                file_unique_id=method.file_id,
                file_path="test/file",
                file_size=self.remote_size,
            )
        if isinstance(method, EditMessageText) and self.fail_edit:
            raise OSError("private payload TEST_ONLY_NO_NETWORK")
        if isinstance(method, EditMessageText):
            key = (method.chat_id, method.message_id)
            if key in self.messages:
                self.messages[key] = self.messages[key].model_copy(
                    update={
                        "text": method.text,
                        "reply_markup": method.reply_markup,
                    }
                )
            return True
        if isinstance(
            method, (AnswerCallbackQuery, SendChatAction, SendDocument)
        ):
            return True
        raise AssertionError(type(method).__name__)

    async def stream_content(self, *args, **kwargs):
        self.downloads += 1
        try:
            for chunk in self.chunks:
                self.chunks_yielded += 1
                yield chunk
        finally:
            self.stream_closed += 1

    async def close(self):
        pass


@pytest_asyncio.fixture
async def telegram(database, detached_routers):
    session = Telegram()
    bot = Bot("123456:TEST_ONLY_NO_NETWORK", session=session)
    dispatcher = Dispatcher()
    routing.register_user_handlers(dispatcher)
    sequence = 0

    async def send(
        *,
        text=None,
        document=None,
        user=1,
        chat_type="private",
        callback=None,
        screen=None,
        source_id=None,
    ):
        nonlocal sequence
        sequence += 1
        actor = User(id=user, is_bot=False, first_name="Test")
        chat = Chat(
            id=user if chat_type == "private" else -100, type=chat_type
        )
        if callback is None:
            message = Message(
                message_id=source_id or sequence,
                date=datetime(2026, 11, 1),
                chat=chat,
                from_user=actor,
                text=text,
                document=document,
            )
            session.messages[chat.id, message.message_id] = message
            update = Update(update_id=sequence, message=message)
        else:
            message = session.messages.get((chat.id, screen)) or Message(
                message_id=screen or 99, date=datetime(2026, 11, 1), chat=chat
            )
            update = Update(
                update_id=sequence,
                callback_query=CallbackQuery(
                    id=str(sequence),
                    from_user=actor,
                    chat_instance="test",
                    message=message,
                    data=callback,
                ),
            )
        await dispatcher.feed_update(bot, update)

    def state(user=1):
        return dispatcher.fsm.get_context(bot=bot, chat_id=user, user_id=user)

    try:
        yield session, send, state
    finally:
        await dispatcher.storage.close()
        await bot.session.close()


def document(size=None, file_id="jpeg"):
    return Document(
        file_id=file_id,
        file_unique_id=file_id,
        file_size=size,
        mime_type="image/jpeg",
    )


def button(method):
    return method.reply_markup.inline_keyboard[0][0].callback_data


@pytest.mark.asyncio
async def test_groups_do_not_process_financial_updates(telegram, model):
    session, send, _ = telegram
    card = await db.add_card(1, "Личная карта", "1234", "")
    transaction = await db.add_transaction(
        user_id=1, merchant="Приватный продавец"
    )
    for chat_type in ("group", "supergroup", "channel"):
        for text in (
            "/history",
            "/stats",
            "/delete_data",
            "/cards",
            "Секрет 355 ₽",
        ):
            await send(text=text, chat_type=chat_type)
        await send(document=document(), chat_type=chat_type)
        await send(
            callback=receipt_router.tx_callback(transaction.id, "open").pack(),
            chat_type=chat_type,
        )
    assert all(isinstance(call, AnswerCallbackQuery) for call in session.calls)
    assert len(session.calls) == 3
    assert (await db.get_cards(1))[0].id == card.id
    assert len(await db.get_last_transactions(1, 10)) == 1
    model.assert_not_awaited()


@pytest.mark.parametrize(
    "kind",
    [
        "declared",
        "remote",
        "missing",
        "lying",
        "unsupported",
        "corrupt",
        "pixels",
    ],
)
@pytest.mark.asyncio
async def test_file_rejected_before_provider(
    telegram, monkeypatch, model, kind
):
    session, send, _ = telegram
    upload = AsyncMock()
    monkeypatch.setattr(ocr, "upload_image", upload)
    size = None
    if kind == "declared":
        size = receipt_images.MAX_IMAGE_BYTES + 1
    elif kind == "remote":
        session.remote_size = receipt_images.MAX_IMAGE_BYTES + 1
    elif kind in {"missing", "lying"}:
        size = 1 if kind == "lying" else None
        session.chunks = [b"a" * 65536] * 130
    elif kind == "unsupported":
        file = BytesIO()
        Image.new("RGB", (4, 4)).save(file, format="GIF")
        session.chunks = [file.getvalue()]
    elif kind == "corrupt":
        session.chunks = [jpeg()[:-14]]
    else:
        monkeypatch.setattr(receipt_images, "MAX_IMAGE_PIXELS", 100)
    await send(document=document(size))
    expected = {
        "declared": "8 МиБ",
        "remote": "8 МиБ",
        "missing": "8 МиБ",
        "lying": "8 МиБ",
        "unsupported": "JPEG и PNG",
        "corrupt": "повреждено",
        "pixels": "12 мегапикселей",
    }
    assert expected[kind] in session.calls[-1].text
    assert (
        session.calls[-1].reply_markup.inline_keyboard[0][0].text
        == "Добавить вручную"
    )
    if kind == "declared":
        assert not any(isinstance(c, GetFile) for c in session.calls)
    if kind in {"declared", "remote"}:
        assert session.downloads == 0
    else:
        assert session.downloads == session.stream_closed == 1
    if kind in {"missing", "lying"}:
        assert session.chunks_yielded == 129
    upload.assert_not_awaited()
    model.assert_not_awaited()
    assert not await db.get_last_transactions(1, 10)


@pytest.mark.asyncio
async def test_parallel_ocr_survives_waiter_cancel_and_send_failure(
    telegram, model, monkeypatch, caplog
):
    session, send, _ = telegram
    entered = asyncio.Event()
    release = asyncio.Event()

    async def extract(*args):
        assert any(
            "GigaChat" in c.text
            for c in session.calls
            if isinstance(c, SendMessage)
        )
        entered.set()
        await release.wait()
        return SimpleNamespace(text="Чек\nДата 31.10.2026\nИтого 100.25 RUB")

    reader = AsyncMock(side_effect=extract)
    monkeypatch.setattr(ocr, "ask", reader)
    monkeypatch.setattr(ocr, "upload_image", AsyncMock(return_value="file"))
    first = asyncio.create_task(send(document=document(), source_id=40))
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(send(document=document(), source_id=41))
    # Let the second delivery join the OCR work before cancelling the first.
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    session.fail_edit = True
    release.set()
    await second
    [saved] = await db.get_last_transactions(1, 10)
    reader.assert_awaited_once()
    assert session.downloads == 1
    assert "private payload" not in caplog.text
    assert "TEST_ONLY_NO_NETWORK" not in caplog.text
    assert "OSError" in caplog.text
    session.fail_edit = False
    await send(document=document(), source_id=41)
    assert "Лавка Берёза" in session.calls[-1].text
    assert (
        await db.get_source_transaction(1, file_unique_id="jpeg")
    ).id == saved.id
    assert (
        sum(
            "GigaChat" in c.text
            for c in session.calls
            if isinstance(c, SendMessage)
        )
        == 1
    )
    reader.assert_awaited_once()


@pytest.mark.parametrize("retry_before_save", [False, True])
@pytest.mark.asyncio
async def test_timeout_manual_confirmation_wins(
    telegram, model, monkeypatch, retry_before_save
):
    session, send, _ = telegram
    late = asyncio.Event()

    async def late_graph(*args):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            late.set()
            return {"receipt": parsed(), "checked_date": date(2026, 10, 31)}

    real_graph = graph.receipt_graph.ainvoke
    monkeypatch.setattr(graph.receipt_graph, "ainvoke", late_graph)
    monkeypatch.setattr(receipts, "RECEIPT_DEADLINE", 0.05)
    await send(text="Операция 180 RUB 31.10.2026", source_id=40)
    assert late.is_set() and "истекло" in session.calls[-1].text
    timeout = session.calls[-1]
    assert not await db.get_last_transactions(1, 10)
    monkeypatch.setattr(graph.receipt_graph, "ainvoke", real_graph)
    monkeypatch.setattr(receipts, "RECEIPT_DEADLINE", 28)
    if retry_before_save:
        await send(text="Операция 180 RUB 31.10.2026", source_id=40)
        [parsed_tx] = await db.get_last_transactions(1, 10)
    await send(callback=button(timeout), screen=timeout.message_id)
    await send(text="Ручная операция 51,25 EUR 31.10.2026")
    save = session.calls[-1]
    await send(callback=button(save), screen=save.message_id)
    [saved] = await db.get_last_transactions(1, 10)
    if retry_before_save:
        assert saved.id == parsed_tx.id
    assert saved.message_id == 40
    assert (saved.merchant, saved.amount_minor, saved.currency) == (
        "Ручная операция",
        5125,
        "EUR",
    )
    model.reset_mock()
    await send(text="Операция 180 RUB 31.10.2026", source_id=40)
    await send(callback=button(save), screen=save.message_id)
    assert "Ручная операция" in session.calls[-1].text
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_expiry_and_saved_card_reopen(telegram, model):
    session, send, state = telegram
    await send(text="/manual")
    await state().clear()  # A fresh process has no in-memory FSM.
    await send(text="Незавершённый платёж 50 RUB сегодня")
    assert "Сессия ввода завершилась" in session.calls[-1].text
    expired = button(session.calls[-1])
    screen = max(message for _, message in session.messages if message >= 1000)
    await send(callback=expired, screen=screen)
    await send(text="Тест 50 RUB сегодня")
    save = session.calls[-1]
    await state().clear()
    await send(callback=button(save), screen=save.message_id)
    assert "Сессия ввода завершилась" in session.calls[-1].text
    assert not await db.get_last_transactions(1, 10)
    await send(text="/manual")
    await send(text="Тест 50 RUB сегодня")
    save = session.calls[-1]
    await send(callback=button(save), screen=save.message_id)
    [saved] = await db.get_last_transactions(1, 10)
    await state().clear()
    await send(callback=button(save), screen=save.message_id)
    assert "Тест" in session.calls[-1].text
    assert (await db.get_last_transactions(1, 10))[0].id == saved.id
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_erase_confirmed_and_late_work_cannot_restore_user(
    telegram, monkeypatch, model
):
    session, send, state = telegram
    for user in (1, 2):
        card = await db.add_card(user, "Тестовая карта", "1234", "")
        await db.add_transaction(
            user_id=user, card_id=card.id, merchant="Продавец"
        )
        await db.remember_category(user, "Продавец", "Продукты")
        await stats.set_option(user, "timezone", "+03:00")
        await stats.set_option(user, "advice:test", {"actions": []})
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def resist_cancellation(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            return {"receipt": parsed(), "checked_date": date(2026, 10, 31)}

    monkeypatch.setattr(graph.receipt_graph, "ainvoke", resist_cancellation)
    recognizing = asyncio.create_task(send(text="Тест 100 ₽ сегодня"))
    await asyncio.wait_for(entered.wait(), 2)
    await send(text="/manual")
    await send(text="/delete_data")
    confirmation = button(session.calls[-1])
    confirm_screen = max(
        message for _, message in session.messages if message >= 1000
    )
    await send(callback=confirmation, screen=confirm_screen, user=2)
    assert await db.get_last_transactions(1, 10)
    deletion = asyncio.create_task(
        send(callback=confirmation, screen=confirm_screen)
    )
    await asyncio.wait_for(cancelled.wait(), 2)
    await send(text="Входящее во время удаления")
    release.set()
    await deletion
    with pytest.raises(asyncio.CancelledError):
        await recognizing
    assert "удалены" in session.calls[-1].text
    for user, remaining in ((1, False), (2, True)):
        assert bool(await db.get_last_transactions(user, 10)) is remaining
        assert bool(await db.get_cards(user)) is remaining
        assert bool(await db.get_category_memory(user, 10)) is remaining
        assert bool(await stats.get_options(user)) is remaining
        assert (
            bool(await stats.get_options(user, snapshot="advice:test"))
            is remaining
        )
    assert not await state().get_data()
    await send(callback=confirmation, screen=confirm_screen)
    assert "недоступно" in session.calls[-1].text


@pytest.mark.asyncio
async def test_unknown_merchant_matches_card_history_and_counts(telegram):
    session, send, _ = telegram
    fields = dict(
        user_id=1,
        amount=100,
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 31),
    )
    tx = await db.add_transaction(merchant=NO_MERCHANT, **fields)
    await db.add_transaction(merchant="Уточнённый продавец", **fields)
    assert receipts.needs_input(tx) and missing_fields(tx) == ["merchant"]
    rows, _, _, pending = await db.history_page(1, "pending", 0, 10)
    assert pending == 1 and [row.id for row in rows] == [tx.id]
    await send(callback=receipt_router.tx_callback(tx.id, "open").pack())
    assert "Требуется уточнение · название" in session.calls[-1].text
    # A missing merchant still contributes to the existing currency summary.
    found = await stats.load_transactions(1)
    assert stats.build_summary(found).totals == {"RUB": 200}


@pytest.mark.asyncio
async def test_income_from_manual_and_bank_in_history(telegram, model):
    session, send, _ = telegram

    async def press(label):
        screen = session.calls[-1]
        action = next(
            item.callback_data
            for row in screen.reply_markup.inline_keyboard
            for item in row
            if item.text == label
        )
        message_id = (
            screen.message_id
            if isinstance(screen, EditMessageText)
            else next(reversed(session.messages))[1]
        )
        await send(callback=action, screen=message_id)

    await send(text="/manual")
    await press("Заполнить по шагам")
    await press("Доход")
    await send(text="Подработка")
    await send(text="400")
    await send(text="RUB")
    await send(text="30.10.2026")
    await press("Сохранить")
    assert "+400 ₽" in session.calls[-1].text

    await send(text="Зачисление 1200 RUB Зарплата 31.10.2026")
    assert "+1 200 ₽" in session.calls[-1].text
    await send(text="Поступление 50 EUR")
    assert "Требуется уточнение · дата" in session.calls[-1].text
    await db.add_transaction(user_id=1, merchant="Покупка", amount=100)

    await send(text="/history")
    await press("Доходы")
    labels = [
        item.text
        for row in session.calls[-1].reply_markup.inline_keyboard
        for item in row
    ]
    assert any("Подработка" in label for label in labels)
    assert any("Зарплата" in label for label in labels)
    assert any("Дата?" in label and "+50 €" in label for label in labels)
    assert not any("Покупка" in label for label in labels)

    await press(next(label for label in labels if "Дата?" in label))
    await press("Указать дату")
    await send(text="31.10.2026")
    await send(text="/stats")
    assert "Доходы: 1 600.00 ₽" in session.calls[-1].text
    assert "Доходы: 50.00 €" in session.calls[-1].text
    await press("Доходы")
    assert "Итого · EUR · 50.00 €" in session.calls[-1].text
    assert "Итого · RUB · 1 600.00 ₽" in session.calls[-1].text
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_income_summary_filters_pagination_and_back(
    telegram, monkeypatch
):
    session, send, _ = telegram
    monkeypatch.setattr(receipt_router, "HISTORY_LIMIT", 1)
    card = await db.add_card(1, "Основная", "1234", "")
    common = dict(
        user_id=1,
        kind="income",
        amount=100,
        currency="RUB",
        purchase_date=date(2026, 10, 31),
        card_id=card.id,
    )
    older = await db.add_transaction(merchant="Первое поступление", **common)
    await db.add_transaction(merchant="Второе поступление", **common)
    for merchant, overrides in (
        ("Другая валюта", {"currency": "EUR"}),
        ("Без карты", {"card_id": None}),
        ("Вне периода", {"purchase_date": date(2026, 9, 1)}),
        ("Свой перевод", {"kind": "own_transfer"}),
        ("Чужое поступление", {"user_id": 2, "card_id": None}),
    ):
        await db.add_transaction(merchant=merchant, **(common | overrides))
    await stats.set_option(
        1,
        "stats_view",
        {
            "period": "7",
            "currency": "RUB",
            "card_id": card.id,
            "category": "Продукты",
            "merchant": "Кофейня",
        },
    )

    def buttons():
        return {
            item.text: item.callback_data
            for row in session.calls[-1].reply_markup.inline_keyboard
            for item in row
        }

    await send(text="/stats")
    screen = next(reversed(session.messages))[1]
    assert "Доходы: 200.00 ₽" in session.calls[-1].text
    await send(callback=buttons()["Доходы"], screen=screen)
    assert "Итого · RUB · 200.00 ₽" in session.calls[-1].text
    assert session.calls[-1].text.splitlines()[0].endswith("1/2")
    assert "Карта · Основная" in session.calls[-1].text
    assert any("Второе поступление" in label for label in buttons())

    await send(callback=buttons()["Раньше →"], screen=screen)
    assert session.calls[-1].text.splitlines()[0].endswith("2/2")
    income_button = next(
        value for label, value in buttons().items() if "Первое" in label
    )
    assert TxAction.unpack(income_button).tx_id == older.id
    await send(callback=income_button, screen=screen)
    assert "Первое поступление" in session.calls[-1].text
    await send(callback=buttons()["← К списку"], screen=screen)
    assert session.calls[-1].text.splitlines()[0].endswith("2/2")
    await send(callback=buttons()["← К сводке"], screen=screen)
    assert isinstance(session.calls[-1], EditMessageText)
    assert "Доходы: 200.00 ₽" in session.calls[-1].text


@pytest.mark.asyncio
async def test_failed_recognition_can_retry_same_source(
    telegram, model, monkeypatch
):
    session, send, _ = telegram
    recognize = graph.receipt_graph.ainvoke
    monkeypatch.setattr(
        graph.receipt_graph, "ainvoke", AsyncMock(side_effect=RuntimeError)
    )
    await send(text="Тест 100 ₽ 31.10.2026", source_id=90)
    assert "недоступен" in session.calls[-1].text
    assert not await db.get_source_transaction(1, chat_id=1, message_id=90)
    monkeypatch.setattr(graph.receipt_graph, "ainvoke", recognize)
    action, screen = latest_button(session, "Повторить распознавание")
    await send(callback=action, screen=screen)
    assert "Лавка Берёза" in session.calls[-1].text
    assert len(await db.get_last_transactions(1, 10)) == 1


@pytest.mark.asyncio
async def test_mvp_without_settings_adopts_version(tmp_path, monkeypatch):
    path = tmp_path / "mvp.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(db_engine, "engine", engine)
    try:
        # Simulate the pre-versioning schema before anyone opened analytics.
        await db_engine.init_db()
        async with engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE analysis_settings")
            await conn.exec_driver_sql("PRAGMA user_version=0")
        await db_engine.init_db()
        await stats.set_option(1, "advice:example", {"actions": []})
        first = path.read_bytes()
        await db_engine.init_db()
        assert path.read_bytes() == first
        assert await stats.get_options(1, snapshot="advice:example") == {
            "advice:example": {"actions": []}
        }
        with closing(sqlite3.connect(path)) as db_file:
            assert db_file.execute("PRAGMA user_version").fetchone() == (
                SCHEMA_VERSION,
            )
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("ddl", "error"),
    [
        ("PRAGMA user_version=99", "99 не поддерживается"),
        ("CREATE TABLE transactions (id INTEGER PRIMARY KEY)", "структура"),
    ],
)
@pytest.mark.asyncio
async def test_unrecognized_schema_preserved(
    tmp_path, monkeypatch, ddl, error
):
    path = tmp_path / "invalid.db"
    with closing(sqlite3.connect(path)) as db_file:
        db_file.executescript(ddl)
    original = path.read_bytes()
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(db_engine, "engine", engine)
    try:
        with pytest.raises(SchemaError, match=error):
            await db_engine.init_db()
        assert path.read_bytes() == original
    finally:
        await engine.dispose()


def latest_button(session, label):
    call = session.calls[-1]
    result = next(
        item.callback_data
        for row in call.reply_markup.inline_keyboard
        for item in row
        if item.text == label
    )
    screen = (
        call.message_id
        if isinstance(call, EditMessageText)
        else next(reversed(session.messages))[1]
    )
    return result, screen


@pytest.mark.asyncio
async def test_manual_revision_survives_navigation_and_is_searchable(
    telegram, model
):
    session, send, _ = telegram

    async def press(label):
        action, screen = latest_button(session, label)
        await send(callback=action, screen=screen)

    await send(text="/start")
    await press("Добавить вручную")
    await send(text="Кофейня 350 ₽ сегодня")
    await send(text="Кофейня 450 ₽ сегодня")
    assert "−450 ₽" in session.calls[-1].text
    await send(text="Аналитика")
    await send(text="Операции")
    await press("Продолжить черновик")
    assert "−450 ₽" in session.calls[-1].text
    await press("Сохранить")
    [tx] = await db.get_last_transactions(1, 10)
    assert tx.amount_minor == 45000
    assert "manual_draft" not in await stats.get_options(1)
    await send(text="/history")
    await press("Поиск по магазину")
    await send(text="КОФЕЙНЯ")
    assert "Поиск · КОФЕЙНЯ" in session.calls[-1].text
    result = next(
        button.text
        for row in session.calls[-1].reply_markup.inline_keyboard
        for button in row
        if "−450 ₽" in button.text
    )
    await press(result)
    await press("← К списку")
    assert "Поиск · КОФЕЙНЯ" in session.calls[-1].text
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_card_steps_cashback_and_confirmed_removal(telegram):
    session, send, _ = telegram

    async def press(label):
        action, screen = latest_button(session, label)
        await send(callback=action, screen=screen)

    await send(text="/cards")
    await press("Добавить карту")
    await send(text="Тестовая карта")
    stale, old_screen = latest_button(session, "Пропустить")
    await send(text="1234")
    await send(callback=stale, screen=old_screen)
    assert "уже завершён" in session.calls[-1].text
    [card] = await db.get_cards(1)
    assert card.last4 == "1234"
    await send(text="/cards")
    await press("Тестовая карта •• 1234")
    await press("Настроить кэшбэк")
    await press("RUB")
    await press("Продукты")
    await send(text="5 1000")
    assert "Продукты · RUB · 5% · до 1000" in session.calls[-1].text
    await stats.set_option(
        1, "stats_view", {"period": "month", "card_id": card.id}
    )
    await press("Удалить карту")
    stale, screen = latest_button(session, "Удалить карту")
    await press("Отмена")
    await press("Удалить карту")
    confirm, screen = latest_button(session, "Удалить карту")
    await send(callback=stale, screen=screen)
    assert await db.get_cards(1)
    await send(callback=confirm, screen=screen)
    assert not await db.get_cards(1)
    options = await stats.get_options(1)
    assert options["cashback_rules"] == []
    assert options["stats_view"] == {"period": "month"}
    new_card = await db.add_card(1, "Новая карта", None, "")
    assert new_card.id > card.id


@pytest.mark.asyncio
async def test_version_one_upgrade_preserves_rows_and_clears_stale_cards(
    tmp_path, monkeypatch
):
    from sqlalchemy.dialects.sqlite import dialect
    from sqlalchemy.schema import CreateIndex, CreateTable
    from finfly.db.models import Base

    path = tmp_path / "version-one.db"
    with closing(sqlite3.connect(path)) as old:
        old.execute("PRAGMA foreign_keys=ON")
        for table in Base.metadata.sorted_tables:
            sql = str(CreateTable(table).compile(dialect=dialect()))
            old.execute(sql.replace(" AUTOINCREMENT", ""))
            for index in table.indexes:
                old.execute(str(CreateIndex(index).compile(dialect=dialect())))
        old.execute(
            "INSERT INTO cards(id, user_id, name, cashback) "
            "VALUES (7, 1, 'Карта', '')"
        )
        old.execute(
            """INSERT INTO transactions(
            id, user_id, card_id, merchant, amount_minor, currency, kind,
            description, items, raw_text, edited_fields, category_edited,
            processing_time
            ) VALUES (9, 1, 7, 'Кофейня', 100, 'RUB', 'expense',
            '', '[]', '', '[]', 0, 0)"""
        )
        old.executemany(
            "INSERT INTO analysis_settings(user_id, name, value) "
            "VALUES (1, ?, ?)",
            [
                ("stats_view", '{"card_id":8,"period":"month"}'),
                ("cashback_rules", '[{"card_id":8}]'),
                ("ack:10", "true"),
            ],
        )
        old.execute("PRAGMA user_version=1")
        old.commit()

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    monkeypatch.setattr(db_engine, "engine", engine)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await db_engine.init_db()
        assert await stats.get_options(1) == {
            "stats_view": {"period": "month"},
            "cashback_rules": [],
        }
        with closing(sqlite3.connect(path)) as upgraded:
            assert upgraded.execute("PRAGMA user_version").fetchone() == (
                SCHEMA_VERSION,
            )
            assert (
                upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
            )
            assert upgraded.execute(
                "SELECT id, card_id FROM transactions"
            ).fetchall() == [(9, 7)]
            upgraded.execute("DELETE FROM transactions")
            upgraded.execute("DELETE FROM cards")
            new = upgraded.execute(
                "INSERT INTO cards(user_id, name, cashback) "
                "VALUES (1, 'Новая', '')"
            )
            assert new.lastrowid > 7
    finally:
        await engine.dispose()


async def press_button(telegram, label):
    session, send, _ = telegram
    action, screen = latest_button(session, label)
    await send(callback=action, screen=screen)


@pytest.mark.asyncio
async def test_kp3_bank_to_summary_and_export(telegram, model):
    """Итоги после каждого сообщения из сценария защиты."""
    session, send, _ = telegram
    steps = [
        ("Зачисление стипендии 5000 RUB", "5 000", "0", "5 000"),
        ("Входящий перевод от Ивана 1000 RUB", "6 000", "0", "6 000"),
        ("Покупка 400 RUB Пятёрочка", "6 000", "400", "5 600"),
        ("Перевод между своими счетами 700 RUB", "6 000", "400", "5 600"),
        ("Возврат 100 RUB Пятёрочка", "6 000", "300", "5 700"),
    ]
    for text, income, expenses, balance in steps:
        await send(text=text + " 31.10.2026")
        await send(text="Аналитика")
        report = session.calls[-1].text
        assert f"Доходы: {income}.00 ₽" in report
        assert f"Расходы с учётом возвратов: {expenses}.00 ₽" in report
        assert f"Разница: +{balance}.00 ₽" in report
    assert "Средний чек покупок: 400.00 ₽" in report
    assert "Возвращено: 100.00 ₽" in report
    assert len(await db.get_last_transactions(1, 10)) == 5
    await send(text="Покупка 999 RUB Чужой 31.10.2026", user=2)
    await send(text="/export csv")
    export = session.calls[-1]
    assert isinstance(export, SendDocument)
    csv_text = export.document.data.decode("utf-8-sig")
    rows = list(csv.reader(csv_text.splitlines(), delimiter=";"))
    assert [row[4] for row in rows[1:]] == ["400.00", "-100.00"]
    assert "Чужой" not in csv_text
    await send(text="/export xlsx")
    from openpyxl import load_workbook

    book = load_workbook(BytesIO(session.calls[-1].document.data))
    assert book.active.max_row == 3
    assert book.active["E2"].value == 400
    assert book.active["E3"].value == -100
    book.close()
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_kp3_reclassify_transfer_and_delete_purchase(
    telegram, model, monkeypatch
):
    from finfly.services.agents import recommender

    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: False)
    session, send, _ = telegram
    await send(text="Стипендия 5000 RUB 31.10.2026")
    await send(text="Покупка 400 RUB Лавка 31.10.2026")
    purchase, purchase_screen = latest_button(session, "Изменить")
    await send(text="Покупка 1000 RUB Иван 31.10.2026")
    change, screen = latest_button(session, "Изменить")
    await send(text="Аналитика")
    assert "Разница: +3 600.00 ₽" in session.calls[-1].text
    await send(text="Советы")
    old, origin = latest_button(session, "Почему?")
    await send(callback=change, screen=screen)
    await press_button(telegram, "Тип")
    await press_button(telegram, "Доход")
    await send(text="Аналитика")
    assert "Разница: +5 600.00 ₽" in session.calls[-1].text
    await send(callback=old, screen=origin)
    assert "устарел" in session.calls[-1].text
    await press_button(telegram, "Обновить")
    await press_button(telegram, "Почему?")
    assert "400.00 ₽" in session.calls[-1].text
    assert "1 400.00 ₽" not in session.calls[-1].text
    await send(callback=purchase, screen=purchase_screen)
    await press_button(telegram, "Удалить")
    await press_button(telegram, "Удалить окончательно")
    await send(text="Аналитика")
    assert "Разница: +6 000.00 ₽" in session.calls[-1].text
    await send(text="Советы")
    assert "нет расходов" in session.calls[-1].text
    assert "last_advice" not in await stats.get_options(1)
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_kp3_photo_correction_moves_month_and_counts_once(
    telegram, model, monkeypatch
):
    session, send, _ = telegram
    model.side_effect = lambda *args: parsed(
        merchant="УДО", total="400.00", date="2026-11-01"
    )
    extract = AsyncMock(
        return_value=SimpleNamespace(
            text="Чек\nУДО\nДата 01.11.2026\nИтого 400.00 RUB"
        )
    )
    monkeypatch.setattr(ocr, "ask", extract)
    monkeypatch.setattr(ocr, "upload_image", AsyncMock(return_value="file"))
    await send(document=document(), source_id=201)
    await send(document=document(), source_id=202)
    assert "УДО" in session.calls[-1].text
    extract.assert_awaited_once()
    assert session.downloads == 1
    change, screen = latest_button(session, "Изменить")
    await stats.set_option(1, "stats_view", {"period": "month"})
    await send(text="Аналитика")
    assert "Расходы с учётом возвратов: 400.00 ₽" in session.calls[-1].text
    await send(callback=change, screen=screen)
    await press_button(telegram, "Название")
    await send(text="Пятёрочка")
    await press_button(telegram, "Изменить")
    await press_button(telegram, "Дата")
    await send(text="28.10.2026")
    [saved] = await db.get_last_transactions(1, 10)
    assert saved.merchant == "Пятёрочка"
    assert saved.purchase_date == date(2026, 10, 28)
    assert set(saved.edited_fields) == {"merchant", "purchase_date"}
    await send(text="Аналитика")
    assert "Покупок: 0" in session.calls[-1].text
    await press_button(telegram, "Период")
    await press_button(telegram, "Прошлый месяц")
    assert "Пятёрочка: 400.00 ₽" in session.calls[-1].text
    await send(text="/metrics")
    assert "С ручной правкой: 1" in session.calls[-1].text
    assert "Без ручной правки: 0 из 1" in session.calls[-1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["question", "preference"])
@pytest.mark.parametrize(
    "section,expected",
    [
        ("Ещё", "Ещё"),
        ("Аналитика", "Доходы и расходы"),
        ("Операции", "Операции"),
        ("Советы", "нет расходов"),
        ("📊 Сводка", "Доходы и расходы"),
        ("🧾 История", "Операции"),
        ("💡 Рекомендации", "нет расходов"),
        ("💳 Мои карты", "Карт пока нет"),
    ],
)
async def test_kp3_advice_input_yields_to_menu(
    telegram, model, start, section, expected
):
    session, send, state = telegram
    if start == "question":
        await send(text="/ask")
    else:
        await send(text="/preferences")
        await press_button(telegram, "Изменить пожелания")
    assert await state().get_state() == "AdviceInput:" + start
    await send(text=section)
    assert expected in session.calls[-1].text
    assert await state().get_state() is None
    assert "preferences" not in await stats.get_options(1)
    assert not await db.get_last_transactions(1, 10)
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_kp3_settings_navigation_preserves_filters_and_owner(telegram):
    session, send, state = telegram
    view = {"period": "7", "currency": "RUB", "category": "Продукты"}
    await stats.set_option(1, "stats_view", view)
    await send(text="/start")
    menu = next(
        call.reply_markup
        for call in session.calls
        if getattr(call, "reply_markup", None)
        and hasattr(call.reply_markup, "keyboard")
    )
    assert [b.text for row in menu.keyboard for b in row] == [
        "Операции",
        "Аналитика",
        "Советы",
        "Ещё",
    ]
    await send(text="Ещё")
    await press_button(telegram, "Настройки")
    await press_button(telegram, "Часовой пояс")
    await send(text="+03:00")
    assert await state().get_state() is None
    await send(text="Ещё")
    await press_button(telegram, "Настройки")
    await press_button(telegram, "Данные и конфиденциальность")
    await press_button(telegram, "Удалить мои данные")
    await press_button(telegram, "Отмена")
    await press_button(telegram, "К настройкам")
    assert "UTC+03:00" in session.calls[-1].text
    await press_button(telegram, "Назад")
    await press_button(telegram, "Назад")
    assert "Валюта: RUB" in session.calls[-1].text
    assert (await stats.get_options(1))["stats_view"] == view
    assert await stats.get_options(2) == {}


@pytest.mark.asyncio
async def test_kp3_refresh_after_model_outage(telegram, monkeypatch):
    from finfly.services.agents import llm, recommender

    session, send, _ = telegram
    receipt = await db.add_transaction(
        user_id=1,
        merchant="Бистро",
        amount_minor=25000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 31),
    )
    ask = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(llm, "ask", ask)
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: True)
    await send(text="Советы")
    assert "расчётные подсказки" in session.calls[-1].text
    original, screen = latest_button(session, "Почему?")
    refresh, _ = latest_button(session, "Обновить")
    await send(text="Советы")
    ask.assert_awaited_once()
    await db.update_transaction(1, receipt.id, amount_minor=33300)
    await send(callback=refresh, screen=screen)
    assert ask.await_count == 2
    assert isinstance(session.calls[-1], EditMessageText)
    assert session.calls[-1].message_id == screen
    await press_button(telegram, "Почему?")
    assert "333.00 ₽" in session.calls[-1].text
    await send(callback=original, screen=screen)
    assert "устарел" in session.calls[-1].text
    assert "250.00 ₽" not in session.calls[-1].text
    assert (
        sum(
            "в GigaChat" in c.text
            for c in session.calls
            if isinstance(c, SendMessage)
        )
        == 1
    )


@pytest.mark.asyncio
async def test_kp3_langgraph_clarification_from_summary(telegram, model):
    """validate → SQLite → сводка → исправление → повтор той же доставки."""
    from finfly.services.agents import recommender

    session, send, _ = telegram
    source = receipts.ReceiptSource(1, 25, "uncertain")
    model.side_effect = lambda *args: parsed(total="")
    text = "Лавка Берёза 31.10.2026"
    tx = await receipts.process_receipt(1, text=text, source=source)
    assert missing_fields(tx) == ["amount"]
    assert await recommender.generate_advice(1) is None
    await db.add_transaction(
        user_id=2, merchant="Чужой чек", purchase_date=tx.purchase_date
    )
    await send(text="/stats")
    assert "Покупок: 0" in session.calls[-1].text
    assert "без суммы, валюты или типа в истории: 1" in session.calls[-1].text
    action, screen = latest_button(session, "Уточнить операции")
    await send(callback=action, screen=screen)
    assert session.calls[-1].text.startswith("Нужно уточнить")
    records = [
        item.callback_data
        for row in session.calls[-1].reply_markup.inline_keyboard
        for item in row
        if "Лавка Берёза" in item.text
    ]
    assert len(records) == 1
    await send(callback=records[0], screen=screen)
    action, screen = latest_button(session, "Ввести сумму")
    await send(callback=action, screen=screen)
    await send(text="1 234,56")
    saved = await receipts.process_receipt(1, text=text, source=source)
    assert saved.id == tx.id and saved.amount_minor == 123456
    assert saved.edited_fields == ["amount"]
    model.assert_awaited_once()
    await send(text="/stats")
    summary = session.calls[-1]
    assert "Покупок: 1" in summary.text
    assert "Расходы с учётом возвратов: 1 234.56 ₽" in summary.text
    assert "без суммы" not in summary.text
    assert not any(
        item.text == "Уточнить операции"
        for row in summary.reply_markup.inline_keyboard
        for item in row
    )
    facts = await recommender._advice_inputs(1, {})
    assert facts.purchases == 1
    await send(text="/metrics")
    assert "С ручной правкой: 1" in session.calls[-1].text

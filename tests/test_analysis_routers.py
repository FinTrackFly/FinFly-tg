import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.filters import CommandObject
from aiogram.types import Message
from finfly.db.requests import add_transaction, update_transaction
from finfly.routers.user import stats as sr
from finfly.routers.user import advice as ar
from finfly.services import stats as s
from test_analysis import tx


@pytest.fixture(autouse=True)
def no_navigation_throttle(monkeypatch):
    monkeypatch.setattr(sr, "allow_action", lambda *args, **kwargs: True)


def message(user=1):
    value = AsyncMock(spec=Message)
    value.from_user = SimpleNamespace(id=user)
    value.chat = SimpleNamespace(id=user)
    value.bot = object()
    value.answer = AsyncMock(return_value=AsyncMock())
    value.answer_document = AsyncMock()
    return value


@pytest.mark.asyncio
async def test_callbacks_cannot_access_another_user(database):
    msg = message()
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=2), message=msg, answer=AsyncMock()
    )
    await sr.analysis_action(
        cb, sr.AnalysisAction(owner=1, action="csv"), AsyncMock()
    )
    msg.answer_document.assert_not_awaited()
    assert "другому" in cb.answer.await_args.args[0]
    await ar.advice_action(
        cb, ar.AdviceAction(owner=1, action="why", value="x"), AsyncMock()
    )
    msg.answer.assert_not_awaited()


@pytest.mark.asyncio
async def test_parallel_requests_single_user_and_other_users(monkeypatch):
    entered = asyncio.Event()
    second_entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def slow(msg, uid, token, **kwargs):
        calls.append(uid)
        if uid == 2:
            second_entered.set()
        entered.set()
        await release.wait()

    monkeypatch.setattr(ar, "produce_advice", slow)
    msg = message()
    first = asyncio.create_task(ar.run_advice(msg, 1))
    await entered.wait()
    await ar.run_advice(msg, 1)
    second = asyncio.create_task(ar.run_advice(message(2), 2))
    await asyncio.wait_for(second_entered.wait(), timeout=2)
    assert calls == [1, 2]
    release.set()
    await asyncio.gather(first, second)
    assert not ar.pending_advice
    assert "уже готовится" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_cancel_and_stale_cancel_button(monkeypatch):
    entered = asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ar, "produce_advice", slow)
    msg = message()
    first = asyncio.create_task(ar.run_advice(msg, 1))
    await entered.wait()
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    await ar.advice_action(
        cb, ar.AdviceAction(owner=1, action="cancel", value="old"), AsyncMock()
    )
    assert not ar.pending_advice[1][0].done()
    await ar.cancel_advice(msg)
    await first
    assert not ar.pending_advice


@pytest.mark.asyncio
async def test_details_paginate_and_top_currencies(database, monkeypatch):
    rows = [tx(i, day=date(2026, 10, 20), amount=i) for i in range(1, 12)] + [
        tx(99, currency="USD", day=date(2026, 10, 20), transfer=True)
    ]
    monkeypatch.setattr(sr, "load_transactions", AsyncMock(return_value=rows))
    monkeypatch.setattr(sr, "get_cards", AsyncMock(return_value=[]))
    await s.set_option(1, "stats_view", {"period": "all"})
    msg = message()
    await sr.report(msg, 1, "details", "0")
    text = msg.answer.await_args.args[0]
    assert (
        "страница 1/2" in text and "11.00 ₽" in text and "3.00 ₽" not in text
    )
    top = sr.build_top_text(rows)
    assert "USD" not in top and "11.00 ₽" in top and "6.00 ₽" not in top


@pytest.mark.asyncio
async def test_typed_receipts_in_summary_top_and_metrics(
    database, monkeypatch
):
    rows = [
        tx(1, amount=5000, operation_type="income", merchant="Стипендия"),
        tx(2, amount=-400, operation_type="expense", merchant="Пятёрочка"),
        tx(
            3, amount=800, operation_type="transfer_out", merchant="Получатель"
        ),
        tx(4, amount=9999, operation_type="income", user=2),
    ]
    rows[0].edited_fields = []
    rows[1].edited_fields = ["merchant", "purchase_date"]
    monkeypatch.setattr(sr, "load_transactions", AsyncMock(return_value=rows))
    monkeypatch.setattr(sr, "get_cards", AsyncMock(return_value=[]))
    await s.set_option(1, "stats_view", {"period": "all"})
    msg = message()
    await sr.show_stats(msg, 1)
    summary = msg.answer.await_args.args[0]
    assert (
        "Доходы: 5 000.00 ₽" in summary and "Разница: +3 800.00 ₽" in summary
    )
    assert "Расходы с учётом возвратов: 1 200.00 ₽" in summary
    await sr.report(msg, 1, "top")
    top = msg.answer.await_args.args[0]
    assert "Пятёрочка: 400.00 ₽" in top
    assert "Стипендия" not in top and "Получатель" not in top
    await sr.report(msg, 1, "metrics")
    metrics = msg.answer.await_args.args[0]
    assert (
        "Операций: 3" in metrics
        and "Без ручной правки: 1 из 2 чеков (50%)" in metrics
    )


@pytest.mark.asyncio
async def test_edited_receipt_moves_to_new_month_in_reports(
    database, monkeypatch
):
    monkeypatch.setattr(s, "utc_now", lambda: datetime(2026, 11, 29, 12))
    receipt = await add_transaction(
        user_id=1,
        merchant="УДО",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 11, 9),
    )
    msg = message()
    await s.set_option(1, "stats_view", {"period": "month"})
    await sr.report(msg, 1, "top")
    assert "09.11.2026 — УДО: 400.00 ₽" in msg.answer.await_args.args[0]

    await update_transaction(
        1, receipt.id, merchant="Пятёрочка", purchase_date=date(2026, 10, 28)
    )
    await sr.report(msg, 1, "top")
    assert "Покупок за выбранный период нет" in msg.answer.await_args.args[0]
    await sr.cmd_stats(msg, AsyncMock())
    assert "Покупок: 0" in msg.answer.await_args.args[0]
    await sr.report(msg, 1, "metrics")
    assert "Операций: 1" in msg.answer.await_args.args[0].splitlines()

    await s.set_option(1, "stats_view", {"period": "previous_month"})
    await sr.cmd_stats(msg, AsyncMock())
    summary = msg.answer.await_args.args[0]
    assert "Покупок: 1" in summary
    assert "Расходы с учётом возвратов: 400.00 ₽" in summary
    await sr.report(msg, 1, "top")
    assert "28.10.2026 — Пятёрочка: 400.00 ₽" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_metrics_count_two_corrections_on_one_receipt(
    database, monkeypatch
):
    receipt = tx(amount=400, merchant="УДО", day=date(2026, 11, 9))
    receipt.edited_fields = []
    foreign = tx(2, user=2)
    foreign.edited_fields = []
    monkeypatch.setattr(s, "utc_now", lambda: datetime(2026, 11, 29, 12))
    monkeypatch.setattr(
        sr, "load_transactions", AsyncMock(return_value=[receipt, foreign])
    )
    await s.set_option(1, "stats_view", {"period": "month"})
    msg, state = message(), AsyncMock()
    command = CommandObject(command="metrics")
    await sr.report_command(msg, command, state)
    assert (
        "Без ручной правки: 1 из 1 чека (100%)"
        in msg.answer.await_args.args[0]
    )

    receipt.merchant = "Пятёрочка"
    receipt.purchase_date = date(2026, 10, 28)
    receipt.edited_fields = ["merchant", "purchase_date"]
    await sr.report_command(msg, command, state)
    text = msg.answer.await_args.args[0]
    assert (
        "Операций: 1" in text and "Без ручной правки: 0 из 1 чека (0%)" in text
    )


@pytest.mark.asyncio
async def test_export_uses_selected_filters_and_owner(database, monkeypatch):
    rows = [tx(1), tx(2, user=2), tx(3, currency="USD")]
    monkeypatch.setattr(sr, "load_transactions", AsyncMock(return_value=rows))
    monkeypatch.setattr(sr, "get_cards", AsyncMock(return_value=[]))
    await s.set_option(1, "stats_view", {"period": "all", "currency": "RUB"})
    msg = message()
    await sr.report(msg, 1, "csv")
    file = msg.answer_document.await_args.args[0]
    content = file.data.decode("utf-8-sig")
    assert len(content.splitlines()) == 2
    assert "USD" not in content


@pytest.mark.asyncio
async def test_settings_persist_category_and_reset(database, monkeypatch):
    monkeypatch.setattr(
        sr, "load_transactions", AsyncMock(return_value=[tx()])
    )
    monkeypatch.setattr(sr, "get_cards", AsyncMock(return_value=[]))
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=message(), answer=AsyncMock()
    )
    await sr.analysis_action(
        cb,
        sr.AnalysisAction(
            owner=1, action="cat", value=s.stable_key("Продукты")
        ),
        AsyncMock(),
    )
    assert (await s.get_options(1))["stats_view"]["category"] == "Продукты"
    await sr.analysis_action(
        cb, sr.AnalysisAction(owner=1, action="reset"), AsyncMock()
    )
    assert "category" not in (await s.get_options(1))["stats_view"]


def test_all_menu_buttons_fit_telegram_callback_limit():
    user_id = 999999999999
    result = ar.AdviceResult("Совет", [{"id": "a0"}], "a" * 64, "general")
    for menu in (
        *(sr.menu(user_id, section) for section in sr.SECTIONS),
        sr.export_menu(user_id),
        ar.result_menu(user_id, result),
        ar.more_menu(user_id, result.button_token),
    ):
        for row in menu.inline_keyboard:
            for button in row:
                assert len(button.callback_data.encode()) <= 64


@pytest.mark.asyncio
async def test_real_dispatcher_routes_analysis_before_receipt_parser(
    database, monkeypatch, detached_routers
):
    from aiogram import Bot, Dispatcher
    from aiogram.client.session.base import BaseSession
    from aiogram.methods import (
        SendMessage,
        SendChatAction,
        SendDocument,
        EditMessageText,
        AnswerCallbackQuery,
    )
    from aiogram.types import Update, User, Chat, CallbackQuery
    from finfly.db.models import Transaction
    from finfly.routers.user.main import register_user_handlers

    class Session(BaseSession):
        def __init__(self):
            super().__init__()
            self.sent = []

        async def make_request(self, bot, method, timeout=None):
            self.sent.append(method)
            if isinstance(method, (SendChatAction, AnswerCallbackQuery)):
                return True
            if isinstance(method, EditMessageText):
                return True
            if isinstance(method, SendDocument):
                return Message(
                    message_id=len(self.sent),
                    date=datetime(2026, 11, 1),
                    chat=Chat(id=int(method.chat_id), type="private"),
                    caption=method.caption,
                ).as_(bot)
            if isinstance(method, SendMessage):
                return Message(
                    message_id=len(self.sent),
                    date=datetime(2026, 11, 1),
                    chat=Chat(id=int(method.chat_id), type="private"),
                    text=method.text,
                ).as_(bot)
            raise AssertionError(
                f"Unexpected Telegram call: {type(method).__name__}"
            )

        async def close(self):
            pass

        async def stream_content(self, *args, **kwargs):
            yield b""

    async with database() as db:
        db.add_all(
            [
                Transaction(
                    id=1,
                    user_id=1,
                    merchant="Свой магазин",
                    amount_minor=10000,
                    kind="expense",
                    currency="RUB",
                    category="Продукты",
                    card_id=None,
                    purchase_date=date(2026, 10, 20),
                ),
                Transaction(
                    id=2,
                    user_id=2,
                    merchant="Чужой магазин",
                    amount_minor=99900,
                    kind="expense",
                    currency="RUB",
                    category="Продукты",
                    card_id=None,
                    purchase_date=date(2026, 10, 20),
                ),
            ]
        )
        await db.commit()
    session = Session()
    bot = Bot("123456:TEST_ONLY_NO_NETWORK", session=session)
    dispatcher = Dispatcher()
    register_user_handlers(dispatcher)
    for index, command in enumerate(
        (
            "/stats",
            "/compare",
            "/subscriptions",
            "/security",
            "/analysis",
            "/daily",
            "/weekly",
            "/top",
            "/details",
            "/chart",
            "/categories",
            "/export csv",
            "/export xlsx",
            "/forecast",
            "/metrics",
            "/preferences",
        ),
        1,
    ):
        event = Message(
            message_id=index,
            date=datetime(2026, 11, 1),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="Test"),
            text=command,
        )
        await dispatcher.feed_update(
            bot, Update(update_id=index, message=event)
        )
    texts = "\n".join(
        method.text
        for method in session.sent
        if isinstance(method, SendMessage)
    )
    assert "100.00 ₽" in texts
    assert "Чужой магазин" not in texts and "999.00" not in texts
    assert "Вероятные подписки" in texts and "Проверка операций" in texts
    assert "/analysis_cancel" in texts
    context = dispatcher.fsm.get_context(bot=bot, chat_id=1, user_id=1)
    update_id = 100

    async def tap(action="", value="", owner=1, actor=1, data=None):
        nonlocal update_id
        update_id += 1
        callback = CallbackQuery(
            id=str(update_id),
            from_user=User(id=actor, is_bot=False, first_name="Test"),
            chat_instance="test",
            data=data
            or sr.AnalysisAction(
                owner=owner, action=action, value=value
            ).pack(),
            message=Message(
                message_id=99,
                date=datetime(2026, 11, 1),
                chat=Chat(id=1, type="private"),
            ),
        )
        await dispatcher.feed_update(
            bot, Update(update_id=update_id, callback_query=callback)
        )

    async def submit(text):
        nonlocal update_id
        update_id += 1
        event = Message(
            message_id=update_id,
            date=datetime(2026, 11, 1),
            chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="Test"),
            text=text,
        )
        await dispatcher.feed_update(
            bot, Update(update_id=update_id, message=event)
        )

    def visible_buttons():
        return {
            button.text: button.callback_data
            for row in session.sent[-1].reply_markup.inline_keyboard
            for button in row
        }

    async def press(label):
        await tap("unused", data=visible_buttons()[label])

    await tap("dates")
    assert await context.get_state() == sr.AnalysisInput.dates.state
    await tap("choose", "category")
    assert await context.get_state() is None
    await tap("dates")
    await tap("unused", data=sr.StatsPeriod(days=7).pack())
    assert await context.get_state() is None
    await tap("search")
    await submit("Свой")
    assert (await s.get_options(1))["stats_view"]["merchant"] == "Свой"
    await tap("unfilter", "merchant")
    assert "merchant" not in (await s.get_options(1))["stats_view"]
    await tap("details", "bad")
    assert "Страница должна быть" in session.sent[-1].text
    await tap("card", "bad")
    assert "ID должен быть" in session.sent[-1].text
    await tap("timezone")
    await submit("+03:00")
    assert (await s.get_options(1))["timezone"] == "+03:00"
    await tap("dates")
    await submit("2026-10-01 2026-10-31")
    assert (await s.get_options(1))["stats_view"]["period"] == "custom"
    assert await context.get_state() is None
    previous = await s.get_options(1)
    await tap("period", "all", actor=2)
    assert "другому пользователю" in session.sent[-1].text
    assert await s.get_options(1) == previous

    await submit(sr.BTN_STATS)
    home = ["Период", "Фильтры", "Отчёты", "Ещё"]
    assert list(visible_buttons()) == home
    await press("Фильтры")
    await press("Валюта")
    await press("RUB")
    assert list(visible_buttons()) == home
    await press("Отчёты")
    assert {
        "График",
        "Сравнить",
        "Крупнейшие покупки",
    } <= visible_buttons().keys()
    await press("Крупнейшие покупки")
    assert "Свой магазин: 100.00 ₽" in session.sent[-1].text
    await press("Назад")
    await press("Экспорт")
    await press("CSV")
    assert isinstance(session.sent[-1], SendDocument)
    await press("Назад")
    assert "Excel" in visible_buttons()
    await press("Назад")
    await press("Назад")
    await press("Ещё")
    assert {
        "Подписки",
        "Условия кэшбэка",
        "Часовой пояс",
    } <= visible_buttons().keys()
    await press("Метрики")
    await press("Назад")
    await press("Назад")
    assert list(visible_buttons()) == home
    view = (await s.get_options(1))["stats_view"]
    assert view == {**previous["stats_view"], "currency": "RUB"}
    summary = session.sent[-1].text
    assert "01.10.2026 — 31.10.2026" in summary and "Валюта: RUB" in summary
    await press("Фильтры")
    await press("Сбросить валюту")
    assert list(visible_buttons()) == home
    assert (await s.get_options(1))["stats_view"] == previous["stats_view"]
    assert "01.10.2026 — 31.10.2026" in session.sent[-1].text

    from finfly.services.agents import recommender

    monkeypatch.setattr(recommender, "utc_now", s.utc_now)
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: False)
    monkeypatch.setattr(
        ar, "generate_advice", AsyncMock(wraps=ar.generate_advice)
    )
    await tap("dates")
    await submit(ar.BTN_ADVICE)
    assert await context.get_state() is None
    assert list(visible_buttons()) == [
        "Почему?",
        "Задать вопрос",
        "Обновить",
        "Настроить",
    ]
    old_why = visible_buttons()["Почему?"]
    assert "Продукты" in session.sent[-1].text
    assert "100.00 ₽" not in session.sent[-1].text
    await press("Почему?")
    assert "100.00 ₽" in session.sent[-1].text
    await press("Назад")
    assert not ar.generate_advice.await_args.kwargs["force"]
    await press("Настроить")
    await press("Выбрать цель")
    await press("Назад")
    await press("Мои предпочтения")
    await press("Изменить пожелания")
    await press("Назад")
    assert await context.get_state() is None
    await press("Назад")
    await press("Подробнее")
    assert "100.00 ₽" in session.sent[-1].text
    await press("Настроить")
    await press("Полезно 👍")
    assert (await s.get_options(1))["feedback:last"]["rating"] == "up"
    await press("Назад")
    await press("Задать вопрос")
    assert await context.get_state() == ar.AdviceInput.question.state
    await submit("Что изменилось?")
    assert await context.get_state() is None
    assert (
        ar.generate_advice.await_args.kwargs["question"] == "Что изменилось?"
    )
    await update_transaction(1, 1, kind="own_transfer")
    await tap("unused", data=old_why)
    assert "устарел" in session.sent[-1].text
    assert "100.00 ₽" not in session.sent[-1].text
    assert (await s.get_options(1)).get("last_advice") is None
    await press("Обновить")
    assert "нет расходов" in session.sent[-1].text
    await tap("dates")
    await submit(ar.BTN_CARDS)
    assert await context.get_state() is None
    from finfly.core.keyboards import ManualAction
    from finfly.db.requests import get_last_transactions
    from finfly.services.agents import parser

    llm = AsyncMock(side_effect=AssertionError("Manual input must be local"))
    monkeypatch.setattr(parser, "ask", llm)
    await submit(sr.BTN_HISTORY)
    manual_action = session.sent[-1].reply_markup.inline_keyboard[0][0]
    assert manual_action.text == "Добавить вручную"
    await tap(data=manual_action.callback_data)
    await submit("Неверная строка")
    assert isinstance(session.sent[-1], EditMessageText)
    assert "Проверь формат" in session.sent[-1].text
    await submit("Кофе 350 ₽ сегодня")
    preview = session.sent[-1]
    assert "−350 ₽" in preview.text and "Прочее" in preview.text
    assert preview.reply_markup.inline_keyboard[0][0].style == "success"
    save = preview.reply_markup.inline_keyboard[0][0].callback_data
    before = len(await get_last_transactions(1, 30))
    await tap(data=save)
    await tap(data=save)
    assert len(await get_last_transactions(1, 30)) == before + 1
    await tap(data=manual_action.callback_data)
    await submit("Обед 500 ₽ сегодня")
    save_second = (
        session.sent[-1].reply_markup.inline_keyboard[0][0].callback_data
    )
    assert save != save_second
    await tap(data=save_second)
    assert len(await get_last_transactions(1, 30)) == before + 2
    await tap(data=manual_action.callback_data)
    await submit("Черновик 71 ₽ сегодня")
    save_cancelled = (
        session.sent[-1].reply_markup.inline_keyboard[0][0].callback_data
    )
    await tap(data=ManualAction(owner=1, action="cancel").pack())
    await tap(data=save_cancelled)
    assert len(await get_last_transactions(1, 30)) == before + 2
    llm.assert_not_awaited()
    from aiogram.types import PhotoSize

    from finfly.db.requests import add_transaction
    from finfly.routers.user import receipts as receipt_router

    async def accept_photo(user_id, **kwargs):
        assert kwargs["image"] == b"test photo"
        return await add_transaction(
            user_id=user_id,
            merchant="Фоточек",
            amount="100",
            kind="expense",
            currency="RUB",
            category="Продукты",
            **kwargs["source"].fields(),
        )

    monkeypatch.setattr(
        receipt_router, "download_image", AsyncMock(return_value=b"test photo")
    )
    monkeypatch.setattr(
        receipt_router.receipts, "process_receipt", accept_photo
    )
    before = len(session.sent)
    photo = Message(
        message_id=900,
        date=datetime(2026, 11, 1),
        chat=Chat(id=1, type="private"),
        from_user=User(id=1, is_bot=False, first_name="Test"),
        photo=[
            PhotoSize(
                file_id="file",
                file_unique_id="photo-unique",
                width=10,
                height=10,
            )
        ],
    )
    await dispatcher.feed_update(bot, Update(update_id=900, message=photo))
    processing, notice, card = session.sent[before:]
    assert "GigaChat" in notice.text
    assert (
        isinstance(processing, SendMessage) and "Распознаю" in processing.text
    )
    assert isinstance(card, EditMessageText) and "Фоточек" in card.text
    assert card.message_id == before + 1
    assert card.reply_markup.inline_keyboard[0][0].text == "Указать дату"
    from aiogram.types import InaccessibleMessage

    expired = CallbackQuery(
        id="expired",
        chat_instance="test",
        from_user=photo.from_user,
        data=ManualAction(owner=1, action="open").pack(),
        message=InaccessibleMessage(chat=photo.chat, message_id=900),
    )
    await dispatcher.feed_update(
        bot, Update(update_id=901, callback_query=expired)
    )
    assert isinstance(session.sent[-1], AnswerCallbackQuery)
    assert session.sent[-1].show_alert
    await dispatcher.storage.close()
    await bot.session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value", ["", ";", "удалить", "удалить;abc;RUB;*", "abc;RUB;*;5;нет"]
)
async def test_malformed_cashback_input_is_friendly(
    database, monkeypatch, value
):
    monkeypatch.setattr(
        sr,
        "get_cards",
        AsyncMock(return_value=[SimpleNamespace(id=1, user_id=1)]),
    )
    msg = message()
    msg.text = value
    state = AsyncMock()
    await sr.cashback_input(msg, state)
    assert (
        "Формат" in msg.answer.await_args.args[0]
        or "ID карты" in msg.answer.await_args.args[0]
    )
    state.clear.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,value",
    [
        ("details", "foo"),
        ("card", "abc"),
        ("ack", "abc"),
        ("filterpage", "category|abc"),
        ("filterpage", "bad"),
        ("period", "unknown"),
    ],
)
async def test_malformed_callbacks_are_friendly(
    database, monkeypatch, action, value
):
    monkeypatch.setattr(
        sr, "load_transactions", AsyncMock(return_value=[tx()])
    )
    monkeypatch.setattr(sr, "get_cards", AsyncMock(return_value=[]))
    msg = message()
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    await sr.analysis_action(
        cb, sr.AnalysisAction(owner=1, action=action, value=value), AsyncMock()
    )
    text = msg.answer.await_args.args[0]
    assert "invalid literal" not in text
    assert any(
        word in text for word in ("Страница", "ID", "номер", "Неизвестн")
    )


@pytest.mark.asyncio
async def test_corrupt_ack_does_not_break_security():
    msg = message()
    await sr.show_security(msg, 1, [], {"ack:abc": True})
    assert msg.answer.await_count >= 2


@pytest.mark.asyncio
async def test_busy_question_keeps_input_state(monkeypatch):
    waiting = asyncio.create_task(asyncio.Event().wait())
    ar.pending_advice[1] = (waiting, "token")
    try:
        msg = message()
        msg.text = "Вопрос"
        state = AsyncMock()
        await ar.question_input(msg, state)
        state.clear.assert_not_awaited()
        assert "повтори" in msg.answer.await_args.args[0]
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        ar.pending_advice.clear()


@pytest.mark.asyncio
async def test_feedback_replaces_old_records(database):
    await s.set_option(1, "feedback:old", "up")
    await s.set_option(2, "feedback:other", "up")
    await s.set_option(
        1, "feedback:last", {"rating": "down", "fingerprint": "a" * 64}
    )
    assert set(await s.get_options(1)) == {"feedback:last"}
    assert "feedback:other" in await s.get_options(2)


@pytest.mark.asyncio
async def test_filter_pagination_and_export_limit(database, monkeypatch):
    rows = [tx(i, category=f"Категория {i}") for i in range(40)]
    monkeypatch.setattr(sr, "load_transactions", AsyncMock(return_value=rows))
    monkeypatch.setattr(sr, "get_cards", AsyncMock(return_value=[]))
    msg = message()
    await sr.filters_menu(msg, 1, "category")
    assert msg.answer.await_count == 1
    markup = msg.answer.await_args.kwargs["reply_markup"]
    assert (
        len([button for row in markup.inline_keyboard for button in row]) == 14
    )
    assert "страница 1/4" in msg.answer.await_args.args[0]
    monkeypatch.setattr(sr, "EXPORT_LIMIT", 10)
    await s.set_option(1, "stats_view", {"period": "all"})
    await sr.report(msg, 1, "xlsx")
    assert (
        "выгружено 10 из 40"
        in msg.answer_document.await_args.kwargs["caption"]
    )


@pytest.mark.asyncio
async def test_advice_old_cache_button_is_safe(database):
    await s.set_option(1, "last_advice", {"fingerprint": "a" * 64})
    msg = message()
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    await ar.advice_action(
        cb, ar.AdviceAction(owner=1, action="why", value="a" * 16), AsyncMock()
    )
    assert "Открой /advice" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_goal_selection_preserves_cache_only_when_unchanged(
    database, monkeypatch
):
    msg = message()
    callback = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    run = AsyncMock()
    monkeypatch.setattr(ar, "run_advice", run)
    await s.set_option(1, "last_advice", {"marker": "cached"})

    await ar.advice_action(
        callback,
        ar.AdviceAction(owner=1, action="goal", value="general"),
        AsyncMock(),
    )
    assert (await s.get_options(1))["last_advice"] == {"marker": "cached"}
    run.assert_awaited_once_with(msg, 1)

    await ar.advice_action(
        callback,
        ar.AdviceAction(owner=1, action="goal", value="save"),
        AsyncMock(),
    )
    options = await s.get_options(1)
    assert options["goal"] == "save"
    assert options["last_advice"] is None
    assert run.await_count == 2


@pytest.mark.asyncio
async def test_chart_explains_fully_refunded_category(database):
    for kind in ("expense", "refund"):
        await add_transaction(
            user_id=1,
            merchant="Кофейня",
            amount=45,
            currency="RUB",
            category="Продукты",
            purchase_date=date(2026, 10, 30),
            kind=kind,
        )
    msg = message()
    await sr.report(msg, 1, "categories")
    assert "Нет ненулевых расходов" in msg.answer.await_args.args[0]
    msg.answer_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_kp3_metrics_read_real_history_and_unfinished_rows(database):
    fields = dict(
        user_id=1,
        merchant="УДО",
        amount_minor=40000,
        currency="RUB",
        kind="expense",
        category="Продукты",
        processing_time=0.25,
    )
    first = await add_transaction(**fields, purchase_date=date(2026, 10, 29))
    await add_transaction(**fields, purchase_date=None)
    await add_transaction(**(fields | {"user_id": 2}))
    await add_transaction(
        **(fields | {"processing_time": 0}),
        manual=True,
        purchase_date=date(2026, 10, 31),
    )
    await update_transaction(1, first.id, merchant="Пятёрочка")
    edited = await update_transaction(
        1, first.id, purchase_date=date(2026, 10, 28)
    )
    assert set(edited.edited_fields) == {"merchant", "purchase_date"}
    await s.set_option(1, "stats_view", {"period": "today", "currency": "USD"})
    msg = message()
    await sr.report(msg, 1, "metrics")
    report = msg.answer.await_args.args[0]
    assert "Операций: 3" in report
    assert "Автоматическая обработка: 2" in report
    assert "Требуют уточнения: 1 из 2" in report
    assert "Без ручной правки: 0 из 1" in report
    assert "С ручной правкой: 1" in report
    assert "Источник не указан: 1" in report or "Введено вручную: 1" in report


@pytest.mark.asyncio
async def test_kp3_nullable_category_can_be_protected_and_unprotected(
    database,
):
    from finfly.db.requests import delete_transaction

    fields = dict(
        user_id=1,
        merchant="Лавка",
        amount_minor=5000,
        kind="refund",
        category=None,
        currency="RUB",
        purchase_date=date(2026, 10, 30),
    )
    refund = await add_transaction(**fields)
    await add_transaction(**(fields | {"user_id": 2, "category": "Продукты"}))
    await add_transaction(**(fields | {"kind": "income"}))
    msg = message()
    await ar.show_preferences(msg, 1)
    buttons = {
        b.text: b.callback_data
        for row in msg.answer.await_args.kwargs["reply_markup"].inline_keyboard
        for b in row
    }
    assert "Продукты" not in buttons and "Доход" not in buttons
    action = ar.AdviceAction.unpack(buttons["Без категории"])
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    await ar.advice_action(cb, action, AsyncMock())
    assert (await s.get_options(1))["protected_categories"] == [
        "Без категории"
    ]
    await delete_transaction(1, refund.id)
    await ar.advice_action(cb, action, AsyncMock())
    assert (await s.get_options(1))["protected_categories"] == []
    await ar.advice_action(cb, action, AsyncMock())
    assert "больше не найдена" in msg.answer.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["why", "reason", "short", "long", "up", "down"]
)
async def test_kp3_actions_do_not_use_obsolete_advice(
    database, monkeypatch, kind
):
    from finfly.services.agents import recommender as r

    monkeypatch.setattr(r, "allow_action", lambda *a, **kw: False)
    tx = await add_transaction(
        user_id=1,
        merchant="Кофе",
        kind="expense",
        amount_minor=12345,
        category="Продукты",
        currency="RUB",
        purchase_date=date(2026, 10, 15),
    )
    old = await r.generate_advice(1)
    await update_transaction(1, tx.id, amount_minor=13500)
    value = old.button_token + (".0" if kind == "reason" else "")
    msg = message()
    cb = SimpleNamespace(
        from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
    )
    await ar.advice_action(
        cb, ar.AdviceAction(owner=1, action=kind, value=value), AsyncMock()
    )
    answer = msg.answer.await_args.args[0]
    assert "устарел" in answer and "123.45" not in answer
    settings = await s.get_options(1)
    assert (
        not {"feedback:last", "advice_detail", "last_advice"} & settings.keys()
    )


@pytest.mark.asyncio
async def test_kp3_cancel_reaches_model_and_releases_user(
    database, monkeypatch
):
    from contextlib import asynccontextmanager
    from finfly.services.agents import llm, recommender

    @asynccontextmanager
    async def typing(**kwargs):
        yield

    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def slow_model(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    await add_transaction(
        user_id=1,
        merchant="Лавка",
        amount_minor=15500,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 31),
    )
    monkeypatch.setattr(ar.ChatActionSender, "typing", typing)
    monkeypatch.setattr(llm, "ask", slow_model)
    monkeypatch.setattr(recommender, "allow_action", lambda *a, **kw: True)
    msg = message()
    task = asyncio.create_task(ar.run_advice(msg, 1))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        cancel = msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[
            0
        ][0]
        cb = SimpleNamespace(
            from_user=SimpleNamespace(id=1), message=msg, answer=AsyncMock()
        )
        await ar.advice_action(
            cb, ar.AdviceAction.unpack(cancel.callback_data), AsyncMock()
        )
        await asyncio.wait_for(task, 2)
        assert cancelled.is_set()
        assert (
            "отменена" in msg.answer.return_value.edit_text.await_args.args[0]
        )
        assert "last_advice" not in await s.get_options(1)
        assert 1 not in ar.pending_advice
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_kp3_langgraph_uncertain_rows_and_protected_categories(database):
    common = dict(
        user_id=1,
        merchant="Лавка",
        amount_minor=40000,
        currency="RUB",
        kind="expense",
        purchase_date=date(2026, 10, 31),
        category="Продукты",
    )
    await add_transaction(**common)
    for change in (
        {"amount_minor": None},
        {"currency": None},
        {"kind": None},
        {"merchant": "Без названия"},
        {"purchase_date": date(2026, 11, 2)},
        {"user_id": 2},
        {"purchase_date": None, "amount_minor": None},
    ):
        await add_transaction(**(common | {"category": "Авто и АЗС"} | change))
    assert tuple(await sr.incomplete_counts(1)) == (1, 3)
    options = {"protected_categories": ["Образование"]}
    assert await ar.preference_categories(1, options) == {
        "Продукты",
        "Образование",
    }

"""Тесты используют изолированную SQLite и подменяют внешние сервисы."""

import os
from datetime import datetime

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

# Конфигурация задаётся до импорта модулей БД.
os.environ["DB_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["BOT_TOKEN"] = "123456:TEST_ONLY_NO_NETWORK"
os.environ["GIGACHAT_CREDENTIALS"] = "test-only"

from finfly.db import engine as db_engine
from finfly.db import requests


@pytest_asyncio.fixture
async def database(monkeypatch, tmp_path):
    # При отмене запроса SQLAlchemy может закрыть соединение.
    # Файл сохраняет схему и данные при открытии нового соединения.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    # КП-3 · Для каждого нового соединения включаем те же ограничения,
    # что и в приложении. Инициализация также проверяет версию схемы.
    event.listen(engine.sync_engine, "connect", db_engine.enable_foreign_keys)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_engine, "engine", engine)
    monkeypatch.setattr(db_engine, "session_maker", sessions)
    monkeypatch.setattr(requests, "session_maker", sessions)
    try:
        await db_engine.init_db()
        yield sessions
    finally:
        await engine.dispose()


@pytest.fixture(autouse=True)
def fixed_analysis_clock(monkeypatch):
    from finfly.services import stats
    from finfly.services.agents import recommender

    monkeypatch.setattr(stats, "utc_now", lambda: datetime(2026, 11, 1, 12))
    monkeypatch.setattr(recommender, "utc_now", stats.utc_now)
    monkeypatch.setattr(stats, "_throttle", {})


@pytest.fixture(autouse=True)
def offline_apis(monkeypatch):
    """Любая попытка обратиться к настоящему провайдеру провалит тест."""
    from aiogram.client.session.aiohttp import AiohttpSession
    from finfly.services.agents import llm

    async def unexpected_request(*args, **kwargs):
        pytest.fail("Для этого сценария нужно задать тестовый ответ API")

    monkeypatch.setattr(llm, "model_call", unexpected_request)
    monkeypatch.setattr(AiohttpSession, "make_request", unexpected_request)


@pytest.fixture
def detached_routers(monkeypatch):
    # aiogram разрешает только одного родителя для экземпляра Router.
    from finfly.routers.user import main as routing

    for router in (
        routing.router_basic_cmd,
        routing.router_stats,
        routing.router_advice,
        routing.router_cards,
        routing.router_receipts,
    ):
        monkeypatch.setattr(router, "_parent_router", None)

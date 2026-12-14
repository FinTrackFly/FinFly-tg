# Тестовые наборы FinFly

[Установка зависимостей и полный прогон](../docs/development.md#полный-прогон) описаны в руководстве разработчика.

| Модуль | Что проверяет |
|---|---|
| [test_utils.py](test_utils.py) | Вспомогательные функции и форматирование. |
| [test_mvp.py](test_mvp.py) | Распознавание, повтор OCR, банковские типы, ручная форма, возвраты, повторная доставка, миграция и интерфейс карточки. |
| [test_pilot.py](test_pilot.py) | Личные чаты, ограничения файлов, дедупликация, тайм-аут, перезапуск формы, изоляция удаления и версии схемы. |
| [test_analysis.py](test_analysis.py) | Периоды, суммы и возвраты по валютам, фильтры, отчёты, CSV и XLSX. XLSX проверяется чтением через openpyxl. |
| [test_analysis_routers.py](test_analysis_routers.py) | Интеграция роутеров с Dispatcher, защита владельца кнопок, переходы между экранами и экспорт. |
| [test_recommender.py](test_recommender.py) | Расчёт кандидатов, объяснения советов, кэш и ошибки модели. |

`conftest.py` задаёт фиктивные ключи, фиксирует время аналитики и подставляет тестовую SQLite. Telegram и GigaChat подменяются в сценариях, которым нужны внешние ответы.

## Выборочные прогоны

Из корня проекта:

```bash
uv run --locked --group lint --group test pytest -q tests/test_pilot.py
uv run --locked --group lint --group test pytest -q tests/test_mvp.py -k 'timeout or migration'
uv run --locked --group lint --group test pytest -q tests/test_analysis_routers.py tests/test_recommender.py
```

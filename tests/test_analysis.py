import csv
import io
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from finfly.services import stats as s


def tx(
    i=1,
    *,
    amount=100,
    currency="RUB",
    day=date(2026, 10, 1),
    user=1,
    merchant="Магазин",
    card=1,
    transfer=False,
    category="Продукты",
    added=None,
    operation_type=None,
):
    return SimpleNamespace(
        id=i,
        user_id=user,
        amount=amount,
        currency=currency,
        purchase_date=day,
        created_at=added or datetime(2026, 11, 1),
        merchant=merchant,
        card_id=card,
        is_transfer=transfer,
        operation_type=operation_type,
        category=category,
        description="",
        category_edited=False,
        processing_time=1,
    )


def test_decimal_totals_currency_average_and_transfers():
    summary = s.build_summary(
        [
            tx(amount=0.1),
            tx(2, amount=0.2),
            tx(3, amount=10, currency="USD"),
            tx(4, amount=999, transfer=True),
        ]
    )
    assert summary.totals == {"RUB": Decimal("0.3"), "USD": 10}
    assert summary.count == 3 and summary.transfers == 1
    rendered = s.format_summary(summary, [], "тест")
    assert "0.15 ₽" in rendered and "10.00 $" in rendered
    assert "100%" in rendered


def test_only_transfers_still_visible():
    text = s.format_summary(s.build_summary([tx(transfer=True)]), [], "тест")
    assert (
        "Расходов за этот период нет" in text
        and "исключённых из расходов: 1" in text
    )


def test_income_and_refund_change_balance_but_not_average_purchase():
    transfer = tx(
        2, amount=1000, category="Переводы", operation_type="expense"
    )
    rows = [
        tx(1, amount=5000, operation_type="income", transfer=True),
        transfer,
        tx(3, amount=400, operation_type="expense"),
        tx(4, amount=700, operation_type="own_transfer"),
    ]
    mistaken = s.build_summary(rows)
    assert mistaken.income == {"RUB": 5000}
    assert mistaken.totals == {"RUB": 1400}
    assert mistaken.balance == {"RUB": 3600}
    assert mistaken.count == 2
    assert "Средний чек покупок: 700.00 ₽" in s.format_summary(
        mistaken, [], "октябрь"
    )

    transfer.operation_type = "transfer_in"
    corrected = s.build_summary(rows)
    assert corrected.income == {"RUB": 6000}
    assert corrected.totals == {"RUB": 400}
    assert corrected.balance == {"RUB": 5600}
    assert corrected.count == corrected.transfers == 1
    assert "Переводы" not in corrected.by_category
    assert "Средний чек покупок: 400.00 ₽" in s.format_summary(
        corrected, [], "октябрь"
    )

    rows.append(tx(5, amount=100, operation_type="refund"))
    after = s.build_summary(rows)
    assert after.income == {"RUB": 6000}
    assert after.count == after.refunds == 1
    assert after.totals == {"RUB": 300} and after.refunded == {"RUB": 100}
    assert after.balance == {"RUB": 5700}
    text = s.format_summary(after, [], "октябрь")
    assert "Средний чек покупок: 400.00 ₽" in text
    assert "Разница: +5 700.00 ₽" in text
    assert s.time_series(rows) == {"RUB": {rows[0].purchase_date: 300}}
    assert s.forecast_month(rows, date(2026, 10, 10)) == {"RUB": 930}


def test_outgoing_transfer_and_income_only_currency():
    rows = [
        tx(
            1, amount=-80, merchant="Получатель", operation_type="transfer_out"
        ),
        tx(2, amount=-20, operation_type="expense"),
        tx(3, amount=30, currency="USD", operation_type="income"),
    ]
    summary = s.build_summary(rows)
    assert summary.income == {"USD": 30}
    assert summary.totals == {"RUB": 100}
    assert summary.balance == {"RUB": -100, "USD": 30}
    assert summary.by_category["Продукты"] == {"RUB": 100}
    assert summary.gross == {"RUB": 20}
    assert "Получатель" not in summary.by_merchant
    text = s.format_summary(summary, [], "тест")
    assert "Средний чек покупок: 20.00 ₽" in text
    assert "Разница: -100.00 ₽" in text and "Разница: +30.00 $" in text
    assert s.build_summary(rows[:1]).count == 0
    assert "Расходов за этот период нет" not in s.format_summary(
        s.build_summary(rows[:1]), [], "тест"
    )


def test_explicit_unknown_type_never_becomes_a_purchase():
    row = tx(operation_type="unclassified")
    summary = s.build_summary([row])
    assert summary.unknown == 1 and not summary.totals and not summary.income
    assert not s.is_expense(row) and not s.is_refund(row)
    assert "вне итогов: 1" in s.format_summary(summary, [], "тест")


@pytest.mark.parametrize(
    "kind", ["income", "transfer_in", "transfer_out", "refund", "own_transfer"]
)
def test_repeated_non_purchases_are_not_subscriptions(kind):
    rows = subscription_rows(
        [date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)]
    )
    for row in rows:
        row.operation_type = kind
    assert not s.detect_subscriptions(rows, date(2026, 11, 1))


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "bad", None])
def test_invalid_money_not_propagated(value):
    assert s.money(value) == 0


@pytest.mark.parametrize(
    "preset,start,end",
    [
        ("today", date(2026, 11, 1), date(2026, 11, 2)),
        ("yesterday", date(2026, 10, 31), date(2026, 11, 1)),
        ("week", date(2026, 10, 26), date(2026, 11, 2)),
        ("month", date(2026, 11, 1), date(2026, 11, 2)),
        ("7", date(2026, 10, 26), date(2026, 11, 2)),
        ("30", date(2026, 10, 3), date(2026, 11, 2)),
    ],
)
def test_periods(preset, start, end):
    assert s.period_bounds({"period": preset}, date(2026, 11, 1)) == (
        start,
        end,
    )


def test_purchase_date_late_upload_and_previous_boundary():
    view = {"period": "custom", "start": "2026-10-01", "end": "2026-10-31"}
    rows = [
        tx(1, day=date(2026, 10, 1)),
        tx(2, day=date(2026, 10, 31)),
        tx(3, day=date(2026, 9, 30)),
        tx(4, day=date(2026, 11, 1)),
    ]
    assert [t.id for t in s.select_transactions(rows, view, user_id=1)] == [
        1,
        2,
    ]
    assert [
        t.id
        for t in s.select_transactions(rows, view, user_id=1, previous=True)
    ] == [3]


@pytest.mark.parametrize(
    "start,end",
    [
        ("2026-11-02", "2026-11-03"),
        ("2026-11-01", "2026-10-01"),
        ("2026-02-30", "2026-03-01"),
    ],
)
def test_invalid_dates(start, end):
    with pytest.raises(ValueError):
        s.period_bounds(
            {"period": "custom", "start": start, "end": end}, date(2026, 11, 1)
        )


def test_filters_and_ownership():
    rows = [
        tx(1),
        tx(2, user=2),
        tx(3, currency="USD"),
        tx(4, card=None),
        tx(5, merchant="Другое"),
    ]
    view = {
        "period": "all",
        "currency": "RUB",
        "card_id": 1,
        "merchant": "магаз",
        "category": "Продукты",
    }
    assert [t.id for t in s.select_transactions(rows, view, user_id=1)] == [1]


def test_comparison_has_no_percent_from_zero():
    before = s.build_summary([])
    after = s.build_summary([tx()])
    assert s.comparison_rows(after, before)[0]["percent"] is None
    assert "нет базы" in s.format_comparison(after, before)


def test_series_week_and_forecast_leap_year():
    rows = [
        tx(1, amount=100, day=date(2024, 2, 1)),
        tx(2, amount=200, day=date(2024, 2, 2)),
        tx(3, amount=999, transfer=True, day=date(2024, 2, 2)),
    ]
    assert s.time_series(rows, weekly=True)["RUB"][date(2024, 1, 29)] == 300
    assert s.forecast_month(rows, date(2024, 2, 5))["RUB"] == 1740


def subscription_rows(days, amount=500):
    return [
        tx(
            i + 1,
            amount=amount,
            day=day,
            merchant="Video Service",
            category="Связь и подписки",
        )
        for i, day in enumerate(days)
    ]


def test_month_end_subscription_and_trial():
    rows = subscription_rows(
        [date(2026, 1, 31), date(2026, 2, 28), date(2026, 3, 31)]
    )
    rows.append(
        tx(99, amount=1, day=date(2026, 1, 20), merchant="Video Service")
    )
    subscriptions = s.detect_subscriptions(rows, date(2026, 4, 1))
    assert len(subscriptions) == 1
    assert subscriptions[0]["next"] == "2026-04-30"
    assert subscriptions[0]["trial"]


@pytest.mark.parametrize(
    "days",
    [
        [date(2026, 10, 1)],
        [date(2026, 10, 1)] * 3,
        [date(2026, 9, 1), date(2026, 9, 15), date(2026, 10, 3)],
    ],
)
def test_not_every_repeat_is_subscription(days):
    assert not s.detect_subscriptions(
        subscription_rows(days), date(2026, 11, 1)
    )


def test_subscriptions_do_not_mix_cards_currency_or_old_data():
    rows = [
        tx(1, day=date(2026, 9, 1)),
        tx(2, day=date(2026, 10, 1), card=2),
        tx(3, day=date(2026, 11, 1), currency="USD"),
    ]
    assert not s.detect_subscriptions(rows, date(2026, 11, 1))
    assert not s.detect_subscriptions(
        subscription_rows([date(2025, 1, 1), date(2025, 2, 1)]),
        date(2026, 11, 1),
    )


def test_weekly_and_annual_subscriptions():
    weekly = subscription_rows(
        [date(2026, 10, 17), date(2026, 10, 24), date(2026, 10, 31)]
    )
    assert (
        s.detect_subscriptions(weekly, date(2026, 11, 1))[0]["cadence"]
        == "еженедельно"
    )
    annual = subscription_rows([date(2025, 10, 31), date(2026, 10, 31)])
    assert (
        s.detect_subscriptions(annual, date(2026, 11, 1))[0]["cadence"]
        == "ежегодно"
    )


def test_subscription_identity_survives_price_change():
    assert s.subscription_key("Video-Service", "RUB", 1) == s.subscription_key(
        "video service", "RUB", 1
    )


def baseline():
    return [
        tx(i, day=date(2026, 10, 1) + timedelta(days=i * 3))
        for i in range(1, 7)
    ]


def test_unusual_game_and_large_amount_and_acknowledgement():
    rows = baseline() + [
        tx(99, amount=700, day=date(2026, 10, 30), merchant="ROBLOX")
    ]
    alerts = s.detect_anomalies(rows, date(2026, 11, 1))
    assert len(alerts) == 1 and len(alerts[0]["reasons"]) == 2
    assert not s.detect_anomalies(rows, date(2026, 11, 1), acknowledged=[99])


def test_regular_gamer_not_flagged_and_sparse_history_not_judged():
    rows = baseline()
    rows[0].merchant = "Steam"
    rows.append(tx(99, day=date(2026, 10, 30), merchant="ROBLOX"))
    assert not s.detect_anomalies(rows, date(2026, 11, 1))
    assert not s.detect_anomalies(rows[-1:], date(2026, 11, 1))


def test_cashback_caps_shared_across_categories_and_month_reset():
    cards = [SimpleNamespace(id=1, name="A"), SimpleNamespace(id=2, name="B")]
    rules = [
        dict(card_id=1, currency="RUB", category="*", rate="10", cap="15")
    ]
    rows = [
        tx(1, amount=100, day=date(2026, 10, 1)),
        tx(2, amount=100, day=date(2026, 10, 2), category="Транспорт"),
        tx(3, amount=100, day=date(2026, 11, 1)),
    ]
    estimate = s.cashback_estimate(rows, cards, rules)
    assert estimate["planned"]["RUB"] == 25
    assert estimate["actual"]["RUB"] == 25


@pytest.mark.parametrize(
    "line",
    [
        "1; RUB; *; 101; нет",
        "1; RUB; *; NaN; нет",
        "2; RUB; *; 5; 100",
        "1; RU; *; 5; 100",
    ],
)
def test_invalid_cashback(line):
    with pytest.raises(ValueError):
        s.parse_cashback_rule(line, [SimpleNamespace(id=1)])


def test_xlsx_and_csv_formula_injection():
    rows = [tx(merchant='=HYPERLINK("bad")', amount=12.5)]
    csv_rows = list(
        csv.reader(
            io.StringIO(s.csv_bytes(rows, []).decode("utf-8-sig")),
            delimiter=";",
        )
    )
    assert csv_rows[1][2].startswith("'=")
    with ZipFile(io.BytesIO(s.xlsx_bytes(rows, []))) as archive:
        xml = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        assert not xml.findall(".//{*}f")
        assert xml.find(".//{*}c[@r='E2']/{*}v").text == "12.50"


def test_svg_escapes_shop_and_currency():
    chart = s.chart_svg({"<script>": Decimal(5)}, "RUB", "Расходы")
    ET.fromstring(chart)
    assert b"<script>" not in chart


def test_long_text_respects_utf16_and_roundtrip():
    text = "😀" * 4000 + " привет " * 2000
    chunks = s.split_text(text)
    assert "".join(chunks) == text
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3000 for chunk in chunks)


@pytest.mark.asyncio
async def test_options_are_persistent_and_user_scoped(database):
    await s.set_option(1, "subscription:key", "important")
    await s.set_option(2, "subscription:key", "review")
    await s.set_option(1, "goal", "subscriptions")
    assert (await s.get_options(1))["subscription:key"] == "important"
    assert (await s.get_options(2))["subscription:key"] == "review"
    assert "goal" not in await s.get_options(2)


@pytest.mark.parametrize(
    "offset,hour,expected",
    [
        ("+03:00", 22, date(2026, 11, 2)),
        ("+12:00", 12, date(2026, 11, 2)),
        ("-05:00", 2, date(2026, 10, 31)),
    ],
)
def test_timezone_midnight_naive_and_aware(offset, hour, expected):
    from datetime import UTC

    tz = s.user_timezone(offset)
    now = datetime(2026, 11, 1, hour)
    for instant in (now, now.replace(tzinfo=UTC)):
        assert s.local_today(tz, instant) == expected
        # КП-3. Часовой пояс определяет «сегодня» без подмены даты чека.
        assert s.transaction_date(tx(day=None, added=instant), tz) is None
    assert s.transaction_date(
        tx(day=date(2026, 10, 12), added=now), tz
    ) == date(2026, 10, 12)


@pytest.mark.parametrize(
    "offset", ["", "abc", "+14:01", "-12:01", "+25", "+03:99", None]
)
def test_invalid_timezone(offset):
    with pytest.raises(ValueError, match="часовой пояс|Часовой пояс"):
        s.user_timezone(offset)


def test_period_uses_user_today_at_midnight(monkeypatch):
    monkeypatch.setattr(s, "utc_now", lambda: datetime(2026, 11, 1, 23, 30))
    view = {"period": "today", "timezone": "+03:00"}
    assert s.period_bounds(view) == (date(2026, 11, 2), date(2026, 11, 3))
    assert [
        t.id
        for t in s.select_transactions(
            [
                tx(1, day=None, added=datetime(2026, 11, 1, 22)),
                tx(2, day=date(2026, 11, 2)),
                tx(3, day=date(2026, 11, 1)),
            ],
            view,
            user_id=1,
        )
    ] == [2]


@pytest.mark.parametrize(
    "preset,start,end",
    [
        ("previous_month", date(2026, 10, 1), date(2026, 11, 1)),
        ("year", date(2026, 1, 1), date(2026, 11, 2)),
        ("90", date(2026, 8, 4), date(2026, 11, 2)),
        ("all", None, date(2026, 11, 2)),
    ],
)
def test_extended_periods(preset, start, end):
    assert s.period_bounds({"period": preset}, date(2026, 11, 1)) == (
        start,
        end,
    )


@pytest.mark.parametrize(
    "view",
    [
        {"period": "custom"},
        {"period": "custom", "start": "x", "end": "x"},
        {"period": "custom", "start": None, "end": []},
    ],
)
def test_custom_dates_always_have_friendly_error(view):
    with pytest.raises(ValueError, match="Укажи две даты"):
        s.period_bounds(view)


def test_refunds_net_totals_but_purchase_mean_is_gross():
    flagged = tx(3, amount=20, category="Транспорт")
    flagged.is_refund = True
    summary = s.build_summary(
        [
            tx(amount=100),
            tx(2, amount=-40),
            flagged,
            tx(4, amount=-999, transfer=True),
        ]
    )
    assert summary.totals == {"RUB": 40}
    assert summary.refunded == {"RUB": 60}
    assert summary.count == 1 and summary.refunds == 2
    rendered = s.format_summary(summary, [], "период")
    assert "Средний чек покупок: 100.00 ₽" in rendered
    assert "Возвращено: 60.00 ₽" in rendered
    assert "%" not in rendered
    only_refunds = s.format_summary(
        s.build_summary([tx(amount=-50)]), [], "период"
    )
    assert "-50.00 ₽" in only_refunds and "Средний чек" not in only_refunds


def test_refunds_in_series_exports_and_forecast():
    rows = [
        tx(amount=100, day=date(2026, 10, 5)),
        tx(2, amount=-40, day=date(2026, 10, 5)),
    ]
    assert s.time_series(rows)["RUB"][date(2026, 10, 5)] == 60
    assert s.forecast_month(rows, date(2026, 10, 5))["RUB"] == Decimal(
        "372.00"
    )
    data = list(
        csv.reader(
            io.StringIO(s.csv_bytes(rows, []).decode("utf-8-sig")),
            delimiter=";",
        )
    )
    assert data[2][4] == "-40.00"


def test_forecast_waits_until_day_five():
    with pytest.raises(ValueError, match="с 5-го"):
        s.forecast_month([tx()], date(2026, 10, 4))


@pytest.mark.parametrize(
    "day,step,expected",
    [
        (date(2024, 1, 31), 1, date(2024, 2, 29)),
        (date(2025, 1, 31), 1, date(2025, 2, 28)),
        (date(2026, 3, 31), 1, date(2026, 4, 30)),
        (date(2026, 12, 31), 1, date(2027, 1, 31)),
        (date(2026, 1, 31), -1, date(2025, 12, 31)),
    ],
)
def test_add_month_calendar(day, step, expected):
    assert s.add_month(day, step) == expected


@pytest.mark.parametrize(
    "step,cadence", [(3, "ежеквартально"), (6, "раз в полгода")]
)
def test_longer_subscription_intervals(step, cadence):
    days = [date(2026, 10 - step, 30), date(2026, 10, 30)]
    assert (
        s.detect_subscriptions(subscription_rows(days), date(2026, 11, 1))[0][
            "cadence"
        ]
        == cadence
    )


def test_two_weekly_payments_insufficient_and_new_price_series():
    assert not s.detect_subscriptions(
        subscription_rows([date(2026, 10, 24), date(2026, 10, 31)]),
        date(2026, 11, 1),
    )
    rows = subscription_rows(
        [date(2026, 8, 31), date(2026, 9, 30), date(2026, 10, 31)]
    )
    key = s.detect_subscriptions(rows, date(2026, 11, 1))[0]["key"]
    rows[1].amount = rows[2].amount = 700
    result = s.detect_subscriptions(rows, date(2026, 11, 1))[0]
    assert result["key"] == key and Decimal(result["amount"]) == 700


def test_rolling_anomaly_matches_naive_reference():
    import random
    import statistics

    rng = random.Random(812)
    today = date(2026, 11, 1)
    rows = [
        tx(
            i,
            amount=rng.choice([10, 20, 30, 150, 300]),
            day=today - timedelta(days=250 - i // 4),
            card=rng.choice([1, 2]),
            currency=rng.choice(["RUB", "USD"]),
        )
        for i in range(1000)
    ]
    expected = []
    for index, item in enumerate(rows):
        prior = [
            old
            for old in rows[:index]
            if old.card_id == item.card_id
            and old.currency == item.currency
            and (item.purchase_date - old.purchase_date).days <= 180
        ]
        if (
            len(prior) >= 5
            and (item.purchase_date - prior[0].purchase_date).days >= 14
            and (today - item.purchase_date).days <= 30
        ):
            if (
                item.amount
                >= statistics.median([old.amount for old in prior]) * 5
            ):
                expected.append(item.id)
    assert [alert["id"] for alert in s.detect_anomalies(rows, today)] == list(
        reversed(expected)
    )


def test_anomalies_ten_thousand_rows_and_expired_history():
    today = date(2026, 11, 1)
    rows = [
        tx(i, day=today - timedelta(days=200 - i // 50)) for i in range(10000)
    ]
    rows.append(tx(10001, day=today, amount=1000))
    assert s.detect_anomalies(rows, today)[0]["id"] == 10001
    old = [tx(i, day=today - timedelta(days=200 + i)) for i in range(20)]
    assert not s.detect_anomalies(
        old + [tx(10001, day=today, amount=1000)], today
    )


@pytest.mark.parametrize(
    "line,fragment",
    [
        ("abc; RUB; *; 5; нет", "ID карты"),
        ("1; RUB; *; пять; нет", "числами"),
        (";", "Формат"),
        ("1; RUB; *; 5; Infinity", "неотрицательным"),
    ],
)
def test_cashback_friendly_parsing(line, fragment):
    with pytest.raises(ValueError, match=fragment):
        s.parse_cashback_rule(line, [SimpleNamespace(id=1)])


def test_cashback_duplicate_rules_and_refunds_are_explicit():
    cards = [SimpleNamespace(id=1, name="A")]
    rule = dict(card_id=1, currency="RUB", category="*", rate="5", cap=None)
    with pytest.raises(ValueError, match="повторные"):
        s.cashback_estimate([tx()], cards, [rule, rule])
    with pytest.raises(ValueError, match="возвраты"):
        s.cashback_estimate([tx(amount=-50)], cards, [rule])


def test_xlsx_opens_header_frozen_and_columns_beyond_z():
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(s.xlsx_bytes([tx(amount=-50)], [])))
    assert workbook.active["E2"].value == -50
    assert workbook.active.freeze_panes == "A2"
    assert [s.col_letter(i) for i in [1, 26, 27, 52, 53, 703]] == [
        "A",
        "Z",
        "AA",
        "AZ",
        "BA",
        "AAA",
    ]


def test_svg_accessibility_and_refund_bar():
    chart = s.chart_svg(
        {"Название" * 10: 100, "Возврат": -40}, "RUB", "Расходы"
    )
    root = ET.fromstring(chart)
    assert (
        root.find("{*}title") is not None and root.find("{*}desc") is not None
    )
    assert "…" in chart.decode() and "-40.00" in chart.decode()
    assert "%" not in chart.decode().replace('width="100%" height="100%"', "")


def test_legacy_metrics_and_unchanged_comparison():
    item = tx()
    del item.category_edited, item.processing_time
    metrics = s.format_metrics([item])
    assert "Медианное время обработки: нет замеров" in metrics
    assert "Без ручной правки: нет данных" in metrics
    summary = s.build_summary([item])
    assert "Изменений по категориям нет" in s.format_comparison(
        summary, summary
    )


@pytest.mark.parametrize(
    "field",
    [
        "merchant",
        "amount",
        "currency",
        "purchase_date",
        "operation_type",
        "category",
        "total",
        "date",
    ],
)
def test_any_key_edit_counts_once_per_receipt_and_legacy_is_separate(field):
    clean, edited, multiple, legacy_clean, legacy_edited = [
        tx(i) for i in range(5)
    ]
    clean.edited_fields = []
    edited.edited_fields = [field]
    multiple.edited_fields = ["merchant", "category", "amount"]
    multiple.category_edited = legacy_edited.category_edited = True
    text = s.format_metrics(
        [clean, edited, multiple, legacy_clean, legacy_edited]
    )
    assert "Без ручной правки: 1 из 3 чеков (33%)" in text
    assert "без полной истории правок: 2" in text
    assert "старые расходные чеки): 1 из 2 чеков (50%)" in text


def test_metrics_time_only_uses_positive_finite_measurements():
    rows = []
    for duration in [
        None,
        0,
        -1,
        float("nan"),
        float("inf"),
        "пусто",
        5.3,
        6.5,
    ]:
        row = tx()
        row.processing_time = duration
        rows.append(row)
    assert "5.90 с (замеров: 2)" in s.format_metrics(rows)
    assert "Медианное время обработки: нет замеров" in s.format_metrics([])


def test_accuracy_uses_original_fields_and_only_annotated_receipts():
    first, second, income, unlabeled = [tx(i) for i in range(4)]
    first.merchant = "Пятёрочка"
    first.expected_fields = dict(
        merchant="Пятёрочка",
        amount=400,
        currency="RUB",
        operation_type="expense",
        purchase_date=date(2026, 11, 1),
        category="Продукты",
    )
    first.extracted_fields = dict(
        merchant="УДО",
        total="400.00",
        currency="rub",
        operation_type="purchase",
        category="Другое",
    )
    second.expected_fields = dict(
        amount=100, operation_type="purchase", category="Продукты"
    )
    second.extracted_fields = second.expected_fields.copy()
    income.expected_fields = {
        "operation_type": "income",
        "category": "Стипендия",
    }
    income.extracted_fields = income.expected_fields.copy()
    text = s.format_metrics([first, second, income, unlabeled])
    assert "Верно извлечённые поля по разметке: 6 из 8 полей (75%)" in text
    assert "Верная категория расхода по разметке: 1 из 2 чеков (50%)" in text
    assert (
        "Верно извлечённые поля по разметке: нет данных"
        in s.format_metrics([unlabeled])
    )


@pytest.mark.asyncio
async def test_corrected_purchase_moves_between_months(database):
    from finfly.db.requests import add_transaction, update_transaction

    row = await add_transaction(
        user_id=1,
        merchant="УДО",
        amount_minor=45000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=date(2026, 10, 31),
    )
    november = date(2026, 11, 1)
    assert s.build_summary(
        await s.load_transactions(1, end=november)
    ).totals == {"RUB": 450}
    await update_transaction(
        1,
        row.id,
        merchant="Пятёрочка",
        amount=400,
        purchase_date=november,
    )
    assert not await s.load_transactions(1, end=november)
    summary = s.build_summary(await s.load_transactions(1, start=november))
    assert summary.by_merchant == {"Пятёрочка": {"RUB": 400}}
    assert summary.totals == {"RUB": 400}


@pytest.mark.asyncio
async def test_corrupt_settings_skipped_and_view_not_mutated(database):
    from sqlalchemy import text
    from finfly.db.engine import engine

    await s.set_option(1, "timezone", "garbage")
    await s.set_option(1, "protected_categories", [None])
    await s.set_option(1, "cashback_rules", ["bad"])
    async with engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO analysis_settings VALUES (1, 'goal', '{bad')")
        )
    assert await s.get_options(1) == {}
    options = {"stats_view": {"period": "7"}}
    view = s.read_view(options)
    view["period"] = "30"
    assert options["stats_view"]["period"] == "7"


@pytest.mark.asyncio
async def test_sql_purchase_dates_and_utc_boundary_and_owner(database):
    from finfly.db.models import Transaction

    values = [
        (1, 1, date(2026, 11, 1), datetime(2026, 12, 1)),
        (2, 1, date(2026, 10, 1), datetime(2026, 11, 1)),
        (3, 1, None, datetime(2026, 10, 31, 22)),
        (4, 1, None, datetime(2026, 11, 1, 21)),
        (5, 2, date(2026, 11, 1), datetime(2026, 11, 1)),
    ]
    async with database() as session:
        session.add_all(
            [
                Transaction(
                    id=i,
                    user_id=uid,
                    purchase_date=day,
                    created_at=added,
                    amount_minor=10000,
                    kind="expense",
                    currency="RUB",
                    category="Продукты",
                    merchant="Shop",
                )
                for i, uid, day, added in values
            ]
        )
        await session.commit()
    result = await s.load_transactions(
        1,
        start=date(2026, 11, 1),
        end=date(2026, 11, 2),
        tz=s.user_timezone("+03:00"),
    )
    assert {item.id for item in result} == {1}
    assert {item.id for item in await s.load_transactions(1)} == {1, 2}

    from finfly.db.requests import get_transaction, update_transaction

    # Запись осталась в истории. После уточнения она попадает в свой месяц.
    assert (await get_transaction(1, 3)).purchase_date is None
    await update_transaction(1, 3, purchase_date=date(2026, 11, 1))
    result = await s.load_transactions(
        1, start=date(2026, 11, 1), end=date(2026, 11, 2)
    )
    assert {item.id for item in result} == {1, 3}


def test_rate_limit_scoped_and_expires():
    assert s.allow_action("llm", 1, interval=15, clock=0)
    assert not s.allow_action("llm", 1, interval=15, clock=14)
    assert s.allow_action("llm", 2, interval=15, clock=14)
    assert s.allow_action("analysis", 1, interval=0.25, clock=14)
    assert s.allow_action("llm", 1, interval=15, clock=15)


def operation(i=1, **fields):
    """Формат КП-3 без старых атрибутов amount и is_transfer."""
    values = {
        "id": i,
        "user_id": 1,
        "amount_minor": 40000,
        "kind": "expense",
        "currency": "RUB",
        "purchase_date": date(2026, 10, 25),
        "category": "Продукты",
        "merchant": "Магазин",
        "card_id": 1,
        "edited_fields": [],
        "manual": False,
    }
    return SimpleNamespace(**(values | fields))


def test_kp3_new_fields_win_and_totals_change_after_correction():
    from enum import Enum

    class Kind(Enum):
        INCOME = "income"

    scholarship = operation(
        kind=Kind.INCOME,
        amount_minor=500000,
        amount=1,
        is_transfer=True,
        operation_type="expense",
    )
    incoming = operation(2, amount_minor=100000)
    rows = [
        scholarship,
        incoming,
        operation(3),
        operation(4, kind="own_transfer", amount_minor=70000),
    ]
    assert s.build_summary(rows).balance == {"RUB": 3600}
    incoming.kind = "transfer_in"
    assert s.build_summary(rows).balance == {"RUB": 5600}
    rows.append(operation(5, kind="refund", amount_minor=10000))
    summary = s.build_summary(rows)
    assert summary.balance == {"RUB": 5700}
    assert summary.income == {"RUB": 6000}
    assert summary.totals == {"RUB": 300}
    assert summary.gross == {"RUB": 400}
    assert summary.count == summary.transfers == summary.refunds == 1
    assert "Средний чек покупок: 400.00 ₽" in s.format_summary(
        summary, [], "октябрь"
    )


def test_kp3_exact_amounts_and_currencies():
    codes = ("RUB", "EUR", "USD", "GBP", "CNY", "KZT")
    rows = [
        operation(currency=code, amount_minor=minor)
        for code in codes
        for minor in (1, 2, 10, 20)
    ]
    rows += [
        tx(amount="1.005"),
        tx(amount="-0.005"),
        operation(kind="transfer_out", currency=" rub ", amount_minor=25),
        operation(kind="income", currency="USD", amount_minor=10000),
    ]
    summary = s.build_summary(rows)
    assert summary.totals == {
        **dict.fromkeys(codes, Decimal("0.33")),
        "RUB": Decimal("1.58"),
    }
    assert summary.balance["USD"] == Decimal("99.67")
    assert summary.gross["RUB"] == Decimal("1.34")
    assert summary.currency_counts["RUB"] == 5
    assert s.transaction_amount(operation(amount_minor=9007199254740993)) == (
        Decimal("90071992547409.93")
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"purchase_date": None, "created_at": datetime(2026, 10, 25)},
        {"kind": None, "operation_type": "expense"},
        {"kind": "ambiguous_transfer"},
        {"amount_minor": None, "amount": 999},
        {"amount_minor": 0},
        {"amount_minor": -5},
        {"amount_minor": True},
        {"amount_minor": 1.5},
        {"amount_minor": 2**63},
        {"is_draft": True},
        {"currency": None},
        {"currency": ""},
    ],
)
def test_kp3_drafts_never_affect_reports(fields):
    row = operation(**fields)
    rows = [row]
    assert not s.select_transactions(rows, {"period": "all"}, user_id=1)
    assert not s.is_purchase(row) and not s.is_financial(row)
    assert not s.build_summary(rows).balance
    assert not s.time_series(rows, weekly=True)
    assert not s.forecast_month(rows, date(2026, 10, 31))
    assert not s.detect_subscriptions(rows)
    assert not s.detect_anomalies(rows)
    assert not s.cashback_estimate(rows, [], [])["actual"]
    assert s.export_rows(rows, []) == s.export_rows([], [])


def test_kp3_refund_date_missing_category_and_negative_net():
    purchase = operation()
    refund = operation(
        2,
        purchase_date=date(2026, 11, 1),
        kind="refund",
        category=None,
        amount_minor=50105,
    )
    draft = operation(3, kind="refund", purchase_date=None)
    rows = [draft, purchase, refund]
    view = {"period": "month"}
    november = s.select_transactions(rows, view, user_id=1)
    assert november == [refund]
    summary = s.build_summary(november)
    assert summary.totals == {"RUB": Decimal("-501.05")}
    assert summary.balance == {"RUB": Decimal("501.05")}
    assert not summary.income and not summary.count
    assert s.build_summary(rows).totals == {"RUB": Decimal("-101.05")}
    assert s.time_series(rows)["RUB"] == {
        date(2026, 10, 25): 400,
        date(2026, 11, 1): Decimal("-501.05"),
    }
    assert s.forecast_month(rows, date(2026, 11, 30)) == summary.totals
    assert summary.by_category["Без категории"] == summary.totals
    assert s.comparison_rows(summary, s.build_summary([purchase]))
    assert "Средний чек" not in s.format_summary(summary, [], "ноябрь")
    assert s.select_transactions(
        rows, {**view, "category": "Без категории"}, user_id=1
    ) == [refund]
    assert refund.category is None

    from openpyxl import load_workbook

    data = s.csv_bytes(rows, []).decode("utf-8-sig")
    csv_rows = list(csv.reader(io.StringIO(data), delimiter=";"))
    assert [row[4] for row in csv_rows[1:]] == ["400.00", "-501.05"]
    assert csv_rows[2][3] == "Без категории"
    sheet = load_workbook(io.BytesIO(s.xlsx_bytes(rows, []))).active
    assert sheet.max_row == 3 and sheet["E3"].value == -501.05
    assert sheet["D3"].value == "Без категории"


def test_kp3_income_uses_same_period_owner_card_and_currency_as_summary():
    view = {
        "period": "previous_month",
        "category": "Кафе",
        "merchant": "Аптека",
        "card_id": None,
        "currency": "RUB",
    }
    entries = [
        {},
        {"kind": "transfer_in"},
        {"kind": "transfer_out"},
        {"kind": "own_transfer"},
        {"kind": "refund"},
        {"user_id": 2},
        {"card_id": 2},
        {"currency": "USD"},
        {"purchase_date": None},
        {"purchase_date": date(2026, 11, 1)},
        {"amount_minor": None},
        {"kind": None},
    ]
    rows = [
        operation(i, **({"kind": "income", "card_id": None} | values))
        for i, values in enumerate(entries, 1)
    ]
    original = view.copy()
    selected = s.select_income(rows, view, user_id=1)
    assert [row.id for row in selected] == [1, 2]
    all_rows = s.select_transactions(rows, view, user_id=1)
    assert s.build_summary(selected).income == {"RUB": 800}
    assert s.build_summary(all_rows).income == {"RUB": 800}
    assert view == original


@pytest.mark.asyncio
async def test_kp3_draft_resume_cancel_and_scoped_options(database):
    draft = {
        "draft": {"amount": "123.45", "purchase_date": "2026-10-25"},
        "source": {"message_id": 11},
        "history": ["all", 0],
    }
    await s.clear_option(1, "manual_draft")
    await s.set_option(1, "manual_draft", draft)
    await s.set_option(1, "form_pending", True)
    await s.set_option(1, "timezone", "+03:00")
    await s.set_option(2, "manual_draft", {"draft": {"amount": "9"}})
    assert await s.get_options(1, snapshot="manual_draft") == {
        "manual_draft": draft
    }
    assert await s.get_options(1, snapshot="%") == {}
    await s.clear_option(1, "form_pending")
    assert await s.get_options(1, snapshot="form_pending") == {}
    assert (await s.get_options(1))["manual_draft"] == draft
    await s.clear_option(1, "manual_draft")
    await s.clear_option(1, "manual_draft")
    assert await s.get_options(1) == {"timezone": "+03:00"}
    assert (await s.get_options(2))["manual_draft"]["draft"]["amount"] == "9"


def test_kp3_metrics_accept_new_field_names_without_double_counting():
    row = operation(
        edited_fields=["kind", "amount_minor"],
        extracted_fields={"operation_type": "purchase", "total": "400.00"},
        expected_fields={"kind": "expense", "amount_minor": 40000},
    )
    corrected = operation(2, edited_fields=["kind"])
    clean = operation(3, edited_fields=[], category_edited=True)
    text = s.format_metrics([row, corrected, clean])
    assert "Без ручной правки: 1 из 3 чеков (33%)" in text
    assert "Верно извлечённые поля по разметке: 2 из 2 полей (100%)" in text


@pytest.mark.asyncio
async def test_kp3_advice_ignores_undated_until_correction(
    database, monkeypatch
):
    from finfly.db.requests import add_transaction, update_transaction
    from finfly.services.agents import recommender

    monkeypatch.setattr(
        recommender, "utc_now", lambda: datetime(2026, 11, 1, 12)
    )
    row = await add_transaction(
        user_id=1,
        merchant="Магазин",
        amount_minor=40000,
        kind="expense",
        currency="RUB",
        category="Продукты",
        purchase_date=None,
        created_at=datetime(2026, 10, 31),
    )
    assert await recommender._advice_inputs(1, {}) is None
    await update_transaction(1, row.id, purchase_date=date(2026, 10, 25))
    result = await recommender._advice_inputs(1, {})
    assert result.purchases == 1
    assert any("400.00 ₽" in item["evidence"] for item in result.candidates)


def test_kp3_metrics_split_manual_pending_missing_and_edited():
    rows = [
        operation(1, manual=True, processing_time=200, edited_fields=["kind"]),
        operation(2, purchase_date=None, processing_time=500),
        operation(3, processing_time=0.25, edited_fields=["card_id"]),
        operation(
            4,
            processing_time=0.75,
            edited_fields=[
                "amount_minor",
                "merchant",
                "merchant",
                "category",
            ],
        ),
        operation(5, processing_time=1, edited_fields=None),
        operation(6, status="pending", processing_time=100),
        operation(7, manual=None, processing_time=0),
    ]
    text = s.format_metrics(rows)
    assert "Операций: 7" in text
    assert "Подтверждён ручной ввод: 1" in text
    assert "Источник не указан: 1" in text
    assert "Автоматическая обработка: 5" in text
    assert "Завершено: 3" in text
    assert "Требуют уточнения: 2 из 5" in text
    assert "Без уточнений и правок среди всех с журналом: 1 из 4" in text
    assert "Без ручной правки: 1 из 2 чеков (50%)" in text
    assert "С ручной правкой: 1" in text
    assert "Чеков без полной истории правок: 1" in text
    assert "0.75 с (замеров: 3)" in text


@pytest.mark.parametrize(
    "field",
    [
        "merchant",
        "amount_minor",
        "currency",
        "purchase_date",
        "kind",
        "category",
    ],
)
def test_kp3_each_recognition_field_counts_once(field):
    changed = operation(edited_fields=[field, field, "card_id"])
    manual = operation(2, manual=True)
    stats = s.format_metrics([changed, manual, operation(3)])
    assert "Без ручной правки: 1 из 2" in stats
    assert "Введено вручную: 1" in stats


@pytest.mark.parametrize("journal", [None, "amount", [None], [""], {}])
def test_untracked_checks_are_not_described_as_perfect(journal):
    text = s.format_metrics([operation(edited_fields=journal)])
    assert "Чеков без полной истории правок: 1" in text
    assert "Без ручной правки: нет данных" in text


def test_pending_and_unlabeled_are_distinct_from_manual_recognition():
    labels = {"kind": "expense", "amount_minor": 4500, "category": "Продукты"}
    rows = [
        operation(
            amount_minor=None,
            extracted_fields={"kind": "expense"},
            expected_fields=labels,
        ),
        operation(
            2, manual=True, extracted_fields=labels, expected_fields=labels
        ),
        operation(3, expected_fields=labels),
    ]
    text = s.format_metrics(rows)
    assert "Проверено операций по разметке: 1" in text
    assert "Верно извлечённые поля по разметке: 1 из 2" in text
    assert "Верная категория расхода по разметке: 0 из 1" in text


@pytest.mark.asyncio
async def test_kp3_database_schema_and_new_connection(database):
    from sqlalchemy import text
    from finfly.db import engine as db_engine
    from finfly.db.migration import SCHEMA_VERSION
    from finfly.db.requests import add_transaction

    await add_transaction(
        user_id=1,
        merchant="Продукты",
        kind="expense",
        amount_minor=1,
        purchase_date=date(2026, 10, 30),
        currency="RUB",
        category="Продукты",
    )
    await s.set_option(1, "timezone", "+03:00")
    await db_engine.engine.dispose()
    await db_engine.init_db()
    async with database() as session:
        assert await session.scalar(text("PRAGMA foreign_keys")) == 1
        assert (
            await session.scalar(text("PRAGMA user_version")) == SCHEMA_VERSION
        )
    assert (await s.get_options(1))["timezone"] == "+03:00"
    assert s.build_summary(await s.load_transactions(1)).totals == {
        "RUB": Decimal("0.01")
    }


@pytest.mark.asyncio
async def test_kp3_sql_income_history_follows_changes_and_deletions(database):
    from finfly.db import requests as db

    common = dict(
        user_id=1,
        merchant="Друг",
        kind="income",
        currency="RUB",
        purchase_date=date(2026, 10, 31),
        amount_minor=100001,
    )
    valid = await db.add_transaction(**common)
    await db.add_transaction(**(common | {"user_id": 2}))
    await db.add_transaction(**(common | {"purchase_date": None}))
    await db.add_transaction(**(common | {"kind": None}))
    await db.add_transaction(**(common | {"kind": "own_transfer"}))
    await db.add_transaction(**(common | {"currency": "USD"}))
    view = {"period": "previous_month", "currency": "RUB", "merchant": "Кафе"}
    income = s.select_income(await s.load_transactions(1), view, user_id=1)
    assert [row.id for row in income] == [valid.id]
    assert s.build_summary(income).income == {"RUB": Decimal("1000.01")}
    await db.update_transaction(1, valid.id, purchase_date=date(2026, 11, 1))
    assert not s.select_income(await s.load_transactions(1), view, user_id=1)
    await db.delete_transaction(1, valid.id)
    assert not s.select_income(
        await s.load_transactions(1), {"period": "month"}, user_id=1
    )


@pytest.mark.asyncio
async def test_kp3_recommendations_have_one_source_for_all_calculations(
    database, monkeypatch
):
    from unittest.mock import AsyncMock
    from finfly.services.agents import recommender as r

    rows = [
        operation(1),
        operation(2, amount_minor=5000, kind="refund"),
        operation(3, amount_minor=10000, purchase_date=date(2026, 10, 2)),
        operation(4, amount_minor=10001, currency="USD"),
    ]
    noise = [
        {"kind": "income"},
        {"kind": "own_transfer"},
        {"kind": None},
        {"kind": "transfer_in"},
        {"kind": "unknown"},
        {"amount_minor": None},
        {"currency": None},
        {"purchase_date": None},
        {"user_id": 2},
        {"status": "pending"},
        {"is_draft": True},
        {"needs_clarification": True},
        {"purchase_date": date(2026, 11, 2)},
        {"category": None},
        {"merchant": "Без названия"},
    ]
    rows += [
        operation(
            i, **({"amount_minor": 999999, "category": "Лишнее"} | change)
        )
        for i, change in enumerate(noise, 10)
    ]
    monkeypatch.setattr(r, "load_transactions", AsyncMock(return_value=rows))
    facts = await r._advice_inputs(1, {})
    assert facts.purchases == 2
    assert {item["currency"] for item in facts.candidates} == {"RUB", "USD"}
    rub, usd = facts.candidates
    assert "350.00 ₽" in rub["evidence"] and "250.0%" in rub["evidence"]
    assert "03.09.2026 – 02.10.2026" in rub["evidence"]
    assert "03.10.2026 – 01.11.2026" in rub["evidence"]
    assert "100.01 $" in usd["evidence"] and "%" not in usd["evidence"]
    assert "выросли" not in usd["title"]
    assert "Лишнее" not in str(facts.candidates)
    rows[:] = rows[4:]
    assert await r._advice_inputs(1, {}) is None


def test_kp3_refunds_cannot_inflate_category_shares():
    from finfly.services.agents import recommender as r

    rows = [
        operation(),
        operation(2, kind="refund", category=None, amount_minor=30000),
    ]
    items = r.make_candidates(
        s.build_summary(rows),
        s.build_summary([]),
        rows,
        [],
        {},
        date(2026, 11, 1),
    )
    item = next(
        candidate for candidate in items if candidate["kind"] == "save"
    )
    assert "400.00 ₽" in item["evidence"] and "100.00 ₽" in item["evidence"]
    assert "%" not in item["evidence"]


def test_kp3_cashback_handles_undated_and_refunds_per_currency():
    from finfly.services.agents import recommender as r

    cards = [
        SimpleNamespace(id=1, name="Обычная"),
        SimpleNamespace(id=2, name="Бонус"),
    ]
    rules = [
        s.parse_cashback_rule(f"2;{code};*;5;нет", cards)
        for code in ("RUB", "USD")
    ]
    today = date(2026, 10, 30)
    rows = [
        operation(),
        operation(2, kind="refund"),
        operation(3, currency="USD"),
        operation(4, purchase_date=None),
        operation(5, kind="income"),
        operation(6, purchase_date=date(2026, 10, 31), currency="USD"),
    ]
    items = r.make_candidates(
        s.build_summary(rows[:3]),
        s.build_summary([]),
        rows,
        cards,
        {"cashback_rules": rules},
        today,
    )
    by_code = {c["currency"]: c for c in items if c["kind"] == "cashback"}
    assert "возврат" in by_code["RUB"]["evidence"]
    assert "20.00 $" in by_code["USD"]["evidence"]
    assert "Бонус" in by_code["USD"]["detail"]

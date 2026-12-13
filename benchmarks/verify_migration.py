"""Verify migration, repeated startup and restore in a scratch directory."""

import argparse
import asyncio
import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path


def backup(source, destination):
    with (
        closing(
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        ) as original,
        closing(sqlite3.connect(destination)) as copy,
    ):
        original.backup(copy)


def query(path, sql):
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        return db.execute(sql).fetchall()


def totals(rows):
    by_code = defaultdict(int)
    for _, _, _, currency, amount, *_ in rows:
        by_code[currency] += amount or 0
    return dict(by_code)


async def migrate(path):
    from sqlalchemy.ext.asyncio import create_async_engine

    from finfly.db.migration import upgrade

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{path.resolve()}", hide_parameters=True
    )
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            await conn.exec_driver_sql("BEGIN IMMEDIATE")
            await conn.run_sync(upgrade)
    finally:
        await engine.dispose()


def verify(source, scratch):
    from finfly.db.migration import SCHEMA_VERSION

    scratch.mkdir(mode=0o700, exist_ok=False)
    saved, working, restored, empty = (
        scratch / f"{name}.db"
        for name in ("backup", "migrated", "restored", "empty")
    )
    backup(source, saved)
    backup(saved, working)
    backup(saved, restored)
    assert working.read_bytes() == restored.read_bytes()
    asyncio.run(migrate(working))
    first = working.read_bytes()
    asyncio.run(migrate(working))
    assert first == working.read_bytes()
    asyncio.run(migrate(empty))
    before = query(saved, "SELECT * FROM transactions ORDER BY id")
    current_sql = """
        SELECT id, user_id, card_id, currency, amount_minor, kind,
               purchase_date, created_at
        FROM transactions ORDER BY id
    """
    after = query(working, current_sql)
    columns = {
        row[1] for row in query(saved, "PRAGMA table_info(transactions)")
    }
    if "amount_minor" in columns:
        expected = query(saved, current_sql)
        assert before == query(
            working, "SELECT * FROM transactions ORDER BY id"
        )
    else:
        expected = []
        legacy_sql = """
            SELECT id, user_id, card_id, currency, amount, is_transfer,
                   purchase_date, created_at
            FROM transactions ORDER BY id
        """
        for id_, user, card, code, value, transfer, day, created in query(
            saved, legacy_sql
        ):
            amount = int(
                abs(Decimal(str(value))).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                * 100
            )
            expected.append(
                (
                    id_,
                    user,
                    card,
                    code.strip().upper(),
                    amount or None,
                    "own_transfer" if transfer else "expense",
                    day,
                    created,
                )
            )
    assert after == expected
    assert totals(after) == totals(expected)
    assert query(empty, "SELECT COUNT(*) FROM transactions") == [(0,)]
    for table, order in (
        ("cards", "id"),
        ("analysis_settings", "user_id, name"),
        ("category_memory", "user_id, merchant_key"),
    ):
        if query(
            saved, f"SELECT name FROM sqlite_master WHERE name='{table}'"
        ):
            sql = f"SELECT * FROM {table} ORDER BY {order}"
            assert (
                query(saved, sql)
                == query(working, sql)
                == query(restored, sql)
            )
    for path in (saved, working, restored, empty):
        assert query(path, "PRAGMA integrity_check") == [("ok",)]
        assert not query(path, "PRAGMA foreign_key_check")
    for path in (working, empty):
        assert query(path, "PRAGMA user_version") == [(SCHEMA_VERSION,)]
    assert before == query(restored, "SELECT * FROM transactions ORDER BY id")
    currencies = sorted(code or "(unknown)" for code in totals(after))
    print(f"rows={len(after)} currencies={currencies} deltas=0")
    print(f"card_links={sum(row[2] is not None for row in after)} fk_errors=0")
    print(f"zero_drafts={sum(row[4] is None for row in after)}")
    print("integrity=ok empty=ok repeat_startup=ok restore=ok")


def synthetic_legacy(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE cards (
                id INTEGER PRIMARY KEY, user_id BIGINT NOT NULL,
                name TEXT NOT NULL, last4 TEXT, cashback TEXT NOT NULL
            );
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY, user_id BIGINT NOT NULL,
                card_id INTEGER REFERENCES cards(id) ON DELETE SET NULL,
                merchant TEXT NOT NULL, amount FLOAT NOT NULL,
                currency TEXT NOT NULL, purchase_date DATE,
                category TEXT NOT NULL, description TEXT NOT NULL,
                items JSON NOT NULL, raw_text TEXT NOT NULL,
                is_transfer BOOLEAN NOT NULL, category_edited BOOLEAN NOT NULL,
                processing_time FLOAT NOT NULL, created_at DATETIME NOT NULL
            );
            CREATE TABLE category_memory (
                user_id BIGINT, merchant_key TEXT, merchant TEXT,
                category TEXT,
                updated_at DATETIME, PRIMARY KEY (user_id, merchant_key)
            );
            CREATE TABLE analysis_settings (
                user_id BIGINT NOT NULL, name TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (user_id, name)
            );
            INSERT INTO cards VALUES (11, 1, 'Тестовая карта', '1234', '');
            INSERT INTO category_memory VALUES
                (1, 'store', 'Store', 'Продукты', '2026-10-31 13:00');
            INSERT INTO analysis_settings VALUES
                (1, 'timezone', '"Europe/Moscow"'), (1, 'advice:test', '{}');
            INSERT INTO transactions VALUES
                (8, 1, 11, 'Store', -10.025, 'USD', '2026-10-31', 'Другое',
                 '', '[]', '', 1, 1, 0, '2026-11-01 12:00:00'),
                (19, 1, NULL, 'Магазин', 500.30, 'RUB', '2026-11-03',
                 'Продукты', '', '[]', '', 0, 0, 0, '2026-11-04 12:00:00'),
                (21, 2, NULL, 'Test', 0, 'EUR', NULL, 'Другое',
                 '', '[]', '', 0, 0, 0, '2026-11-04 12:00:00');
        """)


def verify_synthetic(scratch):
    from finfly.db.migration import SchemaError

    scratch.mkdir(mode=0o700, exist_ok=False)
    source = scratch / "legacy.db"
    synthetic_legacy(source)
    verify(source, scratch / "legacy")
    current = scratch / "unversioned.db"
    backup(scratch / "legacy" / "migrated.db", current)
    with closing(sqlite3.connect(current)) as db:
        db.executescript("PRAGMA user_version=0;")
    verify(current, scratch / "mvp")

    bad = scratch / "invalid.db"
    backup(source, bad)
    with closing(sqlite3.connect(bad)) as db:
        # Fail after the first batch has already been inserted.
        db.executescript("""
            WITH RECURSIVE n(i) AS (
                SELECT 100 UNION ALL SELECT i+1 FROM n WHERE i < 600
            )
            INSERT INTO transactions
            SELECT i, 1, NULL, 'Test', 1,
                   CASE i WHEN 600 THEN 'BAD' ELSE 'RUB' END,
                   NULL, 'Другое', '', '[]', '', 0, 0, 0, '2026-11-04'
            FROM n;
        """)
    before = bad.read_bytes()
    try:
        asyncio.run(migrate(bad))
    except SchemaError:
        assert bad.read_bytes() == before
        assert query(bad, "PRAGMA user_version") == [(0,)]
        assert query(bad, "PRAGMA integrity_check") == [("ok",)]
    else:
        raise AssertionError("Invalid currency was accepted")
    print("rollback=ok")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--synthetic", metavar="PRIVATE_SCRATCH", type=Path)
    cli.add_argument("source", type=Path, nargs="?")
    cli.add_argument("private_scratch", type=Path, nargs="?")
    args = cli.parse_args()
    if args.synthetic and not args.source:
        verify_synthetic(args.synthetic)
    elif not args.synthetic and args.source and args.private_scratch:
        verify(args.source, args.private_scratch)
    else:
        cli.error("Use SOURCE PRIVATE_SCRATCH or --synthetic PRIVATE_SCRATCH.")

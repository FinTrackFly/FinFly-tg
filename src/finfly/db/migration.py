"""Transactional SQLite upgrade for the original FinFly schema."""

import json
from decimal import Decimal

from sqlalchemy import CheckConstraint, inspect
from sqlalchemy.exc import IntegrityError

from finfly.core.operations import normalize_currency, to_minor
from finfly.db.models import Base, Transaction

SCHEMA_VERSION = 2

LEGACY_COLUMNS = set(Transaction.__table__.columns.keys()) - {
    "amount_minor",
    "kind",
    "chat_id",
    "message_id",
    "file_unique_id",
    "edited_fields",
} | {"amount", "is_transfer"}


class SchemaError(ValueError):
    pass


def describe_schema(inspector, version):
    tables = set(inspector.get_table_names())
    expected = Base.metadata.tables
    if tables - expected.keys() or ("transactions" not in tables and tables):
        raise SchemaError("Несовместимый набор таблиц FinFly в SQLite.")
    if version and tables != expected.keys():
        raise SchemaError(
            "В версионированной схеме SQLite отсутствуют таблицы."
        )
    if not tables:
        return "empty"

    columns = {
        table: {c["name"] for c in inspector.get_columns(table)}
        for table in tables
    }
    legacy = version == 0 and columns["transactions"] == LEGACY_COLUMNS
    for table in tables:
        model = expected[table]
        names = (
            LEGACY_COLUMNS
            if table == "transactions" and legacy
            else set(model.columns.keys())
        )
        pk = inspector.get_pk_constraint(table)["constrained_columns"]
        if columns[table] != names or pk != list(
            model.primary_key.columns.keys()
        ):
            raise SchemaError(
                f"Несовместимая структура таблицы SQLite: {table}."
            )
        if table in {"transactions", "cards"}:
            id_column = next(
                item
                for item in inspector.get_columns(table)
                if item["name"] == "id"
            )
            if str(id_column["type"]) != "INTEGER":
                raise SchemaError(
                    f"В таблице SQLite {table} нужен целочисленный ID."
                )

    if not legacy:
        if {"cards", "category_memory"} - tables:
            raise SchemaError("В схеме MVP SQLite отсутствуют таблицы.")
        if not any(
            fk["constrained_columns"] == ["card_id"]
            and fk["referred_table"] == "cards"
            and fk["referred_columns"] == ["id"]
            and fk["options"].get("ondelete") == "SET NULL"
            for fk in inspector.get_foreign_keys("transactions")
        ):
            raise SchemaError(
                "В схеме MVP SQLite отсутствует связь с картами."
            )
        keys = {
            tuple(item["column_names"])
            for item in inspector.get_unique_constraints("transactions")
        }
        checks = {
            "".join(item["sqltext"].split())
            for item in inspector.get_check_constraints("transactions")
        }
        required_checks = {
            "".join(str(item.sqltext).split())
            for item in Transaction.__table__.constraints
            if isinstance(item, CheckConstraint)
        }
        if (
            not {
                ("user_id", "chat_id", "message_id"),
                ("user_id", "file_unique_id"),
            }
            <= keys
            or not required_checks <= checks
        ):
            raise SchemaError(
                "В таблице операций SQLite отсутствуют ограничения MVP."
            )
    return "legacy" if legacy else "mvp"


def upgrade(connection) -> None:
    """Вызывается внутри BEGIN IMMEDIATE, включая DDL и смену версии."""
    version = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
    if version not in (0, 1, SCHEMA_VERSION):
        raise SchemaError(f"Версия схемы SQLite {version} не поддерживается.")
    schema = describe_schema(inspect(connection), version)
    if version == SCHEMA_VERSION:
        if not monotonic_ids(connection):
            raise SchemaError(
                "Отсутствуют непереиспользуемые ID карт и операций."
            )
        return
    if schema == "legacy":
        try:
            upgrade_legacy(connection)
        except IntegrityError:
            raise SchemaError(
                "Миграция SQLite прервана: нарушена целостность записей."
            ) from None
        except (ValueError, ArithmeticError):
            raise SchemaError(
                "Миграция SQLite прервана: некорректная сумма или валюта."
            ) from None
    else:
        Base.metadata.create_all(connection)
    if schema != "empty":
        ensure_monotonic_ids(connection)
        clear_obsolete_references(connection)
    if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
        raise SchemaError("Обнаружена нарушенная связь при миграции SQLite.")
    connection.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")


def monotonic_ids(connection):
    definitions = dict(
        connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type = 'table' AND name IN ('cards', 'transactions')"
        ).all()
    )
    return len(definitions) == 2 and all(
        "AUTOINCREMENT" in sql.upper() for sql in definitions.values()
    )


def ensure_monotonic_ids(connection):
    if monotonic_ids(connection):
        return
    sequence_exists = connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE name = 'sqlite_sequence'"
    ).scalar()
    sequences = (
        connection.exec_driver_sql(
            "SELECT name, seq FROM sqlite_sequence "
            "WHERE name IN ('cards', 'transactions')"
        ).all()
        if sequence_exists
        else ()
    )
    for name in ("transactions", "cards"):
        connection.exec_driver_sql(f"ALTER TABLE {name} RENAME TO {name}_v1")
        connection.exec_driver_sql(f"DROP INDEX IF EXISTS ix_{name}_user_id")
    Base.metadata.create_all(connection)
    for name in ("cards", "transactions"):
        columns = ", ".join(Base.metadata.tables[name].columns.keys())
        connection.exec_driver_sql(
            f"INSERT INTO {name} ({columns}) SELECT {columns} FROM {name}_v1"
        )
    for name in ("transactions", "cards"):
        connection.exec_driver_sql(f"DROP TABLE {name}_v1")
    for name, sequence in sequences:
        connection.exec_driver_sql(
            "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = ?",
            (sequence, name),
        )


def clear_obsolete_references(connection):
    rows = connection.exec_driver_sql(
        "SELECT user_id, name, value FROM analysis_settings "
        "WHERE name IN ('stats_view', 'cashback_rules')"
    ).all()
    cards = {}
    for user_id, card_id in connection.exec_driver_sql(
        "SELECT user_id, id FROM cards"
    ):
        cards.setdefault(user_id, set()).add(card_id)
    for user_id, name, raw in rows:
        try:
            current = json.loads(raw)
        except ValueError:
            continue
        owned = cards.get(user_id, ())
        if name == "stats_view" and isinstance(current, dict):
            filtered = dict(current)
            card_id = filtered.get("card_id")
            if card_id is not None and (
                type(card_id) is not int or card_id not in owned
            ):
                filtered.pop("card_id")
        elif name == "cashback_rules" and isinstance(current, list):
            filtered = [
                rule
                for rule in current
                if isinstance(rule, dict)
                and type(rule.get("card_id")) is int
                and rule["card_id"] in owned
            ]
        else:
            continue
        if filtered != current:
            connection.exec_driver_sql(
                "UPDATE analysis_settings SET value = ? "
                "WHERE user_id = ? AND name = ?",
                (json.dumps(filtered, ensure_ascii=False), user_id, name),
            )
    connection.exec_driver_sql(
        "DELETE FROM analysis_settings WHERE name LIKE 'ack:%' "
        "AND NOT EXISTS (SELECT 1 FROM transactions "
        "WHERE transactions.user_id = analysis_settings.user_id "
        "AND 'ack:' || transactions.id = analysis_settings.name)"
    )


def upgrade_legacy(connection):
    connection.exec_driver_sql(
        "ALTER TABLE transactions RENAME TO transactions_legacy"
    )
    connection.exec_driver_sql("DROP INDEX IF EXISTS ix_transactions_user_id")
    Base.metadata.create_all(connection)
    result = connection.exec_driver_sql("SELECT * FROM transactions_legacy")
    fields = (
        "id",
        "user_id",
        "card_id",
        "merchant",
        "amount_minor",
        "currency",
        "purchase_date",
        "category",
        "description",
        "items",
        "raw_text",
        "kind",
        "category_edited",
        "edited_fields",
        "processing_time",
        "created_at",
    )
    for batch in result.mappings().partitions(500):
        rows = []
        for old in batch:
            amount = abs(Decimal(str(old["amount"])))
            values = dict(old)
            values.update(
                amount_minor=to_minor(amount, allow_zero=True) or None,
                currency=normalize_currency(old["currency"]),
                kind="own_transfer" if old["is_transfer"] else "expense",
                edited_fields='["category"]'
                if old["category_edited"]
                else "[]",
            )
            if old["is_transfer"]:
                values["category"] = "Свой перевод"
            rows.append(tuple(values[name] for name in fields))
        placeholders = ", ".join("?" for _ in fields)
        connection.exec_driver_sql(
            f"INSERT INTO {Transaction.__tablename__} ({', '.join(fields)}) "
            f"VALUES ({placeholders})",
            rows,
        )
    connection.exec_driver_sql("DROP TABLE transactions_legacy")

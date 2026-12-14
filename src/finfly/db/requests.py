import json
from datetime import datetime

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.sqlite import insert

from finfly.core.operations import (
    CLARIFICATION_VALUES,
    OperationType,
    normalize_currency,
    operation_category,
    to_minor,
)
from finfly.core.utils import normalize_merchant
from finfly.core.texts import NO_MERCHANT
from finfly.db.engine import session_maker
from finfly.db.models import AnalysisSetting, Card, CategoryMemory, Transaction

###
### Операции
###


def source_query(user_id, chat_id=None, message_id=None, file_unique_id=None):
    keys = []
    if chat_id is not None and message_id is not None:
        keys.append(
            (Transaction.chat_id == chat_id)
            & (Transaction.message_id == message_id)
        )
    if file_unique_id:
        keys.append(Transaction.file_unique_id == file_unique_id)
    if keys:
        return (
            select(Transaction)
            .where(Transaction.user_id == user_id, or_(*keys))
            .order_by(Transaction.id)
        )
    return None


async def get_source_transaction(user_id, **source):
    query = source_query(user_id, **source)
    if query is None:
        return None
    async with session_maker() as session:
        return await session.scalar(query)


async def check_card(session, user_id, card_id):
    if card_id is not None and not await session.scalar(
        select(Card.id).where(Card.id == card_id, Card.user_id == user_id)
    ):
        raise ValueError("Карта недоступна.")


async def add_transaction(*, manual=False, **fields) -> Transaction:
    """Результат модели не заменяет запись, подтверждённую пользователем."""
    if "amount" in fields:
        fields["amount_minor"] = to_minor(fields.pop("amount"))
        fields.setdefault("kind", OperationType.EXPENSE)
    if fields.get("currency") is not None:
        fields["currency"] = normalize_currency(fields["currency"])
    kind = fields.get("kind")
    if kind is not None:
        fields["kind"] = OperationType(kind)
    fields["category"] = operation_category(kind, fields.get("category"))
    user_id = fields["user_id"]
    query = source_query(
        user_id,
        **{
            key: fields.get(key)
            for key in ("chat_id", "message_id", "file_unique_id")
        },
    )
    async with session_maker() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        if query is not None and (saved := await session.scalar(query)):
            if manual:
                await check_card(session, user_id, fields.get("card_id"))
                changes = set()
                for field in (
                    "kind",
                    "merchant",
                    "amount_minor",
                    "currency",
                    "purchase_date",
                    "category",
                    "card_id",
                ):
                    value = fields.get(field)
                    if getattr(saved, field) != value:
                        setattr(saved, field, value)
                        changes.add(
                            {"amount_minor": "amount"}.get(field, field)
                        )
                saved.edited_fields = sorted(
                    set(saved.edited_fields) | changes
                )
                saved.category_edited |= "category" in changes
                saved.description = ""
                await session.commit()
            return saved
        await check_card(session, user_id, fields.get("card_id"))
        statement = insert(Transaction).values(**fields)
        if query is not None:
            statement = statement.on_conflict_do_nothing()
        saved = await session.scalar(statement.returning(Transaction))
        if saved is None:
            saved = await session.scalar(query)
        await session.commit()
        return saved


async def get_transaction(user_id: int, tx_id: int) -> Transaction | None:
    """Возвращает операцию пользователя по id."""
    async with session_maker() as session:
        return await session.scalar(
            select(Transaction).where(
                Transaction.id == tx_id,
                Transaction.user_id == user_id,
            )
        )


async def get_last_transactions(
    user_id: int,
    limit: int,
) -> list[Transaction]:
    """Возвращает последние операции пользователя (новые сверху)."""
    async with session_maker() as session:
        result = await session.scalars(
            select(Transaction)
            .where(Transaction.user_id == user_id)
            .order_by(Transaction.id.desc())
            .limit(limit)
        )
        return list(result)


async def count_undated(user_id: int) -> int:
    async with session_maker() as session:
        return await session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.purchase_date.is_(None),
            )
        )


async def history_page(
    user_id: int, view: str, page: int, limit: int, merchant: str = ""
):
    checks = []
    for field, values in CLARIFICATION_VALUES.items():
        column = getattr(
            Transaction, field if field != "amount" else "amount_minor"
        )
        checks.extend(
            column.is_(value) if value is None else column == value
            for value in values
        )
    pending_filter = or_(*checks)
    view_filters = {
        "pending": pending_filter,
        "undated": Transaction.purchase_date.is_(None),
        "income": Transaction.kind == OperationType.INCOME,
        "expense": Transaction.kind.in_(
            (OperationType.EXPENSE, OperationType.REFUND)
        ),
    }
    if merchant:
        # SQLite LOWER does not case-fold Cyrillic. Store no extra index for
        # this paginated search and fold the user's own merchant names here.
        rows = await get_transactions_since(user_id)
        matches = sorted(
            (
                tx
                for tx in rows
                if merchant.casefold() in tx.merchant.casefold()
            ),
            key=lambda tx: tx.id,
            reverse=True,
        )
        last_page = max(0, (len(matches) - 1) // limit)
        page = min(max(0, page), last_page)
        return matches[page * limit : (page + 1) * limit], page, last_page, 0
    user_filter = Transaction.user_id == user_id
    count = select(func.count()).select_from(Transaction).where(user_filter)
    async with session_maker() as session:
        pending = await session.scalar(count.where(pending_filter))
        query = select(Transaction).where(user_filter)
        condition = view_filters.get(view)
        if condition is not None:
            query = query.where(condition)
            count = count.where(condition)
        total = pending if view == "pending" else await session.scalar(count)
        last_page = max(0, (total - 1) // limit)
        page = min(max(0, page), last_page)
        rows = await session.scalars(
            query.order_by(Transaction.id.desc())
            .offset(page * limit)
            .limit(limit)
        )
        return list(rows), page, last_page, pending


async def erase_user_data(user_id: int) -> None:
    async with session_maker.begin() as session:
        for model in (Transaction, Card, CategoryMemory, AnalysisSetting):
            await session.execute(
                delete(model).where(model.user_id == user_id)
            )


async def get_transactions_since(
    user_id: int,
    since: datetime | None = None,
) -> list[Transaction]:
    """Возвращает операции, добавленные начиная с since (None — все)."""
    query = select(Transaction).where(Transaction.user_id == user_id)
    if since is not None:
        query = query.where(Transaction.created_at >= since)
    async with session_maker() as session:
        return list(await session.scalars(query))


async def update_transaction(user_id: int, tx_id: int, **fields):
    """Проверяет владельца и записывает только реально изменённые поля."""
    if "is_transfer" in fields:
        transfer = fields.pop("is_transfer")
        fields.setdefault(
            "kind",
            OperationType.OWN_TRANSFER if transfer else OperationType.EXPENSE,
        )
    async with session_maker() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        tx = await session.scalar(
            select(Transaction).where(
                Transaction.id == tx_id,
                Transaction.user_id == user_id,
            )
        )
        if tx is None:
            return None
        if "amount" in fields:
            fields["amount_minor"] = to_minor(fields.pop("amount"))
        if "currency" in fields:
            fields["currency"] = normalize_currency(fields["currency"])
        if "card_id" in fields:
            await check_card(session, user_id, fields["card_id"])
        if "kind" in fields:
            fields["kind"] = OperationType(fields["kind"])
            if fields["kind"] != tx.kind:
                fields.setdefault("category", None)
        if "category" in fields:
            fields["category"] = operation_category(
                fields.get("kind", tx.kind), fields["category"]
            )
        changed = []
        for field, value in fields.items():
            if getattr(tx, field) != value:
                setattr(tx, field, value)
                changed.append({"amount_minor": "amount"}.get(field, field))
        if changed:
            tx.edited_fields = sorted(set(tx.edited_fields) | set(changed))
            tx.category_edited = tx.category_edited or "category" in changed
        key = normalize_merchant(tx.merchant)
        if (
            "category" in fields
            and tx.kind == OperationType.EXPENSE
            and tx.category
            and tx.merchant != NO_MERCHANT
            and key
        ):
            memory = insert(CategoryMemory).values(
                user_id=user_id,
                merchant_key=key,
                merchant=tx.merchant,
                category=tx.category,
            )
            await session.execute(
                memory.on_conflict_do_update(
                    index_elements=[
                        CategoryMemory.user_id,
                        CategoryMemory.merchant_key,
                    ],
                    set_={
                        "merchant": tx.merchant,
                        "category": tx.category,
                        "updated_at": func.now(),
                    },
                )
            )
        await session.commit()
        return tx


async def delete_transaction(user_id: int, tx_id: int) -> None:
    """Удаляет операцию пользователя."""
    async with session_maker() as session:
        await session.execute(
            delete(Transaction).where(
                Transaction.id == tx_id,
                Transaction.user_id == user_id,
            )
        )
        await session.commit()


###
### Карты
###


async def get_cards(user_id: int) -> list[Card]:
    """Возвращает карты пользователя."""
    async with session_maker() as session:
        result = await session.scalars(
            select(Card).where(Card.user_id == user_id).order_by(Card.id)
        )
        return list(result)


async def add_card(
    user_id: int,
    name: str,
    last4: str | None,
    cashback: str,
) -> Card:
    """Добавляет карту пользователю."""
    async with session_maker() as session:
        card = Card(
            user_id=user_id,
            name=name,
            last4=last4,
            cashback=cashback,
        )
        session.add(card)
        await session.commit()
        return card


async def update_card(user_id: int, card_id: int, **fields) -> Card | None:
    async with session_maker.begin() as session:
        return await session.scalar(
            update(Card)
            .where(Card.id == card_id, Card.user_id == user_id)
            .values(**fields)
            .returning(Card)
        )


async def update_cashback_rule(user_id: int, key: tuple, rule: dict | None):
    async with session_maker() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        await check_card(session, user_id, key[0])
        option = await session.get(
            AnalysisSetting, (user_id, "cashback_rules")
        )
        rules = []
        if option:
            try:
                saved = json.loads(option.value)
            except ValueError:
                saved = None
            if isinstance(saved, list):
                rules = [
                    item
                    for item in saved
                    if isinstance(item, dict)
                    and (
                        item.get("card_id"),
                        item.get("currency"),
                        item.get("category"),
                    )
                    != key
                ]
        if rule is not None:
            rules.append(rule)
        if option is None:
            option = AnalysisSetting(user_id=user_id, name="cashback_rules")
            session.add(option)
        option.value = json.dumps(rules, ensure_ascii=False)
        await clear_card_advice(session, user_id)
        await session.commit()


async def clear_card_advice(session, user_id):
    await session.execute(
        delete(AnalysisSetting).where(
            AnalysisSetting.user_id == user_id,
            AnalysisSetting.name == "last_advice",
        )
    )


async def delete_card(user_id: int, card_id: int) -> bool:
    """Удаляет карту, у её операций счёт становится «не указан»."""
    async with session_maker() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        if not await session.scalar(
            select(Card.id).where(Card.id == card_id, Card.user_id == user_id)
        ):
            return False
        await session.execute(
            update(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.card_id == card_id,
            )
            .values(card_id=None)
        )
        await session.execute(
            delete(Card).where(Card.id == card_id, Card.user_id == user_id)
        )
        for name in ("stats_view", "cashback_rules"):
            option = await session.get(AnalysisSetting, (user_id, name))
            if option is None:
                continue
            try:
                value = json.loads(option.value)
            except ValueError:
                continue
            if name == "stats_view" and isinstance(value, dict):
                if value.get("card_id") == card_id:
                    value.pop("card_id")
            elif name == "cashback_rules" and isinstance(value, list):
                value = [
                    rule
                    for rule in value
                    if not isinstance(rule, dict)
                    or rule.get("card_id") != card_id
                ]
            option.value = json.dumps(value, ensure_ascii=False)
        await clear_card_advice(session, user_id)
        await session.commit()
        return True


###
### Память о пользователе
###


async def remember_category(
    user_id: int,
    merchant: str,
    category: str,
) -> None:
    """Запоминает, к какой категории пользователь относит магазин."""
    key = normalize_merchant(merchant)
    if not key:
        return
    async with session_maker() as session:
        memory = await session.get(CategoryMemory, (user_id, key))
        if memory is None:
            session.add(
                CategoryMemory(
                    user_id=user_id,
                    merchant_key=key,
                    merchant=merchant,
                    category=category,
                )
            )
        else:
            memory.merchant = merchant
            memory.category = category
        await session.commit()


async def get_remembered_category(user_id: int, merchant: str) -> str | None:
    """Возвращает категорию, которую пользователь выбирал для магазина."""
    async with session_maker() as session:
        memory = await session.get(
            CategoryMemory,
            (user_id, normalize_merchant(merchant)),
        )
        return memory.category if memory else None


async def get_category_memory(
    user_id: int,
    limit: int,
) -> list[CategoryMemory]:
    """Возвращает последние правки категорий пользователя."""
    async with session_maker() as session:
        result = await session.scalars(
            select(CategoryMemory)
            .where(CategoryMemory.user_id == user_id)
            .order_by(CategoryMemory.updated_at.desc())
            .limit(limit)
        )
        return list(result)

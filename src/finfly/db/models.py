from datetime import date, datetime
<<<<<<< HEAD
=======
from decimal import Decimal
>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)

from sqlalchemy import (
    JSON,
    BigInteger,
<<<<<<< HEAD
    ForeignKey,
    String,
    Text,
=======
    CheckConstraint,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)
    func,
)
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

<<<<<<< HEAD
=======
from finfly.core.operations import OperationType, to_minor

>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)

class Base(AsyncAttrs, DeclarativeBase):
    pass


class Card(Base):
    """Карта (счёт) пользователя и условия кэшбэка по ней."""

    __tablename__ = "cards"
<<<<<<< HEAD
=======
    __table_args__ = {"sqlite_autoincrement": True}
>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(64))
    last4: Mapped[str | None] = mapped_column(String(4))
    cashback: Mapped[str] = mapped_column(Text, default="")


class Transaction(Base):
<<<<<<< HEAD
    """Операция (расход), полученная из чека или выписки."""

    __tablename__ = "transactions"
=======
    """Операция или черновик пользователя."""

    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint(
            "amount_minor IS NULL OR "
            "(typeof(amount_minor) = 'integer' AND amount_minor > 0)"
        ),
        CheckConstraint(
            "kind IS NULL OR kind IN "
            "('expense', 'income', 'own_transfer', 'refund')"
        ),
        CheckConstraint(
            "currency IS NULL OR currency IN "
            "('RUB', 'USD', 'EUR', 'GBP', 'CNY', 'KZT')"
        ),
        CheckConstraint("(chat_id IS NULL) = (message_id IS NULL)"),
        UniqueConstraint("user_id", "chat_id", "message_id"),
        UniqueConstraint("user_id", "file_unique_id"),
        {"sqlite_autoincrement": True},
    )
>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    card_id: Mapped[int | None] = mapped_column(
        ForeignKey("cards.id", ondelete="SET NULL"),
    )
    merchant: Mapped[str] = mapped_column(String(128))
<<<<<<< HEAD
    amount: Mapped[float]
    currency: Mapped[str] = mapped_column(String(3))
    purchase_date: Mapped[date | None]
    category: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)
    raw_text: Mapped[str] = mapped_column(Text, default="")
    # Перевод между собственными счетами — не учитывается в расходах
    is_transfer: Mapped[bool] = mapped_column(default=False)
=======
    amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str | None] = mapped_column(String(3))
    kind: Mapped[str | None] = mapped_column(String(12))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    file_unique_id: Mapped[str | None] = mapped_column(String(128))
    purchase_date: Mapped[date | None]
    category: Mapped[str | None] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list] = mapped_column(JSON, default=list)
    raw_text: Mapped[str] = mapped_column(Text, default="")
    edited_fields: Mapped[list[str]] = mapped_column(JSON, default=list)
>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)
    # Пользователь исправлял категорию вручную (для метрик)
    category_edited: Mapped[bool] = mapped_column(default=False)
    processing_time: Mapped[float] = mapped_column(default=0.0)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

<<<<<<< HEAD
=======
    @property
    def amount(self):
        if self.amount_minor is not None:
            return Decimal(self.amount_minor).scaleb(-2)
        return None

    @amount.setter
    def amount(self, value):
        self.amount_minor = to_minor(value)
        if "kind" not in self.__dict__:
            self.kind = OperationType.EXPENSE

    @property
    def is_transfer(self) -> bool:
        return self.kind == OperationType.OWN_TRANSFER

    @property
    def is_refund(self) -> bool:
        return self.kind == OperationType.REFUND

    @property
    def is_draft(self) -> bool:
        return any(
            field is None
            for field in (self.kind, self.amount_minor, self.currency)
        )

>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)

class CategoryMemory(Base):
    """Память о пользователе: какую категорию он выбрал для магазина."""

    __tablename__ = "category_memory"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    merchant_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    merchant: Mapped[str] = mapped_column(String(128))
    category: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        onupdate=func.now(),
    )
<<<<<<< HEAD
=======


class AnalysisSetting(Base):
    __tablename__ = "analysis_settings"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
>>>>>>> 4ace2a6 (добавить проверку распознанных данных в LangGraph и логирование вызовов модели)

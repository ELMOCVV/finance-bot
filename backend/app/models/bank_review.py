"""Банківські операції, які вже розібрані звіркою (див. bot/services/daily_review.py).

Зберігається в БД, а не в памʼяті, щоб питання «що це за витрата?» і рішення
користувача («не враховувати», «вже вніс») переживали рестарт/деплой.

status:
  asked    — бот спитав і чекає відповіді (tg_message_id — питання в чаті)
  recorded — користувач підтвердив, створено транзакцію (transaction_id)
  linked   — звʼязано з тим, що користувач вніс сам (transaction_id або переказ)
  skipped  — «не враховувати»
"""
from datetime import datetime

from sqlalchemy import BigInteger, String, Float, Integer, ForeignKey, DateTime, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class BankReview(Base):
    __tablename__ = "bank_reviews"
    __table_args__ = (UniqueConstraint("user_id", "external_id", name="uq_bank_review_user_ext"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)
    tx_type: Mapped[str] = mapped_column(String(16), nullable=False, default="expense")
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="UAH")
    description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    mcc: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Час операції в банку (UTC)
    op_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Запропонована категорія для «Внести как есть»
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="asked")
    tg_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())

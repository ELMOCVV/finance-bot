"""Щоденна звірка витрат з випискою Monobank (bot/services/daily_review.py)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import bot.main as bot_main
from app.database import AsyncSessionLocal
from app.main import app
from app.models import (
    Account, BankCard, BankConnection, BankReview, Category, Transaction, Transfer, User,
)
from app.services import token_crypto, transaction_service
from app.services.monobank_service import monobank_service
from bot.handlers import daily_review as rh
from bot.handlers import monobank as mh
from bot.services import category_matcher, daily_review as svc
from conftest import wipe_db

OWNER = 777000222
# 10 грудня 2026, 20:00 за Києвом (UTC+2)
NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)


def ts(hours_ago: float) -> int:
    return int((NOW - timedelta(hours=hours_ago)).timestamp())


def utc(hours_ago: float) -> datetime:
    return (NOW - timedelta(hours=hours_ago)).replace(tzinfo=None)


class FakeBot:
    id = 1

    def __init__(self):
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.sent.append({"chat_id": chat_id, "text": text, "markup": reply_markup})
        return SimpleNamespace(message_id=500 + len(self.sent))

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        self.edited.append({"message_id": message_id, "text": text})


class FakeMessage:
    def __init__(self, bot, text=None, reply_to=None):
        self.bot, self.text = bot, text
        self.chat = SimpleNamespace(id=OWNER)
        self.reply_to_message = SimpleNamespace(message_id=reply_to) if reply_to else None
        self.answers: list[str] = []
        self.edits: list[str] = []

    async def answer(self, text, **kw):
        self.answers.append(text)

    async def edit_text(self, text, **kw):
        self.edits.append(text)

    async def edit_reply_markup(self, **kw):
        pass


class FakeCallback:
    def __init__(self, bot, data):
        self.bot, self.data = bot, data
        self.message = FakeMessage(bot)
        self.answered: list = []

    async def answer(self, text=None, **kw):
        self.answered.append(text)


def item(id_, amount_uah, hours_ago, desc, mcc=5411, hold=False):
    return {"id": id_, "amount": int(round(-amount_uah * 100)), "time": ts(hours_ago),
            "description": desc, "mcc": mcc, "hold": hold}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def fake_bot(monkeypatch):
    fb = FakeBot()
    monkeypatch.setattr(bot_main, "bot", fb)
    return fb


@pytest.fixture
def statement(monkeypatch):
    items: list[dict] = []

    async def fake_statement(token, account_id, from_ts, to_ts):
        return [i for i in items if from_ts <= i["time"] <= to_ts]

    async def fake_to_uah(amount, currency):
        return amount

    async def fake_match(description, hint, tx_type, user_categories):
        food = next(c for c in user_categories if c["name"] == "Еда")
        other = next(c for c in user_categories if c["name"] == "Другое")
        pick = food if "кофе" in description.lower() or hint else other
        return {"matched_id": pick["id"], "name": pick["name"]}

    monkeypatch.setattr(monobank_service, "get_statement", fake_statement)
    monkeypatch.setattr(token_crypto, "decrypt_token", lambda t: "tok")
    monkeypatch.setattr(transaction_service.exchange_rate_service, "to_uah", fake_to_uah)
    monkeypatch.setattr(category_matcher, "match_category", fake_match)
    return items


def seed(client):
    async def _seed():
        await wipe_db()
        async with AsyncSessionLocal() as db:
            user = User(telegram_id=OWNER)
            db.add(user)
            await db.flush()
            mono = Account(user_id=user.id, name="Monobank", currency="UAH", balance=1000.0)
            cash = Account(user_id=user.id, name="Наличные", currency="UAH", balance=0.0)
            db.add_all([mono, cash])
            await db.flush()
            food = Category(user_id=user.id, name="Еда", type="expense")
            other = Category(user_id=user.id, name="Другое", type="expense")
            db.add_all([food, other])
            conn = BankConnection(user_id=user.id, encrypted_token="x")
            db.add(conn)
            await db.flush()
            db.add(BankCard(connection_id=conn.id, mono_account_id="acc1", currency_code=980,
                            account_id=mono.id, is_tracked=True))
            # Ручні записи користувача: кава без копійок і зняття готівки переказом
            db.add(Transaction(user_id=user.id, account_id=mono.id, type="expense", amount=35,
                               amount_uah=35, description="кофе", date=utc(3)))
            db.add(Transfer(user_id=user.id, from_account_id=mono.id, to_account_id=cash.id,
                            amount=200, amount_uah=200, date=utc(5)))
            await db.commit()
            ids = SimpleNamespace(user=user.id, mono=mono.id, food=food.id, other=other.id, conn=conn.id)
        async with AsyncSessionLocal() as db:
            ids.db_user = await db.get(User, ids.user)
        return ids
    return client.portal.call(_seed)


def reviews(client, user_id):
    async def _q():
        async with AsyncSessionLocal() as db:
            return {r.external_id: r for r in (await db.execute(
                select(BankReview).where(BankReview.user_id == user_id)
            )).scalars().all()}
    return client.portal.call(_q)


def test_daily_review_links_asks_and_records(client, fake_bot, statement):
    ids = seed(client)
    statement.extend([
        item("m-coffee", 35.47, 2.5, "Aroma Kava"),          # є вручну як 35 — звʼязати
        item("m-atm", 200, 5, "Банкомат"),                  # переказ у готівку — звʼязати
        item("m-shop", 336.50, 4, "Kyset 732"),             # не внесено — спитати
        item("m-old", 90, 30, "Сільпо"),                    # вчора, не внесено — спитати
        item("m-hold", 50, 1, "Таксі", hold=True),          # hold — ігнорувати
    ])

    stats = client.portal.call(lambda: svc.review_user(fake_bot, ids.user, now=NOW))
    assert (stats["linked"], stats["asked"], stats["today"]) == (2, 2, 3)

    rv = reviews(client, ids.user)
    assert {k: r.status for k, r in rv.items()} == {
        "m-coffee": "linked", "m-atm": "linked", "m-shop": "asked", "m-old": "asked",
    }

    async def coffee_tx():
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(Transaction).where(Transaction.description == "кофе"))).scalar_one()
    tx = client.portal.call(coffee_tx)
    assert (tx.external_id, tx.merchant) == ("m-coffee", "Aroma Kava")

    summary, *questions = fake_bot.sent
    assert "Сверка за 10 декабря" in summary["text"] and "Не внесено: 2" in summary["text"]
    assert len(questions) == 2 and "336.50 UAH" in questions[1]["text"] + questions[0]["text"]
    assert all(rv[k].tg_message_id for k in ("m-shop", "m-old"))

    # Reply коментарем → витрата з описом-коментарем, продавець з виписки
    shop = rv["m-shop"]
    msg = FakeMessage(fake_bot, text="кофе и печенье для офиса", reply_to=shop.tg_message_id)
    found = client.portal.call(lambda: rh.reply_to_review(msg, ids.db_user))
    assert found and found["review"].id == shop.id
    client.portal.call(lambda: rh.review_comment(msg, ids.db_user, found["review"]))

    async def shop_tx():
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(Transaction).where(Transaction.external_id == "m-shop"))).scalar_one()
    tx = client.portal.call(shop_tx)
    assert (tx.amount, tx.description, tx.merchant, tx.category_id, tx.source) == \
        (336.5, "кофе и печенье для офиса", "Kyset 732", ids.food, "monobank")
    assert tx.date == utc(4).replace(microsecond=0)
    assert "Записал" in msg.answers[0]

    # Не reply і reply на чуже повідомлення — фільтр не чіпає
    assert client.portal.call(lambda: rh.reply_to_review(FakeMessage(fake_bot, text="привет"), ids.db_user)) is False
    assert client.portal.call(
        lambda: rh.reply_to_review(FakeMessage(fake_bot, text="x", reply_to=1), ids.db_user)) is False

    # «Не учитывать» на вчорашню
    old = rv["m-old"]
    cb = FakeCallback(fake_bot, f"rv:skip:{old.id}")
    client.portal.call(lambda: rh.review_skip(cb, ids.db_user))
    assert "Не учитываю" in cb.message.edits[0]

    # Повторний запуск нічого не питає вдруге і не дублює транзакції
    fake_bot.sent.clear()
    stats = client.portal.call(lambda: svc.review_user(fake_bot, ids.user, now=NOW + timedelta(minutes=5)))
    assert (stats["asked"], stats["linked"]) == (0, 0)
    assert "Всё внесено" in fake_bot.sent[0]["text"] and len(fake_bot.sent) == 1

    # Повторне натискання на вже розібране
    cb = FakeCallback(fake_bot, f"rv:ok:{old.id}")
    client.portal.call(lambda: rh.review_ok(cb, ids.db_user))
    assert cb.answered == ["Эта операция уже разобрана"]

    # Миттєве підтвердження Monobank теж не перепитує розібрані операції
    fake_bot.sent.clear()
    client.portal.call(lambda: mh._process_statement_item(ids.conn, "acc1", item("m-old", 90, 30, "Сільпо")))
    client.portal.call(lambda: mh._process_statement_item(ids.conn, "acc1", item("m-coffee", 35.47, 2.5, "Aroma")))
    assert fake_bot.sent == []


def test_instant_skip_persists_and_evening_skips_it(client, fake_bot, statement):
    ids = seed(client)
    op = item("m-new", 120, 1, "Новус")
    client.portal.call(lambda: mh._process_statement_item(ids.conn, "acc1", op))
    pid = fake_bot.sent[-1]["markup"].inline_keyboard[0][0].callback_data.split(":")[2]
    cb = FakeCallback(fake_bot, f"mono:skip:{pid}")
    client.portal.call(lambda: mh.mono_confirm_skip(cb, ids.db_user))
    assert reviews(client, ids.user)["m-new"].status == "skipped"

    statement.append(op)
    stats = client.portal.call(lambda: svc.review_user(fake_bot, ids.user, now=NOW))
    assert stats["asked"] == 0


def test_instant_confirm_after_evening_question_does_not_duplicate(client, fake_bot, statement):
    ids = seed(client)
    op = item("m-dup", 77, 1, "Ашан")
    client.portal.call(lambda: mh._process_statement_item(ids.conn, "acc1", op))
    pid = fake_bot.sent[-1]["markup"].inline_keyboard[0][0].callback_data.split(":")[2]

    statement.append(op)
    client.portal.call(lambda: svc.review_user(fake_bot, ids.user, now=NOW))
    review = reviews(client, ids.user)["m-dup"]
    assert review.status == "asked"

    # Відповів на старе миттєве підтвердження → записано, вечірнє питання закрито
    client.portal.call(lambda: mh.mono_confirm_ok(FakeCallback(fake_bot, f"mono:ok:{pid}"), ids.db_user))
    assert reviews(client, ids.user)["m-dup"].status == "recorded"
    cb = FakeCallback(fake_bot, f"rv:ok:{review.id}")
    client.portal.call(lambda: rh.review_ok(cb, ids.db_user))
    assert cb.answered == ["Эта операция уже разобрана"]

    async def count():
        async with AsyncSessionLocal() as db:
            return len((await db.execute(select(Transaction).where(Transaction.external_id == "m-dup"))).all())
    assert client.portal.call(count) == 1


def test_quiet_day_sends_nothing(client, fake_bot, statement):
    ids = seed(client)
    client.portal.call(lambda: svc.review_user(fake_bot, ids.user, now=NOW))
    assert fake_bot.sent == []

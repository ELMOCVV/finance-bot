"""Авторизація /api/v1: Telegram initData для Mini App, X-Internal-Token для Advisor."""
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from app.auth import verify_init_data
from app.config import settings
from app.database import AsyncSessionLocal
from app.main import app
from app.models import User, Account, Category, Transaction
from conftest import wipe_db

BOT_TOKEN = "123456:TEST-token"


def make_init_data(tg_id: int, auth_date: int | None = None, token: str = BOT_TOKEN) -> str:
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAH",
        "user": json.dumps({"id": tg_id, "first_name": "Test"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_verify_init_data():
    assert verify_init_data(make_init_data(42), BOT_TOKEN)["id"] == 42
    assert verify_init_data(make_init_data(42, token="other:token"), BOT_TOKEN) is None
    assert verify_init_data(make_init_data(42, auth_date=int(time.time()) - 3 * 86400), BOT_TOKEN) is None
    tampered = make_init_data(42).replace("%22id%22%3A42", "%22id%22%3A43")
    assert verify_init_data(tampered, BOT_TOKEN) is None
    assert verify_init_data("garbage", BOT_TOKEN) is None


def _seed():
    async def seed():
        await wipe_db()
        async with AsyncSessionLocal() as db:
            me, other = User(telegram_id=111), User(telegram_id=222)
            db.add_all([me, other])
            await db.flush()
            acc = Account(user_id=me.id, name="Mono", balance=0.0)
            other_acc = Account(user_id=other.id, name="Чужой", balance=0.0)
            cat = Category(user_id=me.id, name="Кафе", type="expense", icon="☕")
            db.add_all([acc, other_acc, cat])
            await db.flush()
            now = datetime.utcnow()
            db.add_all([
                Transaction(user_id=me.id, account_id=acc.id, category_id=cat.id, type="expense",
                            amount=35, amount_uah=35, description="кофе", merchant="Aroma", date=now),
                Transaction(user_id=me.id, account_id=acc.id, type="expense",
                            amount=100, amount_uah=100, description="старое", date=now - timedelta(days=40)),
                Transaction(user_id=other.id, account_id=other_acc.id, type="expense",
                            amount=999, amount_uah=999, description="секрет", date=now),
            ])
            await db.commit()
            return me.id, other.id
    return seed


def test_api_requires_auth(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "secret-internal")
    with TestClient(app) as client:
        me_id, other_id = client.portal.call(_seed())

        # без заголовків — як було раніше з ?user_id= — більше не пускає
        assert client.get(f"/api/v1/transactions/?user_id={other_id}").status_code == 401
        assert client.get("/api/v1/transactions/", headers={"X-Internal-Token": "wrong"}).status_code == 401
        bad = {"X-Telegram-Init-Data": make_init_data(111, token="other:token")}
        assert client.get("/api/v1/transactions/", headers=bad).status_code == 401

        # Mini App: user_id з підпису, чужий user_id у query ігнорується
        r = client.get(f"/api/v1/transactions/?user_id={other_id}",
                       headers={"X-Telegram-Init-Data": make_init_data(111)})
        assert r.status_code == 200, r.text
        descs = [t["description"] for t in r.json()]
        assert descs == ["кофе", "старое"]
        first = r.json()[0]
        assert (first["category_name"], first["category_icon"], first["account_name"], first["merchant"]) == \
            ("Кафе", "☕", "Mono", "Aroma")

        # фільтр за діапазоном дат
        since = (datetime.utcnow() - timedelta(days=7)).isoformat()
        r = client.get("/api/v1/transactions/", params={"date_from": since},
                       headers={"X-Telegram-Init-Data": make_init_data(111)})
        assert [t["description"] for t in r.json()] == ["кофе"]
        # дата з таймзоною (Dashboard шле toISOString() з «Z»)
        r = client.get("/api/v1/transactions/", params={"date_from": since + "+02:00"},
                       headers={"X-Telegram-Init-Data": make_init_data(111)})
        assert [t["description"] for t in r.json()] == ["кофе"]

        # невідомий користувач Telegram
        assert client.get("/api/v1/transactions/",
                          headers={"X-Telegram-Init-Data": make_init_data(333)}).status_code == 404

        # Advisor: внутрішній токен + user_id
        r = client.get(f"/api/v1/accounts/?user_id={me_id}", headers={"X-Internal-Token": "secret-internal"})
        assert r.status_code == 200 and [a["name"] for a in r.json()] == ["Mono"]


def test_internal_token_disabled_when_unset(monkeypatch):
    monkeypatch.setattr(settings, "INTERNAL_API_TOKEN", "")
    with TestClient(app) as client:
        assert client.get("/api/v1/accounts/?user_id=1", headers={"X-Internal-Token": ""}).status_code == 401

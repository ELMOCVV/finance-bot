"""Авторизація REST API (/api/v1).

Два способи:
  • Mini App — заголовок X-Telegram-Init-Data (Telegram.WebApp.initData),
    підпис перевіряється ключем TELEGRAM_BOT_TOKEN; user_id береться з
    перевіреного telegram id, query-параметр user_id ігнорується.
  • Внутрішні сервіси (Money Deck Advisor) — заголовок X-Internal-Token,
    що збігається з INTERNAL_API_TOKEN; тоді довіряємо query-параметру user_id.
"""
import hashlib
import hmac
import json
import time
from typing import Optional
from urllib.parse import parse_qsl

from fastapi import Depends, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import User

# initData живе, поки відкритий Mini App; добу вистачає з запасом
INIT_DATA_MAX_AGE = 24 * 3600


def verify_init_data(init_data: str, bot_token: str, max_age: int = INIT_DATA_MAX_AGE) -> Optional[dict]:
    """Перевіряє підпис initData. Повертає dict користувача Telegram або None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        return None

    try:
        auth_date = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", ""))
    except (ValueError, TypeError):
        return None
    if time.time() - auth_date > max_age:
        return None
    if not isinstance(user, dict) or not isinstance(user.get("id"), int):
        return None
    return user


async def get_user_id(
    user_id: Optional[int] = Query(None),
    x_telegram_init_data: Optional[str] = Header(None),
    x_internal_token: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
) -> int:
    """Внутрішній users.id поточного користувача."""
    if x_telegram_init_data:
        tg_user = verify_init_data(x_telegram_init_data, settings.TELEGRAM_BOT_TOKEN)
        if not tg_user:
            raise HTTPException(status_code=401, detail="Недействительная подпись Telegram")
        user = (
            await db.execute(select(User).where(User.telegram_id == tg_user["id"]))
        ).scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="Сначала запусти бота командой /start")
        return user.id

    if (
        x_internal_token
        and settings.INTERNAL_API_TOKEN
        and hmac.compare_digest(x_internal_token, settings.INTERNAL_API_TOKEN)
    ):
        if user_id is None:
            raise HTTPException(status_code=422, detail="user_id обязателен")
        return user_id

    raise HTTPException(status_code=401, detail="Требуется авторизация")

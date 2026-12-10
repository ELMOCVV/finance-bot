"""Щоденна звірка витрат з випискою Monobank.

О 23:59 (Київ) бот тягне виписку по всіх відстежуваних картках за вчора й
сьогодні (вчора — щоб підхопити операції, що фіналізувались після звірки) і
для кожної фіналізованої операції:
  • вже записана (Transaction.external_id) — пропускає;
  • вже розібрана раніше (BankReview) — пропускає;
  • збігається з тим, що користувач вніс сам (та сама сума ±1 грн — копійки
    часто не вносять — у межах доби) — тихо звʼязує: транзакції проставляється
    external_id, тож миттєве підтвердження Monobank її більше не дублює;
  • інакше — питає «що це за витрата?» окремим повідомленням; відповідь
    (reply) коментарем записує витрату з цим описом.
"""
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, and_

from app.database import AsyncSessionLocal
from app.models import Account, BankCard, BankConnection, BankReview, Category, Transaction, Transfer, User
from app.services.monobank_service import mcc_to_hint, monobank_service, parse_statement_item
from bot.keyboards.inline import MONTHS_UA_GEN, review_keyboard

logger = logging.getLogger(__name__)

KYIV = ZoneInfo("Europe/Kyiv")
# Ручні записи часто без копійок: 35 замість 35.47
AMOUNT_TOLERANCE = 1.0
# Наскільки далеко за часом може бути ручний запис від банківської операції
MATCH_WINDOW = timedelta(hours=24)


def _utc_naive(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)


def _kyiv(dt_utc_naive: datetime) -> datetime:
    return dt_utc_naive.replace(tzinfo=timezone.utc).astimezone(KYIV)


def fmt_op_time(dt_utc_naive: datetime) -> str:
    d = _kyiv(dt_utc_naive)
    return f"{d.day} {MONTHS_UA_GEN[d.month - 1]}, {d:%H:%M}"


async def fetch_user_ops(user_id: int, from_ts: int, to_ts: int) -> list[dict]:
    """Фіналізовані операції з усіх відстежуваних карток користувача."""
    from app.services import token_crypto

    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        conns = (await db.execute(
            select(BankConnection).where(BankConnection.user_id == user_id)
        )).scalars().all()
        cards_by_conn = {}
        for conn in conns:
            cards_by_conn[conn.id] = (await db.execute(
                select(BankCard).where(and_(
                    BankCard.connection_id == conn.id,
                    BankCard.is_tracked == True,
                    BankCard.account_id.is_not(None),
                ))
            )).scalars().all()

    reset_ts = (
        user.history_reset_at.replace(tzinfo=timezone.utc).timestamp()
        if user and user.history_reset_at else 0
    )
    ops: list[dict] = []
    for conn in conns:
        token = token_crypto.decrypt_token(conn.encrypted_token)
        for card in cards_by_conn[conn.id]:
            try:
                # get_statement сам дотримується ліміту 1 запит / 60 с
                items = await monobank_service.get_statement(token, card.mono_account_id, from_ts, to_ts)
            except Exception as e:
                logger.warning(
                    "Daily review: statement failed (user_id=%s, mono_account_id=%s): %s",
                    user_id, card.mono_account_id, e.__class__.__name__,
                )
                continue
            for item in items:
                parsed = parse_statement_item(item, card.currency_code)
                if parsed is None or not parsed.get("mono_id"):
                    continue  # hold — ще не фіналізовано
                if (parsed.get("timestamp") or 0) < reset_ts:
                    continue
                parsed["account_id"] = card.account_id
                parsed["op_time"] = _utc_naive(parsed["timestamp"])
                ops.append(parsed)
    ops.sort(key=lambda o: o["op_time"])
    return ops


async def _find_manual_match(db, user_id: int, op: dict, used_tx: set, used_tr: set):
    """Ручний запис, що відповідає банківській операції: ('tx'|'transfer', obj) або None."""
    lo, hi = op["op_time"] - MATCH_WINDOW, op["op_time"] + MATCH_WINDOW
    txs = (await db.execute(
        select(Transaction).where(and_(
            Transaction.user_id == user_id,
            Transaction.type == op["tx_type"],
            Transaction.external_id.is_(None),
            Transaction.currency == op["currency"],
            Transaction.date >= lo,
            Transaction.date <= hi,
        ))
    )).scalars().all()
    cands = [t for t in txs if t.id not in used_tx and abs(t.amount - op["amount"]) < AMOUNT_TOLERANCE]
    if cands:
        best = min(cands, key=lambda t: (abs(t.amount - op["amount"]), abs(t.date - op["op_time"])))
        return "tx", best

    if op["tx_type"] == "expense":
        # Зняття готівки / переказ на інший рахунок користувач вносить переказом
        trs = (await db.execute(
            select(Transfer).where(and_(
                Transfer.user_id == user_id,
                Transfer.from_account_id == op["account_id"],
                Transfer.date >= lo,
                Transfer.date <= hi,
            ))
        )).scalars().all()
        cands = [t for t in trs if t.id not in used_tr and abs(t.amount - op["amount"]) < AMOUNT_TOLERANCE]
        if cands:
            return "transfer", min(cands, key=lambda t: abs(t.amount - op["amount"]))
    return None


async def _suggest_category(user_id: int, op: dict, text: str | None = None) -> int | None:
    from bot.services.category_matcher import match_category

    async with AsyncSessionLocal() as db:
        cats = (await db.execute(
            select(Category).where(and_(Category.user_id == user_id, Category.type == op["tx_type"]))
        )).scalars().all()
    if not cats:
        return None
    try:
        res = await match_category(
            description=text or op.get("description") or "",
            hint=mcc_to_hint(op.get("mcc")),
            tx_type=op["tx_type"],
            user_categories=[{"id": c.id, "name": c.name} for c in cats],
        )
    except Exception as e:
        logger.warning("Daily review: category match failed: %s", e.__class__.__name__)
        return None
    return res.get("matched_id")


def question_text(r: BankReview, account_name: str, category_name: str | None) -> str:
    emoji = "➕" if r.tx_type == "income" else "➖"
    what = "это за поступление" if r.tx_type == "income" else "это за трата"
    return (
        f"❓ <b>Что {what}?</b>\n\n"
        f"{emoji} <b>{r.amount:.2f} {r.currency}</b> · {fmt_op_time(r.op_time)}\n"
        f"📝 {r.description or '—'}\n"
        f"🏦 {account_name}\n"
        f"🏷 {category_name or 'Без категории'}\n\n"
        f"💬 Ответь на это сообщение (reply), что это было, — запишу с твоим комментарием."
    )


async def review_user(bot, user_id: int, now: datetime | None = None, manual: bool = False) -> dict:
    """Звіряє операції користувача і надсилає підсумок та питання.

    Повертає лічильники (для тестів і логів).
    """
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(KYIV).replace(hour=0, minute=0, second=0, microsecond=0)
    from_ts = int((today - timedelta(days=1)).timestamp())
    ops = await fetch_user_ops(user_id, from_ts, int(now.timestamp()))
    today_start_utc = today.astimezone(timezone.utc).replace(tzinfo=None)

    stats = {"today": 0, "recorded": 0, "linked": 0, "asked": 0, "open_before": 0}
    to_ask: list[BankReview] = []
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        used_tx: set = set()
        used_tr: set = set()
        for op in ops:
            if op["op_time"] >= today_start_utc:
                stats["today"] += 1
            ext = op["mono_id"]
            if (await db.execute(select(Transaction.id).where(and_(
                Transaction.user_id == user_id, Transaction.external_id == ext,
            )))).first():
                stats["recorded"] += 1
                continue
            if (await db.execute(select(BankReview.id).where(and_(
                BankReview.user_id == user_id, BankReview.external_id == ext,
            )))).first():
                stats["recorded"] += 1
                continue

            review = BankReview(
                user_id=user_id, external_id=ext, account_id=op["account_id"],
                tx_type=op["tx_type"], amount=op["amount"], currency=op["currency"],
                description=(op.get("description") or None), mcc=op.get("mcc"),
                op_time=op["op_time"],
            )
            match = await _find_manual_match(db, user_id, op, used_tx, used_tr)
            if match:
                kind, obj = match
                review.status = "linked"
                if kind == "tx":
                    used_tx.add(obj.id)
                    obj.external_id = ext
                    if not obj.merchant and op.get("description"):
                        obj.merchant = op["description"][:128]
                    review.transaction_id = obj.id
                else:
                    used_tr.add(obj.id)
                db.add(review)
                stats["linked"] += 1
                continue

            review.status = "asked"
            db.add(review)
            to_ask.append(review)
            stats["asked"] += 1

        stats["open_before"] = len((await db.execute(select(BankReview.id).where(and_(
            BankReview.user_id == user_id, BankReview.status == "asked",
        )))).all()) - len(to_ask)
        await db.commit()
        telegram_id = user.telegram_id
        accounts = {a.id: a.name for a in (await db.execute(
            select(Account).where(Account.user_id == user_id)
        )).scalars().all()}

    day = now.astimezone(KYIV)
    lines = [f"🧾 <b>Сверка за {day.day} {MONTHS_UA_GEN[day.month - 1]}</b>\n"]
    lines.append(f"Операций Monobank за день: {stats['today']}")
    if stats["linked"]:
        lines.append(f"🔗 Нашёл в твоих записях: {stats['linked']}")
    if to_ask:
        lines.append(f"❓ Не внесено: {len(to_ask)} — разберём ниже 👇")
    else:
        lines.append("✅ Всё внесено, ничего не пропущено")
    if stats["open_before"] > 0:
        lines.append(f"⏳ Ещё не разобрано с прошлых дней: {stats['open_before']} (выше в чате)")

    if not ops and stats["open_before"] <= 0 and not manual:
        return stats  # тихий день — не спамимо

    try:
        await bot.send_message(telegram_id, "\n".join(lines))
    except Exception as e:
        logger.warning("Daily review summary send failed (user_id=%s): %s", user_id, e.__class__.__name__)
        return stats

    for review in to_ask:
        op = {"tx_type": review.tx_type, "description": review.description, "mcc": review.mcc}
        cat_id = await _suggest_category(user_id, op)
        async with AsyncSessionLocal() as db:
            r = await db.get(BankReview, review.id)
            r.category_id = cat_id
            cat = await db.get(Category, cat_id) if cat_id else None
            try:
                msg = await bot.send_message(
                    telegram_id,
                    question_text(r, accounts.get(r.account_id, "—"), cat.name if cat else None),
                    reply_markup=review_keyboard(r.id),
                )
                r.tg_message_id = msg.message_id
            except Exception as e:
                logger.warning("Daily review question send failed (review_id=%s): %s", r.id, e.__class__.__name__)
            await db.commit()
    return stats


async def mark_instant_decision(user_id: int, p: dict, status: str, transaction_id: int | None = None) -> None:
    """Рішення з миттєвого підтвердження Monobank → BankReview, щоб вечірня
    звірка не питала вдруге (і «не враховувати» пережило рестарт)."""
    ext = p.get("external_id")
    if not ext:
        return
    async with AsyncSessionLocal() as db:
        r = (await db.execute(select(BankReview).where(and_(
            BankReview.user_id == user_id, BankReview.external_id == ext,
        )))).scalar_one_or_none()
        if r is None:
            r = BankReview(
                user_id=user_id, external_id=ext, account_id=p.get("account_id"),
                tx_type=p.get("tx_type", "expense"), amount=p.get("amount", 0.0),
                currency=p.get("currency", "UAH"), description=p.get("description") or None,
                op_time=p.get("op_time") or datetime.utcnow(),
            )
            db.add(r)
        r.status = status
        if transaction_id:
            r.transaction_id = transaction_id
        await db.commit()


async def run_daily_review(bot) -> None:
    """Завдання планувальника: звірка для всіх користувачів з Monobank."""
    async with AsyncSessionLocal() as db:
        user_ids = sorted({c.user_id for c in (await db.execute(select(BankConnection))).scalars().all()})
    for uid in user_ids:
        started = time.monotonic()
        try:
            stats = await review_user(bot, uid)
            logger.info("Daily review user_id=%s: %s (%.0f s)", uid, stats, time.monotonic() - started)
        except Exception as e:
            logger.error("Daily review failed for user_id=%s: %s", uid, e, exc_info=True)

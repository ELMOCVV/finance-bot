"""Відповіді на питання щоденної звірки з Monobank (bot/services/daily_review.py).

Кнопки під питанням: внести як є / вибрати категорію / «вже вніс» / не враховувати.
Reply текстом на питання — записує витрату з цим коментарем як описом.
"""
import asyncio
import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select, and_

from app.database import AsyncSessionLocal
from app.models import BankReview, Category, Transaction, User
from bot.keyboards.inline import back_keyboard, review_category_keyboard, review_keyboard
from bot.services.daily_review import _suggest_category, fmt_op_time, review_user
from bot.utils.tx_helpers import save_transaction

logger = logging.getLogger(__name__)
router = Router()

# Посилання на фонові звірки, щоб їх не прибрав GC
_running: set[asyncio.Task] = set()


async def _record(review: BankReview, user_id: int, category_id: int | None, comment: str | None) -> Transaction:
    """Записує операцію з виписки як транзакцію (ідемпотентно за external_id)."""
    async with AsyncSessionLocal() as db:
        existing = (await db.execute(select(Transaction).where(and_(
            Transaction.user_id == user_id, Transaction.external_id == review.external_id,
        )))).scalar_one_or_none()
    tx = existing or await save_transaction(user_id, {
        "parsed": {},
        "tx_type": review.tx_type,
        "amount": review.amount,
        "currency": review.currency,
        "description": comment or review.description,
        "merchant": ((review.description or "")[:128] or None) if comment else None,
        "account_id": review.account_id,
        "category_id": category_id,
        "source": "monobank",
        "external_id": review.external_id,
        "date": review.op_time,
    })
    async with AsyncSessionLocal() as db:
        r = await db.get(BankReview, review.id)
        r.status = "recorded"
        r.transaction_id = tx.id
        await db.commit()
    return tx


async def _load(review_id: int, user_id: int) -> BankReview | None:
    async with AsyncSessionLocal() as db:
        r = await db.get(BankReview, review_id)
    return r if r and r.user_id == user_id else None


async def _cat_name(category_id: int | None) -> str:
    if not category_id:
        return "Без категории"
    async with AsyncSessionLocal() as db:
        cat = await db.get(Category, category_id)
    return cat.name if cat else "Без категории"


def _done_text(r: BankReview, title: str, description: str | None, cat_name: str | None) -> str:
    emoji = "➕" if r.tx_type == "income" else "➖"
    text = f"{title}\n\n{emoji} {r.amount:.2f} {r.currency} · {fmt_op_time(r.op_time)}\n📝 {description or '—'}"
    if cat_name:
        text += f"\n🏷 {cat_name}"
    return text


async def _open_review(callback: CallbackQuery, db_user: User) -> BankReview | None:
    review_id = int(callback.data.split(":")[2])
    r = await _load(review_id, db_user.id)
    if not r:
        await callback.answer("Операция не найдена", show_alert=True)
        return None
    if r.status != "asked":
        await callback.answer("Эта операция уже разобрана")
        return None
    return r


@router.callback_query(F.data == "rv:run")
async def review_run(callback: CallbackQuery, db_user: User) -> None:
    await callback.answer()
    await callback.message.edit_text(
        "🧾 Сверяю операции Monobank за вчера и сегодня…\n"
        "Банк отдаёт выписку не чаще раза в минуту на карту — это может занять пару минут.",
        reply_markup=back_keyboard("menu:settings"),
    )
    task = asyncio.create_task(review_user(callback.bot, db_user.id, manual=True))
    _running.add(task)
    task.add_done_callback(_running.discard)


@router.callback_query(F.data.startswith("rv:ok:"))
async def review_ok(callback: CallbackQuery, db_user: User) -> None:
    r = await _open_review(callback, db_user)
    if not r:
        return
    tx = await _record(r, db_user.id, r.category_id, None)
    await callback.message.edit_text(
        _done_text(r, "✅ <b>Внесено</b>", tx.description, await _cat_name(tx.category_id))
    )
    await callback.answer()


@router.callback_query(F.data.startswith("rv:cats:"))
async def review_pick_category(callback: CallbackQuery, db_user: User) -> None:
    r = await _open_review(callback, db_user)
    if not r:
        return
    async with AsyncSessionLocal() as db:
        cats = (await db.execute(
            select(Category).where(and_(Category.user_id == db_user.id, Category.type == r.tx_type))
        )).scalars().all()
    await callback.message.edit_reply_markup(reply_markup=review_category_keyboard(cats, r.id))
    await callback.answer()


@router.callback_query(F.data.startswith("rv:back:"))
async def review_back(callback: CallbackQuery, db_user: User) -> None:
    r = await _open_review(callback, db_user)
    if not r:
        return
    await callback.message.edit_reply_markup(reply_markup=review_keyboard(r.id))
    await callback.answer()


@router.callback_query(F.data.startswith("rv:cat:"))
async def review_set_category(callback: CallbackQuery, db_user: User) -> None:
    r = await _open_review(callback, db_user)
    if not r:
        return
    cat_id = int(callback.data.split(":")[3])
    async with AsyncSessionLocal() as db:
        cat = (await db.execute(
            select(Category).where(and_(Category.id == cat_id, Category.user_id == db_user.id))
        )).scalar_one_or_none()
    if not cat:
        await callback.answer("Категория не найдена")
        return
    tx = await _record(r, db_user.id, cat.id, None)
    await callback.message.edit_text(_done_text(r, "✅ <b>Внесено</b>", tx.description, cat.name))
    await callback.answer()


@router.callback_query(F.data.startswith("rv:had:"))
async def review_already_had(callback: CallbackQuery, db_user: User) -> None:
    r = await _open_review(callback, db_user)
    if not r:
        return
    async with AsyncSessionLocal() as db:
        (await db.get(BankReview, r.id)).status = "linked"
        await db.commit()
    await callback.message.edit_text(_done_text(r, "🔁 <b>Уже внесено тобой — не дублирую</b>", r.description, None))
    await callback.answer()


@router.callback_query(F.data.startswith("rv:skip:"))
async def review_skip(callback: CallbackQuery, db_user: User) -> None:
    r = await _open_review(callback, db_user)
    if not r:
        return
    async with AsyncSessionLocal() as db:
        (await db.get(BankReview, r.id)).status = "skipped"
        await db.commit()
    await callback.message.edit_text(_done_text(r, "🚫 <b>Не учитываю</b>", r.description, None))
    await callback.answer()


# ── Reply коментарем на питання ───────────────────────────────────────────────

async def reply_to_review(message: Message, db_user: User) -> dict | bool:
    """Фільтр: повідомлення — reply на питання звірки."""
    reply = message.reply_to_message
    if not reply or not message.text or message.text.startswith("/"):
        return False
    async with AsyncSessionLocal() as db:
        r = (await db.execute(select(BankReview).where(and_(
            BankReview.user_id == db_user.id, BankReview.tg_message_id == reply.message_id,
        )))).scalar_one_or_none()
    return {"review": r} if r else False


@router.message(reply_to_review)
async def review_comment(message: Message, db_user: User, review: BankReview) -> None:
    comment = message.text.strip()[:512]
    if review.status in ("skipped", "linked"):
        await message.answer("Эта операция уже разобрана — я её не записывал.")
        return

    if review.status == "recorded" and review.transaction_id:
        # Уже записано кнопкою — просто оновлюємо опис
        async with AsyncSessionLocal() as db:
            tx = await db.get(Transaction, review.transaction_id)
            if tx:
                if not tx.merchant and review.description:
                    tx.merchant = review.description[:128]
                tx.description = comment
                await db.commit()
        await message.answer(f"✏️ Обновил описание: «{comment}»")
        return

    op = {"tx_type": review.tx_type, "description": review.description, "mcc": review.mcc}
    cat_id = await _suggest_category(
        db_user.id, op, text=f"{comment} {review.description or ''}".strip(),
    ) or review.category_id
    tx = await _record(review, db_user.id, cat_id, comment)
    cat_name = await _cat_name(tx.category_id)
    try:
        await message.bot.edit_message_text(
            _done_text(review, "✅ <b>Внесено</b>", comment, cat_name),
            chat_id=message.chat.id, message_id=review.tg_message_id,
        )
    except Exception as e:
        logger.info("Review question edit failed: %s", e.__class__.__name__)
    await message.answer(f"✅ Записал: {review.amount:.2f} {review.currency} — «{comment}» · 🏷 {cat_name}")

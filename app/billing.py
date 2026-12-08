"""Оплата Премиума звёздами Telegram (валюта XTR): подписка на 30 дней с автопродлением.

Telegram сам списывает звёзды каждые 30 дней и каждый раз присылает боту successful_payment.
Поставщик платежей и токен не нужны.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import limits
from app.db.models import Payment, Subscription, utcnow

PAYLOAD = "premium:v1"
PERIOD_S = 2592000  # 30 дней — единственное значение, которое принимает Telegram


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def create_link(bot, rt) -> str:
    from aiogram.types import LabeledPrice
    return await bot.create_invoice_link(
        title="Премиум на 30 дней",
        description=(f"За {rt.limit_days} дн.: {rt.premium_summaries} конспектов, {rt.premium_downloads} скачиваний "
                     "в полном качестве, тексты видео. Автопродление, отмена в любой момент."),
        payload=PAYLOAD,
        currency="XTR",
        prices=[LabeledPrice(label="Премиум на 30 дней", amount=rt.price_stars)],
        provider_token="",
        subscription_period=PERIOD_S,
    )


def check_pre_checkout(q, rt) -> str | None:
    """None — можно платить; иначе текст ошибки для покупателя."""
    if q.invoice_payload != PAYLOAD or q.currency != "XTR":
        return "Этот счёт устарел. Откройте /premium и оформите заново."
    if q.total_amount != rt.price_stars:
        return "Цена изменилась. Откройте /premium и оформите заново."
    return None


async def apply_payment(s, user_id: int, sp) -> tuple[Subscription | None, str | None]:
    """Учесть успешный платёж. Возвращает (подписка, старый charge_id для отмены автопродления).
    (None, None) — этот платёж уже был учтён (Telegram доставил событие повторно)."""
    dup = (await s.execute(select(Payment).where(Payment.charge_id == sp.telegram_payment_charge_id))).scalar_one_or_none()
    if dup:
        return None, None
    s.add(Payment(user_id=user_id, currency=sp.currency, amount=sp.total_amount, payload=sp.invoice_payload[:128],
                  charge_id=sp.telegram_payment_charge_id, is_recurring=bool(sp.is_recurring)))
    now = utcnow()
    sub = await s.get(Subscription, user_id)
    if sub is None:
        sub = Subscription(user_id=user_id, plan="premium", expires_at=now, source="stars")
        s.add(sub)
    current = max(_aware(sub.expires_at), now)
    renewal = bool(sp.is_recurring) and not sp.is_first_recurring
    # Каждый платёж — это 30 оплаченных дней поверх того, что уже есть (в том числе подаренного через /grant).
    # При обычном продлении это совпадает с датой, которую сообщает Telegram.
    until = current + timedelta(seconds=PERIOD_S)
    if sp.subscription_expiration_date:
        until = max(until, datetime.fromtimestamp(sp.subscription_expiration_date, timezone.utc))
    sub.expires_at = until
    old_charge = None
    if renewal:
        sub.charge_id = sub.charge_id or sp.telegram_payment_charge_id  # для отмены нужен первый платёж подписки
    else:
        if sub.charge_id and sub.charge_id != sp.telegram_payment_charge_id:
            old_charge = sub.charge_id  # новая подписка поверх прежней — у прежней отключим автопродление
        sub.charge_id = sp.telegram_payment_charge_id
    sub.source, sub.auto_renew, sub.updated_at = "stars", bool(sp.is_recurring), now
    await limits.reset_window(s, user_id)  # оплатил — лимиты с чистого листа
    await s.flush()
    return sub, old_charge


async def last_payment(s, user_id: int) -> Payment | None:
    """Последняя оплата звёздами (их возвращает /refund; оплату картой — личный кабинет CloudPayments)."""
    q = (select(Payment).where(Payment.user_id == user_id, Payment.refunded.is_(False), Payment.currency == "XTR")
         .order_by(Payment.id.desc()).limit(1))
    return (await s.execute(q)).scalar_one_or_none()

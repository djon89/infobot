"""Оплата Премиума звёздами Telegram (валюта XTR).

Варианты (цены — настройки в /set, рубли — для показа и оплаты картой):
- month — подписка на 30 дней с автопродлением (price_stars / price_rub);
- sale  — та же подписка со скидкой (sale_*), только по предложению app/offers.py; при продлении цена та же;
- week  — неделя, разовый платёж (week_*), только по предложению «неделя за 99 ₽»;
- year  — год, разовый платёж (year_*).
Telegram сам списывает звёзды за подписку каждые 30 дней и каждый раз присылает боту successful_payment.
Поставщик платежей и токен не нужны.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app import limits
from app.db.models import Payment, Subscription, utcnow

PAYLOAD = "premium:v1"
PERIOD_S = 2592000  # 30 дней — единственное значение, которое принимает Telegram


@dataclass(frozen=True)
class Product:
    key: str
    payload: str
    days: int
    recurring: bool
    title: str
    offer: str | None = None      # по какому предложению (app/offers.py) доступно; None — всем

    def stars(self, rt) -> int:
        return int(getattr(rt, {"month": "price_stars"}.get(self.key, f"{self.key}_stars")))

    def rub(self, rt) -> int:
        return int(getattr(rt, {"month": "price_rub"}.get(self.key, f"{self.key}_rub")))


PRODUCTS = {
    "month": Product("month", PAYLOAD, 30, True, "Премиум на месяц"),
    "sale": Product("sale", "premium:sale", 30, True, "Премиум на месяц со скидкой", offer="sale"),
    "week": Product("week", "premium:week", 7, False, "Премиум на неделю", offer="week"),
    "year": Product("year", "premium:year", 365, False, "Премиум на год"),
}
BY_PAYLOAD = {p.payload: p for p in PRODUCTS.values()}


def product_of(payload: str | None) -> Product | None:
    return BY_PAYLOAD.get(payload or "")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def create_link(bot, rt, product: str = "month") -> str:
    from aiogram.types import LabeledPrice
    p = PRODUCTS[product]
    what = (f"За {rt.limit_days} дн.: {rt.premium_summaries} конспектов, {rt.premium_downloads} скачиваний "
            "в полном качестве, тексты видео.")
    tail = " Автопродление, отмена в любой момент." if p.recurring else " Разовый платёж, без автопродления."
    kw = {"subscription_period": PERIOD_S} if p.recurring else {}
    return await bot.create_invoice_link(
        title=p.title, description=what + tail, payload=p.payload, currency="XTR",
        prices=[LabeledPrice(label=p.title, amount=p.stars(rt))], provider_token="", **kw)


def check_pre_checkout(q, rt) -> str | None:
    """None — можно платить; иначе текст ошибки для покупателя. Действует ли предложение — проверяет вызывающий."""
    p = product_of(q.invoice_payload)
    if p is None or q.currency != "XTR":
        return "Этот счёт устарел. Откройте /premium и оформите заново."
    if q.total_amount != p.stars(rt):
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
    product = product_of(sp.invoice_payload) or PRODUCTS["month"]
    now = utcnow()
    sub = await s.get(Subscription, user_id)
    if sub is None:
        sub = Subscription(user_id=user_id, plan="premium", expires_at=now, source="stars")
        s.add(sub)
    current = max(_aware(sub.expires_at), now)
    renewal = bool(sp.is_recurring) and not sp.is_first_recurring
    # Каждый платёж — это оплаченные дни поверх того, что уже есть (в том числе подаренного через /grant):
    # 30 у подписки (при обычном продлении это совпадает с датой, которую сообщает Telegram), 7 или 365 у разовых.
    until = current + (timedelta(seconds=PERIOD_S) if product.recurring else timedelta(days=product.days))
    if sp.subscription_expiration_date:
        until = max(until, datetime.fromtimestamp(sp.subscription_expiration_date, timezone.utc))
    sub.expires_at = until
    old_charge = None
    if renewal:
        sub.charge_id = sub.charge_id or sp.telegram_payment_charge_id  # для отмены нужен первый платёж подписки
    else:
        if sub.charge_id and sub.charge_id != sp.telegram_payment_charge_id:
            old_charge = sub.charge_id  # новая подписка (или оплаченный год) поверх прежней — её автопродление отключим
        # charge_id — для управления автопродлением, а оно есть только у подписки
        sub.charge_id = sp.telegram_payment_charge_id if product.recurring else None
    sub.source, sub.auto_renew, sub.updated_at = "stars", bool(sp.is_recurring), now
    await limits.reset_window(s, user_id)  # оплатил — лимиты с чистого листа
    await s.flush()
    return sub, old_charge


async def last_payment(s, user_id: int) -> Payment | None:
    """Последняя оплата звёздами (их возвращает /refund; оплату картой — личный кабинет ЮKassa или CloudPayments)."""
    q = (select(Payment).where(Payment.user_id == user_id, Payment.refunded.is_(False), Payment.currency == "XTR")
         .order_by(Payment.id.desc()).limit(1))
    return (await s.execute(q)).scalar_one_or_none()

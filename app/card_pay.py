"""Оплата Премиума банковской картой через CloudPayments — разовый платёж на 30 дней, без автопродления.

Бот создаёт счёт (orders/create) и даёт человеку ссылку на страницу оплаты CloudPayments. Об оплате узнаёт сам,
спрашивая CloudPayments (payments/find по номеру счёта): по кнопке «Я оплатил» и раз в 2 минуты в воркере.
Ни вебхуков, ни своего сайта не нужно. Ключи — Public ID и пароль для API из личного кабинета CloudPayments,
в .env на сервере (CLOUDPAYMENTS_PUBLIC_ID, CLOUDPAYMENTS_API_SECRET). Чеки по 54-ФЗ формирует касса,
подключённая к CloudPayments (настраивается в личном кабинете).
"""
import html
import logging
import secrets
from datetime import timedelta, timezone

import httpx
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import limits, plans, runtime, texts
from app.config import Settings
from app.db.models import CardOrder, Payment, Subscription, utcnow

log = logging.getLogger(__name__)

API = "https://api.cloudpayments.ru/"
DAYS = 30
REUSE_MIN = 60          # неоплаченный счёт с той же ценой отдаём повторно, а не плодим новые
WATCH_HOURS = 24        # столько сами проверяем, не пришла ли оплата
CHARGE_PREFIX = "cp:"   # Payment.charge_id для оплат картой — «cp:<номер транзакции>»


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class CardError(Exception):
    pass


def ready(settings: Settings) -> bool:
    return bool(settings.cloudpayments_public_id and settings.cloudpayments_api_secret)


async def _call(settings: Settings, endpoint: str, params: dict | None = None,
                client: httpx.AsyncClient | None = None) -> dict:
    if not ready(settings):
        raise CardError("оплата картой не подключена (нет ключей CloudPayments)")
    own = client is None
    client = client or httpx.AsyncClient(timeout=20)
    try:
        r = await client.post(API + endpoint, json=params or {},
                              auth=(settings.cloudpayments_public_id, settings.cloudpayments_api_secret))
    except httpx.HTTPError as e:
        raise CardError(f"CloudPayments не отвечает: {e!r}") from e
    finally:
        if own:
            await client.aclose()
    if r.status_code == 401:
        raise CardError("CloudPayments не принял ключи — проверьте Public ID и пароль для API")
    if r.status_code >= 400:
        raise CardError(f"CloudPayments ответил ошибкой {r.status_code}")
    try:
        return r.json()
    except ValueError as e:
        raise CardError("CloudPayments прислал непонятный ответ") from e


async def ping(settings: Settings, client: httpx.AsyncClient | None = None) -> str:
    """Проверить ключи: CloudPayments отвечает на /test, только если Public ID и пароль верные."""
    data = await _call(settings, "test", client=client)
    if not data.get("Success"):
        raise CardError(data.get("Message") or "CloudPayments не принял запрос")
    return data.get("Message") or "ok"


async def create_order(s, settings: Settings, rt, user_id: int, client: httpx.AsyncClient | None = None) -> CardOrder:
    """Счёт на Премиум по текущей цене в рублях. Недавний неоплаченный счёт на ту же сумму — отдаём его же."""
    since = utcnow() - timedelta(minutes=REUSE_MIN)
    recent = (await s.execute(select(CardOrder).where(
        CardOrder.user_id == user_id, CardOrder.status == "new", CardOrder.amount == rt.price_rub,
        CardOrder.created_at >= since).order_by(CardOrder.created_at.desc()).limit(1))).scalar_one_or_none()
    if recent:
        return recent
    invoice = f"P{user_id}-{secrets.token_hex(4)}"
    data = await _call(settings, "orders/create", {
        "Amount": rt.price_rub, "Currency": "RUB", "Description": f"Премиум-доступ к боту на {DAYS} дней",
        "InvoiceId": invoice, "AccountId": str(user_id)}, client)
    url = (data.get("Model") or {}).get("Url") if data.get("Success") else None
    if not url:
        raise CardError(data.get("Message") or "CloudPayments не создал счёт")
    order = CardOrder(invoice_id=invoice, user_id=user_id, amount=rt.price_rub, days=DAYS, url=url, status="new")
    s.add(order)
    await s.flush()
    return order


async def check(s, settings: Settings, order: CardOrder,
                client: httpx.AsyncClient | None = None) -> Subscription | None:
    """Спросить CloudPayments, оплачен ли счёт. Оплачен впервые — записываем платёж, выдаём Премиум и возвращаем
    подписку; иначе None. Повторно один и тот же платёж не учитывается: номер транзакции в журнале уникален."""
    if order.status == "paid":
        return None
    data = await _call(settings, "payments/find", {"InvoiceId": order.invoice_id}, client)
    m = data.get("Model") if data.get("Success") else None
    if not isinstance(m, dict) or m.get("Status") != "Completed":
        return None
    try:
        amount = float(m.get("Amount") or 0)
    except (TypeError, ValueError):
        amount = 0.0
    if amount + 0.01 < order.amount or (m.get("Currency") or "RUB") != "RUB":
        log.error("ОПЛАТА КАРТОЙ НЕ СОВПАЛА: счёт %s на %s ₽, пришло %s %s — проверьте в CloudPayments",
                  order.invoice_id, order.amount, m.get("Amount"), m.get("Currency"))
        return None
    tx = str(m.get("TransactionId") or order.invoice_id)
    charge = f"{CHARGE_PREFIX}{tx}"
    order.status, order.transaction_id, order.paid_at = "paid", tx[:64], utcnow()
    if (await s.execute(select(Payment.id).where(Payment.charge_id == charge))).first():
        await s.flush()
        return None
    s.add(Payment(user_id=order.user_id, currency="RUB", amount=int(round(amount)),
                  payload=f"card:{order.invoice_id}"[:128], charge_id=charge, is_recurring=False))
    sub = await plans.grant(s, order.user_id, order.days, source="card")
    await limits.reset_window(s, order.user_id)  # оплатил — лимиты с чистого листа
    await s.flush()
    return sub


async def check_and_save(sessionmaker, settings: Settings, invoice_id: str,
                         client: httpx.AsyncClient | None = None) -> tuple[CardOrder | None, Subscription | None]:
    """check() в своей транзакции. Если оплату в ту же секунду учёл другой процесс — просто None."""
    async with sessionmaker() as s:
        order = await s.get(CardOrder, invoice_id)
        if order is None:
            return None, None
        try:
            sub = await check(s, settings, order, client)
            await s.commit()
        except IntegrityError:
            await s.rollback()
            return await s.get(CardOrder, invoice_id), None
        return order, sub


async def announce(bot, sessionmaker, settings: Settings, order: CardOrder, sub: Subscription) -> None:
    """Сообщить человеку, что Премиум включён, а владельцу — о новой оплате."""
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
    try:
        await bot.send_message(order.user_id, texts.payment_thanks(sub, rt, settings.default_tz)
                               + "\n\n<i>Оплата картой — на 30 дней, без автопродления. Продлить — /premium.</i>")
    except TelegramAPIError as e:
        log.warning("card payment thanks to %s failed: %s", order.user_id, e)
    for uid in settings.owner_ids:
        try:
            await bot.send_message(uid, f"💳 Оплата картой: <code>{order.user_id}</code> — {order.amount} ₽ "
                                        f"(счёт {html.escape(order.invoice_id)})", disable_notification=True)
        except TelegramAPIError:
            pass


async def tick(ctx) -> None:
    """Воркер, раз в 2 минуты: не пришла ли оплата по свежим счетам; старые неоплаченные — в архив."""
    settings, sm = ctx["settings"], ctx["sessionmaker"]
    if not ready(settings):
        return
    since = utcnow() - timedelta(hours=WATCH_HOURS)
    async with sm() as s:
        rows = (await s.execute(select(CardOrder).where(CardOrder.status == "new")
                                .order_by(CardOrder.created_at.desc()))).scalars().all()
        fresh = []
        for o in rows:
            if _aware(o.created_at) >= since:
                fresh.append(o.invoice_id)
            else:
                o.status = "expired"
        await s.commit()
    for invoice in fresh[:200]:
        try:
            order, sub = await check_and_save(sm, settings, invoice)
        except CardError as e:
            log.warning("card payment check %s failed: %s", invoice, e)
            continue
        if order and sub:
            await announce(ctx["bot"], sm, settings, order, sub)

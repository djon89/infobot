"""Оплата Премиума картой прямо в Telegram: счёт (sendInvoice) через ЮKassa, чек по 54-ФЗ — «Чеки от ЮKassa».

Включается токеном PAYMENT_TOKEN в .env на сервере (@BotFather → Payments → ЮKassa). Пока токена нет, ничего не меняется.
Путь человека: /premium → «💳 Картой» → срок → email для чека (спрашиваем один раз) → счёт → Премиум. Обработчики —
app/bot/premium.py, проверка подключения — /cardpay.

Чек уходит в ЮKassa вместе со счётом (provider_data): email, одна позиция — услуга на всю сумму, ставка НДС и система
налогообложения — настройки receipt_vat и receipt_tax_system в /set. Коды — справочник ЮKassa «Чеки от ЮKassa»: 1 — без
НДС, 7 — 5%, 8 — 7%, 11 — 22%. Систему налогообложения «Чеки от ЮKassa» берут из кабинета, а переданную не учитывают.

Токен с «:TEST:» — тестовый: деньги не списываются, а номера тестовых карт общеизвестны. Поэтому с ним оплату картой
видят только владелец и тестовые аккаунты (/tester), и в выручку такие платежи не попадают.
"""
import json
import re

from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup, LabeledPrice
from sqlalchemy import select

from app import billing, limits, plans, runtime, texts
from app.billing import Product
from app.config import Settings
from app.db.models import BuyerEmail, Payment, Subscription, utcnow

CURRENCY = "RUB"
TEST_CURRENCY = "TEST"       # Payment.currency тестовых платежей: отчёты о деньгах считают только RUB и XTR
CHARGE_PREFIX = "yk:"        # Payment.charge_id: «yk:<номер платежа в Telegram>», номер в ЮKassa — в payload
EMAIL_RE = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+"
                      r"(?:[A-Za-z]{2,24}|xn--[A-Za-z0-9-]{2,40})")


def ready(settings: Settings) -> bool:
    return bool(settings.payment_token)


def is_test(settings: Settings) -> bool:
    return ":TEST:" in (settings.payment_token or "").upper()


async def available(s, settings: Settings, user_id: int) -> bool:
    """Может ли этот человек платить картой. Тестовый токен — только владелец и тестовые аккаунты."""
    if not ready(settings):
        return False
    return not is_test(settings) or user_id in settings.owner_ids or await runtime.is_tester(s, user_id)


# ---------- email для чека ----------

def clean_email(text: str | None) -> str | None:
    """Адрес из сообщения; None — это не email."""
    text = (text or "").strip()
    if len(text) > 254 or not EMAIL_RE.fullmatch(text) or len(text.split("@")[0]) > 64:
        return None
    name, domain = text.split("@")
    return f"{name}@{domain.lower()}"


async def email_of(s, user_id: int) -> str | None:
    row = await s.get(BuyerEmail, user_id)
    return row.email if row else None


async def save_email(s, user_id: int, email: str) -> None:
    row = await s.get(BuyerEmail, user_id)
    if row:
        row.email, row.updated_at = email, utcnow()
    else:
        s.add(BuyerEmail(user_id=user_id, email=email))
    await s.flush()


async def forget_email(s, user_id: int) -> bool:
    row = await s.get(BuyerEmail, user_id)
    if row:
        await s.delete(row)
        await s.flush()
    return row is not None


# ---------- счёт ----------

def title(p: Product) -> str:
    return f"Премиум на {texts.n_days(p.days)}"


def payload(p: Product, user_id: int) -> str:
    return f"rub:{p.key}:{user_id}"


def parse_payload(raw: str | None) -> tuple[Product | None, int | None]:
    """(тариф, кому выставлен счёт)."""
    m = re.fullmatch(r"rub:([a-z]+):(\d+)", raw or "")
    p = billing.PRODUCTS.get(m.group(1)) if m else None
    return (p, int(m.group(2))) if p else (None, None)


def receipt(rt, p: Product, email: str) -> dict:
    return {"receipt": {
        "customer": {"email": email},
        "items": [{
            "description": f"Премиум-доступ к Telegram-боту на {texts.n_days(p.days)}",
            "quantity": 1,
            "amount": {"value": f"{p.rub(rt)}.00", "currency": CURRENCY},
            "vat_code": rt.receipt_vat,
            "payment_mode": "full_payment",
            "payment_subject": "service",
        }],
        "tax_system_code": rt.receipt_tax_system,
    }}


def _invoice(settings: Settings, rt, p: Product, user_id: int, email: str) -> dict:
    what = (f"За {rt.limit_days} дн.: {rt.premium_summaries} конспектов, {rt.premium_downloads} скачиваний в полном "
            "качестве, тексты видео. Разовый платёж, без автопродления.")
    note = f" Чек придёт на {email}"
    return dict(title=title(p), description=what + (note if len(what + note) <= 255 else ""),
                payload=payload(p, user_id), currency=CURRENCY, provider_token=settings.payment_token,
                prices=[LabeledPrice(label=title(p), amount=p.rub(rt) * 100)],          # в копейках
                provider_data=json.dumps(receipt(rt, p, email), ensure_ascii=False))


async def send_invoice(bot, chat_id: int, settings: Settings, rt, p: Product, user_id: int, email: str):
    return await bot.send_invoice(
        chat_id=chat_id, **_invoice(settings, rt, p, user_id, email),
        start_parameter="premium",       # в пересланной копии счёта — ссылка на бота, а не чужая кнопка «Заплатить»
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [B(text=f"💳 Заплатить {p.rub(rt)} ₽", pay=True)],
            [B(text="✏️ Чек на другой email", callback_data=f"prem:ykmail:{p.key}")]]))


async def ping(bot, settings: Settings, rt, user_id: int) -> None:
    """Принимает ли Telegram токен: создаём ссылку на счёт (никому не отправляем). Не принимает — TelegramAPIError."""
    await bot.create_invoice_link(**_invoice(settings, rt, billing.PRODUCTS["month"], user_id, "check@example.com"))


# ---------- оплата ----------

async def check_pre_checkout(s, settings: Settings, rt, q) -> str | None:
    """None — можно платить; иначе текст для покупателя. Закрытый бот и срок предложения проверяет вызывающий."""
    p, user_id = parse_payload(q.invoice_payload)
    if p is None:
        return "Этот счёт устарел. Откройте /premium и оформите заново."
    if user_id != q.from_user.id:
        return "Этот счёт выставлен другому человеку. Откройте /premium и оформите свой."
    if not await available(s, settings, user_id):
        return "Оплата картой сейчас недоступна. Откройте /premium."
    if q.total_amount != p.rub(rt) * 100:
        return "Цена изменилась. Откройте /premium и оформите заново."
    return None


async def apply_payment(s, settings: Settings, user_id: int, sp) -> Subscription | None:
    """Записать платёж и выдать Премиум. None — этот платёж уже учтён (Telegram доставил событие повторно)."""
    charge = f"{CHARGE_PREFIX}{sp.telegram_payment_charge_id}"[:255]
    if (await s.execute(select(Payment.id).where(Payment.charge_id == charge))).first():
        return None
    p = parse_payload(sp.invoice_payload)[0] or billing.PRODUCTS["month"]
    s.add(Payment(user_id=user_id, currency=TEST_CURRENCY if is_test(settings) else CURRENCY,
                  amount=sp.total_amount // 100, charge_id=charge, is_recurring=False,
                  payload=f"{sp.invoice_payload}:{sp.provider_payment_charge_id}"[:128]))
    sub = await plans.grant(s, user_id, p.days, source="card")
    await limits.reset_window(s, user_id)       # оплатил — лимиты с чистого листа
    await s.flush()
    return sub

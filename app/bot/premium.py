"""Премиум: витрина тарифа, оплата звёздами Telegram, отключение автопродления, условия и поддержка."""
import html
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (BotSubscriptionUpdated, CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup,
                           Message, PreCheckoutQuery)

from app import billing, limits, plans, runtime, texts
from app.config import Settings
from app.db import repo
from app.db.models import Subscription

log = logging.getLogger(__name__)
router = Router()


async def premium_view(bot: Bot, s, settings: Settings, user_id: int):
    rt = await runtime.load(s, settings)
    u = await limits.usage(s, settings, user_id, rt)
    sub = await plans.active_subscription(s, user_id)
    rows = []
    if sub and sub.auto_renew and sub.charge_id:
        rows.append([B(text="Отключить автопродление", callback_data="prem:cancel")])
    else:
        try:
            link = await billing.create_link(bot, rt)
            label = "Продлить на 30 дней" if sub else "Оформить Премиум"
            rows.append([B(text=f"⭐ {label} — {rt.price_stars} ⭐", url=link)])
        except TelegramAPIError as e:
            log.error("cannot create invoice link: %s", e)
        if sub and sub.charge_id and sub.source == "stars":
            rows.append([B(text="Вернуть автопродление", callback_data="prem:resume")])
    rows.append([B(text="📄 Условия", callback_data="prem:terms")])
    stronger = ((settings.anthropic_model_premium or settings.anthropic_model)
                != (settings.anthropic_model_free or settings.anthropic_model))
    text = texts.premium_pitch(rt, u, sub, settings.default_tz, stronger_model=stronger)
    if not sub and len(rows) == 1:
        text += "\n\n⚠️ Оплата временно недоступна — попробуйте позже."
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("premium"))
async def premium_cmd(m: Message, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        text, markup = await premium_view(m.bot, s, settings, m.from_user.id)
        await s.commit()
    await m.answer(text, reply_markup=markup)


@router.callback_query(F.data == "prem")
async def premium_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        await repo.upsert_user(s, c.from_user)
        text, markup = await premium_view(c.bot, s, settings, c.from_user.id)
        await s.commit()
    await c.answer()
    await c.message.answer(text, reply_markup=markup)


@router.callback_query(F.data == "prem:terms")
async def terms_cb(c: CallbackQuery):
    await c.answer()
    await c.message.answer(texts.TERMS)


RESUME_HINT = ("Продление снова разрешено. Чтобы включить его, откройте в Telegram «Настройки» → «Мои звёзды» "
               "и возобновите подписку на этого бота. Или просто нажмите «Продлить на 30 дней» здесь.")


@router.callback_query(F.data.in_({"prem:cancel", "prem:resume"}))
async def autorenew_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    cancel = c.data == "prem:cancel"
    async with sessionmaker() as s:
        sub = await s.get(Subscription, c.from_user.id)
        if not sub or not sub.charge_id:
            await c.answer("Подписка не найдена.", show_alert=True)
            return
        try:
            await c.bot.edit_user_star_subscription(user_id=c.from_user.id,
                                                    telegram_payment_charge_id=sub.charge_id, is_canceled=cancel)
        except TelegramAPIError as e:
            log.warning("edit subscription for %s failed: %s", c.from_user.id, e)
            await c.answer("Не получилось. Это можно сделать в Telegram: Настройки → Мои звёзды.", show_alert=True)
            return
        if cancel:
            sub.auto_renew = False
        # при «вернуть» флаг не трогаем: Telegram лишь разрешает человеку возобновить подписку самому;
        # когда он это сделает, придёт событие subscription (или следующий платёж) и флаг включится
        await s.flush()
        text, markup = await premium_view(c.bot, s, settings, c.from_user.id)
        await s.commit()
    if cancel:
        await c.answer("Автопродление отключено")
    else:
        await c.answer()
        await c.message.answer(RESUME_HINT)
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except TelegramAPIError:
        pass


@router.subscription()
async def subscription_changed(ev: BotSubscriptionUpdated, bot: Bot, settings: Settings, sessionmaker):
    """Человек отключил или вернул продление в настройках Telegram, либо продление не прошло (не хватило звёзд)."""
    if ev.invoice_payload != billing.PAYLOAD:
        return
    async with sessionmaker() as s:
        sub = await s.get(Subscription, ev.user.id)
        if not sub:
            return
        sub.auto_renew = ev.state == "active"
        until = texts.when(sub.expires_at, settings.default_tz)
        await s.commit()
    if ev.state == "failed":
        try:
            await bot.send_message(ev.user.id, f"⚠️ Не получилось продлить Премиум — на балансе не хватило звёзд. "
                                               f"Премиум действует до {until}. Продлить — /premium")
        except TelegramAPIError:
            pass


# ---------- оплата ----------

async def _may_buy(s, settings: Settings, rt, user_id: int) -> bool:
    """В закрытом режиме новые покупки не принимаем (человек заплатит и не сможет пользоваться);
    те, у кого подписка уже есть, продлевать могут."""
    if rt.access_mode != "allowlist" or user_id in settings.owner_ids or user_id in settings.allowlist_ids:
        return True
    return await s.get(Subscription, user_id) is not None


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        allowed = await _may_buy(s, settings, rt, q.from_user.id)
    err = billing.check_pre_checkout(q, rt)
    if err is None and not allowed:
        err = "Бот временно закрыт — оплата сейчас не принимается. Звёзды не списаны."
    await q.answer(ok=err is None, error_message=err)


@router.message(F.successful_payment)
async def paid(m: Message, settings: Settings, sessionmaker):
    sp = m.successful_payment
    try:
        async with sessionmaker() as s:
            await repo.upsert_user(s, m.from_user)
            sub, old_charge = await billing.apply_payment(s, m.from_user.id, sp)
            rt = await runtime.load(s, settings)
            await s.commit()
    except Exception:
        # звёзды уже списаны: владелец должен узнать сразу (лог уходит ему в Telegram) и выдать Премиум вручную
        log.exception("ОПЛАТА НЕ УЧТЕНА: пользователь %s, платёж %s, %s ⭐. Выдайте Премиум: /grant %s",
                      m.from_user.id, sp.telegram_payment_charge_id, sp.total_amount, m.from_user.id)
        raise
    if sub is None:
        return  # повторная доставка того же платежа
    renewal = bool(sp.is_recurring) and not sp.is_first_recurring
    who = f"@{m.from_user.username}" if m.from_user.username else str(m.from_user.id)
    for uid in settings.owner_ids:
        try:
            await m.bot.send_message(uid, f"💰 {'Продление' if renewal else 'Новая оплата'}: {html.escape(who)} "
                                          f"(<code>{m.from_user.id}</code>) — {sp.total_amount} ⭐",
                                     disable_notification=True)
        except TelegramAPIError:
            pass
    if old_charge:
        try:
            await m.bot.edit_user_star_subscription(user_id=m.from_user.id,
                                                    telegram_payment_charge_id=old_charge, is_canceled=True)
        except TelegramAPIError as e:
            log.warning("cannot cancel previous subscription of %s: %s", m.from_user.id, e)
    try:
        if renewal:
            await m.answer(f"⭐ Премиум продлён до {texts.when(sub.expires_at, settings.default_tz)}. Спасибо!")
        else:
            await m.answer(texts.payment_thanks(sub, rt, settings.default_tz))
    except TelegramAPIError as e:
        log.warning("payment thanks to %s failed: %s", m.from_user.id, e)


# ---------- условия и поддержка (Telegram требует их от ботов с оплатой) ----------

@router.message(Command("terms"))
async def terms_cmd(m: Message):
    await m.answer(texts.TERMS)


@router.message(Command("paysupport"))
async def paysupport_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
    question = (command.args or "").strip()
    if not question:
        await m.answer(texts.paysupport(rt))
        return
    who = f"@{m.from_user.username}" if m.from_user.username else (m.from_user.first_name or "")
    sent = False
    for uid in settings.owner_ids:
        try:
            await m.bot.send_message(uid, f"🛟 <b>Вопрос по оплате</b> от {html.escape(who)} "
                                          f"(<code>{m.from_user.id}</code>):\n\n{html.escape(question[:3000])}\n\n"
                                          f"Вернуть звёзды: <code>/refund {m.from_user.id}</code>")
            sent = True
        except TelegramAPIError:
            pass
    await m.answer("Передал владельцу бота. Ответ придёт сюда, в этот чат." if sent
                   else "Не получилось передать сообщение. Попробуйте позже.")

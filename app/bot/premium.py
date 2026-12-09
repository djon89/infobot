"""Премиум: витрина тарифа, оплата звёздами Telegram, отключение автопродления, условия и поддержка."""
import html
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import (BotSubscriptionUpdated, CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup,
                           Message, PreCheckoutQuery)

from app import billing, card_pay, limits, offers, plans, runtime, texts
from app.config import Settings
from app.db import repo
from app.db.models import CardOrder, Subscription
from app.services.llm import factory

log = logging.getLogger(__name__)
router = Router()


async def premium_view(bot: Bot, s, settings: Settings, user_id: int):
    rt = await runtime.load(s, settings)
    u = await limits.usage(s, settings, user_id, rt)
    sub = await plans.active_subscription(s, user_id)
    rows = []
    active = await offers.active(s, user_id)
    if sub and sub.auto_renew and sub.charge_id:
        rows.append([B(text="Отключить автопродление", callback_data="prem:cancel")])
    else:
        try:
            if "week" in active and not sub:
                link = await billing.create_link(bot, rt, "week")
                rows.append([B(text=f"🔥 Неделя — {rt.week_rub} ₽ ({rt.week_stars} ⭐)", url=link)])
            month = "sale" if "sale" in active else "month"
            link = await billing.create_link(bot, rt, month)
            label = "Продлить на месяц" if sub else "Премиум на месяц"
            price = (f"{rt.sale_rub} ₽ вместо {rt.price_rub}" if month == "sale" else f"{rt.price_rub} ₽")
            rows.append([B(text=f"⭐ {label} — {price}", url=link)])
            link = await billing.create_link(bot, rt, "year")
            saving = texts.year_saving(rt)
            rows.append([B(text=f"⭐ Год — {rt.year_rub} ₽" + (f" (−{saving}%)" if saving else ""), url=link)])
        except TelegramAPIError as e:
            log.error("cannot create invoice link: %s", e)
        if card_pay.ready(settings):
            rows.append([B(text=f"💳 Картой — {rt.price_rub} ₽ за 30 дней", callback_data="prem:card")])
        if sub and sub.charge_id and sub.source == "stars":
            rows.append([B(text="Вернуть автопродление", callback_data="prem:resume")])
    rows.append([B(text="📄 Условия", callback_data="prem:terms")])
    tiers = factory.tier_overrides(rt)
    stronger = factory.tier_model(settings, "premium", tiers) != factory.tier_model(settings, "free", tiers)
    text = texts.premium_pitch(rt, u, sub, settings.default_tz, stronger_model=stronger, card=card_pay.ready(settings),
                               offers={} if sub else active)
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
    product = billing.product_of(ev.invoice_payload)
    if product is None or not product.recurring:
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
    if rt.access_mode != "allowlist" or await runtime.is_allowed(s, settings, user_id):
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
    product = billing.product_of(q.invoice_payload)
    if err is None and product and product.offer:
        async with sessionmaker() as s:
            ok = await offers.usable(s, q.from_user.id, product.offer)
        if not ok:
            err = "Это предложение уже не действует. Откройте /premium — там актуальные цены. Звёзды не списаны."
    await q.answer(ok=err is None, error_message=err)


@router.message(F.successful_payment)
async def paid(m: Message, settings: Settings, sessionmaker):
    sp = m.successful_payment
    try:
        async with sessionmaker() as s:
            await repo.upsert_user(s, m.from_user)
            sub, old_charge = await billing.apply_payment(s, m.from_user.id, sp)
            product = billing.product_of(sp.invoice_payload)
            if sub is not None and product and product.offer:
                await offers.mark_paid(s, m.from_user.id, product.offer)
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
            what = product.title.lower() if product else "Премиум"
            await m.bot.send_message(uid, f"💰 {'Продление' if renewal else 'Новая оплата'}: {html.escape(who)} "
                                          f"(<code>{m.from_user.id}</code>) — {sp.total_amount} ⭐, {what}",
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


# ---------- оплата картой (CloudPayments) ----------

CARD_TEXT = ("💳 <b>Оплата картой</b>\n\n"
             "Премиум на 30 дней — <b>{amount} ₽</b>, разовый платёж без автопродления.\n\n"
             "1. Нажмите «Оплатить» — откроется защищённая страница CloudPayments.\n"
             "2. Введите данные карты (подойдут карты российских банков, СБП — если есть на странице).\n"
             "3. Возвращайтесь сюда: Премиум включится сам за пару минут. Можно не ждать — нажмите «Я оплатил».")


@router.callback_query(F.data == "prem:card")
async def card_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    """Счёт на оплату картой: ссылка на страницу CloudPayments и кнопка «Я оплатил»."""
    if not card_pay.ready(settings):
        await c.answer("Оплата картой сейчас недоступна.", show_alert=True)
        return
    try:
        async with sessionmaker() as s:
            await repo.upsert_user(s, c.from_user)
            rt = await runtime.load(s, settings)
            if not await _may_buy(s, settings, rt, c.from_user.id):
                await c.answer("Бот временно закрыт — оплата сейчас не принимается.", show_alert=True)
                return
            order = await card_pay.create_order(s, settings, rt, c.from_user.id)
            await s.commit()
    except card_pay.CardError as e:
        log.error("card order for %s failed: %s", c.from_user.id, e)
        await c.answer("Не получилось создать счёт. Попробуйте через пару минут или оплатите звёздами.", show_alert=True)
        return
    await c.answer()
    await c.message.answer(CARD_TEXT.format(amount=order.amount), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [B(text=f"💳 Оплатить {order.amount} ₽", url=order.url)],
        [B(text="✅ Я оплатил", callback_data=f"prem:cardok:{order.invoice_id}")]]))


@router.callback_query(F.data.startswith("prem:cardok:"))
async def card_paid_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    invoice = c.data.split(":", 2)[2]
    async with sessionmaker() as s:
        order = await s.get(CardOrder, invoice)
        if order is None or order.user_id != c.from_user.id:
            await c.answer("Счёт не найден. Откройте /premium и оформите заново.", show_alert=True)
            return
        if order.status == "paid":
            sub = await s.get(Subscription, c.from_user.id)
            until = f" до {texts.when(sub.expires_at, settings.default_tz)}" if sub else ""
            await c.answer(f"Оплата уже пришла — Премиум действует{until}.", show_alert=True)
            return
    try:
        order, sub = await card_pay.check_and_save(sessionmaker, settings, invoice)
    except card_pay.CardError as e:
        log.warning("card check %s failed: %s", invoice, e)
        await c.answer("Не получилось проверить оплату. Попробуйте через минуту.", show_alert=True)
        return
    if not sub:
        await c.answer("Оплата пока не пришла. Если вы уже оплатили — подождите минуту: Премиум включится сам "
                       "и я напишу. Не пришло за 15 минут — /paysupport.", show_alert=True)
        return
    await c.answer("✅ Оплата получена!")
    await card_pay.announce(c.bot, sessionmaker, settings, order, sub)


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

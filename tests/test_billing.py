from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest

from app import billing, limits, plans, runtime
from app.bot import admin, premium
from app.config import Settings
from app.db import repo
from app.db.models import Payment, Subscription, UsageWindow, utcnow
from tests.helpers import buttons, cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], price_stars=150)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def payment(charge="ch1", first=True, recurring=True, until=None, amount=150, payload=billing.PAYLOAD):
    return NS(currency="XTR", total_amount=amount, invoice_payload=payload, telegram_payment_charge_id=charge,
              provider_payment_charge_id="p", is_recurring=recurring, is_first_recurring=first,
              subscription_expiration_date=until)


def close(dt, target, tol=timedelta(minutes=2)):
    return abs(dt - target) < tol


async def test_first_payment_renewal_and_duplicates(sm):
    async with sm() as s:
        s.add(UsageWindow(user_id=2, started_at=utcnow(), ends_at=utcnow() + timedelta(days=3), notify=True))
        await s.flush()
        sub, old = await billing.apply_payment(s, 2, payment("ch1"))
        assert old is None and sub.auto_renew and sub.charge_id == "ch1" and sub.source == "stars"
        assert close(sub.expires_at, utcnow() + timedelta(days=30))
        assert await s.get(UsageWindow, 2) is None                 # лимиты с чистого листа
        assert (await plans.plan_for(s, ST, 2)).key == "premium"

        assert await billing.apply_payment(s, 2, payment("ch1")) == (None, None)  # повторная доставка
        assert close(sub.expires_at, utcnow() + timedelta(days=30))

        until = int((utcnow() + timedelta(days=60)).timestamp())    # автопродление через месяц
        sub2, old = await billing.apply_payment(s, 2, payment("ch2", first=False, until=until))
        assert old is None and sub2.charge_id == "ch1"              # для отмены нужен первый платёж
        assert close(sub2.expires_at, datetime.fromtimestamp(until, timezone.utc))
        await s.commit()
        assert len((await s.execute(Payment.__table__.select())).all()) == 2


async def test_second_purchase_stacks_and_cancels_old(sm):
    async with sm() as s:
        await billing.apply_payment(s, 2, payment("ch1"))
        sub, old = await billing.apply_payment(s, 2, payment("ch9"))  # купил ещё раз поверх
        assert old == "ch1" and sub.charge_id == "ch9"
        assert close(sub.expires_at, utcnow() + timedelta(days=60))


async def test_payment_extends_granted_premium(sm):
    async with sm() as s:
        await plans.grant(s, 2, 10)
        sub, _ = await billing.apply_payment(s, 2, payment("ch1"))
        assert close(sub.expires_at, utcnow() + timedelta(days=40))


async def test_pre_checkout_validation(sm):
    async with sm() as s:
        rt = await runtime.load(s, ST)
    ok = NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=150)
    buyer = NS(id=2)
    assert billing.check_pre_checkout(ok, rt) is None
    assert billing.check_pre_checkout(NS(invoice_payload="x", currency="XTR", total_amount=150), rt)
    assert billing.check_pre_checkout(NS(invoice_payload=billing.PAYLOAD, currency="RUB", total_amount=150), rt)
    assert "Цена изменилась" in billing.check_pre_checkout(
        NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=100), rt)
    q = NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=1, answer=AsyncMock(), from_user=buyer)
    await premium.pre_checkout(q, ST, sm)
    assert q.answer.await_args.kwargs["ok"] is False
    q = NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=150, answer=AsyncMock(), from_user=buyer)
    await premium.pre_checkout(q, ST, sm)
    assert q.answer.await_args.kwargs["ok"] is True

    # бот закрыт: новому человеку платить не даём (он не сможет пользоваться), подписчику — можно
    closed = Settings(bot_token="1:x", owner_ids=[1], price_stars=150, access_mode="allowlist")
    q = NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=150, answer=AsyncMock(), from_user=buyer)
    await premium.pre_checkout(q, closed, sm)
    assert q.answer.await_args.kwargs["ok"] is False and "закрыт" in q.answer.await_args.kwargs["error_message"]
    async with sm() as s:
        await plans.grant(s, 2, 1)
        await s.commit()
    q = NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=150, answer=AsyncMock(), from_user=buyer)
    await premium.pre_checkout(q, closed, sm)
    assert q.answer.await_args.kwargs["ok"] is True


async def test_invoice_link_is_star_subscription(sm):
    bot = AsyncMock()
    bot.create_invoice_link.return_value = "https://t.me/$inv"
    async with sm() as s:
        rt = await runtime.load(s, ST)
    assert await billing.create_link(bot, rt) == "https://t.me/$inv"
    kw = bot.create_invoice_link.await_args.kwargs
    assert kw["currency"] == "XTR" and kw["subscription_period"] == 2592000 and kw["provider_token"] == ""
    assert len(kw["prices"]) == 1 and kw["prices"][0].amount == 150 and len(kw["payload"].encode()) <= 128


async def test_premium_view_and_autorenew_toggle(sm):
    m = msg("/premium", uid=2)
    m.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.premium_cmd(m, ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert "150 ⭐" in text and "Бесплатный" in text
    assert buttons(kb) == ["https://t.me/$inv", "https://t.me/$inv", "prem:terms"]          # месяц и год

    async with sm() as s:
        await billing.apply_payment(s, 2, payment("ch1"))
        await s.commit()
    c = cb("prem:cancel", uid=2)
    c.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.autorenew_cb(c, ST, sm)
    assert buttons(c.message.edit_text.await_args.kwargs["reply_markup"]) == ["https://t.me/$inv", "https://t.me/$inv", "prem:resume", "prem:terms"]
    kw = c.bot.edit_user_star_subscription.await_args.kwargs
    assert kw == {"user_id": 2, "telegram_payment_charge_id": "ch1", "is_canceled": True}
    async with sm() as s:
        assert (await s.get(Subscription, 2)).auto_renew is False

    c = cb("prem:cancel", uid=2)                                    # Telegram отказал — честно говорим
    c.bot.edit_user_star_subscription.side_effect = TelegramBadRequest(method=AsyncMock(), message="no")
    await premium.autorenew_cb(c, ST, sm)
    assert c.answer.await_args.kwargs.get("show_alert")


async def test_successful_payment_handler(sm):
    m = msg("", uid=2)
    m.successful_payment = payment("ch1")
    await premium.paid(m, ST, sm)
    assert "Премиум подключён" in m.answer.await_args.args[0]
    owner_note = m.bot.send_message.await_args
    assert owner_note.args[0] == 1 and "150 ⭐" in owner_note.args[1]
    await premium.paid(m, ST, sm)                                   # дубль события — тишина
    assert m.answer.await_count == 1


async def test_owner_grant_refund_reply(sm):
    stranger = msg("/grant 2 30", uid=2)
    await admin.grant_cmd(stranger, NS(args="2 30"), ST, sm)        # не владелец — ничего
    stranger.answer.assert_not_awaited()

    m = msg("/grant @user2 7")
    await admin.grant_cmd(m, NS(args="@user2 7"), ST, sm)
    assert "Премиум для <code>2</code>" in m.answer.await_args.args[0]
    async with sm() as s:
        assert (await plans.plan_for(s, ST, 2)).key == "premium"
        await billing.apply_payment(s, 2, payment("ch1"))
        await s.commit()

    m = msg("/refund 2")
    await admin.refund_cmd(m, NS(args="2"), ST, sm)
    assert m.bot.refund_star_payment.await_args.kwargs == {"user_id": 2, "telegram_payment_charge_id": "ch1"}
    async with sm() as s:
        assert (await plans.plan_for(s, ST, 2)).key == "free"
        assert await billing.last_payment(s, 2) is None             # возвращённый платёж больше не «последний»

    m = msg("/reply 2 Здравствуйте")
    await admin.reply_cmd(m, NS(args="2 Здравствуйте"), ST)
    assert m.bot.send_message.await_args.args[0] == 2


async def test_paysupport_forwards_to_owner(sm):
    m = msg("/paysupport", uid=2)
    await premium.paysupport_cmd(m, NS(args=None), ST, sm)
    assert "Помощь с оплатой" in m.answer.await_args.args[0]
    m = msg("/paysupport не включился", uid=2)
    await premium.paysupport_cmd(m, NS(args="не <b>включился</b>"), ST, sm)
    sent = m.bot.send_message.await_args
    assert sent.args[0] == 1 and "&lt;b&gt;" in sent.args[1] and "/refund 2" in sent.args[1]


async def test_renewal_keeps_granted_and_stacked_days(sm):
    """Каждый платёж — 30 дней поверх уже оплаченного и подаренного (а не «до даты Telegram»)."""
    async with sm() as s:
        await billing.apply_payment(s, 2, payment("ch1"))                # день 0: до дня 30
        await plans.grant(s, 2, 30)                                      # подарок: до дня 60
        sub = await s.get(Subscription, 2)
        assert sub.source == "stars"                                     # подарок не ломает автопродление
        until = int((utcnow() + timedelta(days=30)).timestamp())         # Telegram: следующий период кончится на 30-й день от продления
        sub, _ = await billing.apply_payment(s, 2, payment("ch2", first=False, until=until))
        assert close(sub.expires_at, utcnow() + timedelta(days=90))      # 2 платежа + 30 подаренных = 90


async def test_new_purchase_after_cancel_returns_old_charge(sm):
    async with sm() as s:
        sub, _ = await billing.apply_payment(s, 2, payment("ch1"))
        sub.auto_renew = False                                           # отключил продление, потом купил заново
        _, old = await billing.apply_payment(s, 2, payment("ch7"))
        assert old == "ch1"                                              # прежнюю подписку отменим ещё раз — на всякий случай


async def test_resume_is_honest_and_subscription_events_update_flag(sm):
    async with sm() as s:
        sub, _ = await billing.apply_payment(s, 2, payment("ch1"))
        sub.auto_renew = False
        await s.commit()
    c = cb("prem:resume", uid=2)
    c.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.autorenew_cb(c, ST, sm)
    assert c.bot.edit_user_star_subscription.await_args.kwargs["is_canceled"] is False
    assert "Мои звёзды" in c.message.answer.await_args.args[0]           # объясняем, что включить нужно в Telegram
    async with sm() as s:
        assert (await s.get(Subscription, 2)).auto_renew is False         # не обещаем того, чего ещё не случилось

    bot = AsyncMock()
    ev = NS(user=NS(id=2), invoice_payload=billing.PAYLOAD, state="active")
    await premium.subscription_changed(ev, bot, ST, sm)                   # человек возобновил в настройках Telegram
    async with sm() as s:
        assert (await s.get(Subscription, 2)).auto_renew is True
    ev.state = "failed"                                                   # на продление не хватило звёзд
    await premium.subscription_changed(ev, bot, ST, sm)
    async with sm() as s:
        assert (await s.get(Subscription, 2)).auto_renew is False
    assert "не хватило звёзд" in bot.send_message.await_args.args[1]
    await premium.subscription_changed(NS(user=NS(id=2), invoice_payload="другое", state="active"), bot, ST, sm)
    async with sm() as s:
        assert (await s.get(Subscription, 2)).auto_renew is False


async def test_revoke_stops_telegram_renewal_and_demo_without_args_is_safe(sm):
    async with sm() as s:
        await billing.apply_payment(s, 2, payment("ch1"))
        await runtime.set_value(s, "demo_video_id", "dQw4w9WgXcQ")
        await s.commit()
    m = msg("/revoke 2")
    await admin.revoke_cmd(m, NS(args="2"), ST, sm)
    assert m.bot.edit_user_star_subscription.await_args.kwargs == {
        "user_id": 2, "telegram_payment_charge_id": "ch1", "is_canceled": True}
    assert "⚠️" not in m.answer.await_args.args[0]
    m = msg("/revoke 2")                                                  # Telegram отказал — владелец должен узнать
    m.bot.edit_user_star_subscription.side_effect = TelegramBadRequest(method=AsyncMock(), message="no")
    await admin.revoke_cmd(m, NS(args="2"), ST, sm)
    assert "звёзды могут" in m.answer.await_args.args[0]

    m = msg("/demo")                                                      # нажатие на /demo в тексте панели
    await admin.demo_cmd(m, NS(args=None), ST, sm, AsyncMock())
    assert "youtu.be/dQw4w9WgXcQ" in m.answer.await_args.args[0]
    async with sm() as s:
        assert (await runtime.load(s, ST)).demo_video_id == "dQw4w9WgXcQ"

    m = msg("/refund 2 chX")                                              # платёж, которого нет в журнале
    await admin.refund_cmd(m, NS(args="2 chX"), ST, sm)
    assert m.bot.refund_star_payment.await_args.kwargs["telegram_payment_charge_id"] == "chX"

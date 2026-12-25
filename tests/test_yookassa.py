"""Оплата картой счётом в чате (ЮKassa): email для чека, счёт с чеком 54-ФЗ, проверка перед списанием, Премиум."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from aiogram.methods import AnswerCallbackQuery, AnswerPreCheckoutQuery, SendInvoice, SendMessage
from aiogram.types import PreCheckoutQuery, SuccessfulPayment, User as TgUser
from sqlalchemy import select

from app import offers, plans, pulse, runtime, stats, yookassa_pay
from app.config import Settings
from app.db.models import BuyerEmail, Payment, Subscription, utcnow
from tests.helpers import World, button, make_db, plain

OWNER, BUYER, OTHER = 1, 2, 3
LIVE = Settings(bot_token="1:x", owner_ids=[OWNER], payment_token="390540012:LIVE:777", price_rub=390, year_rub=2900)
TEST = LIVE.model_copy(update={"payment_token": "381764678:TEST:777"})
OFF = LIVE.model_copy(update={"payment_token": None})


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(OWNER, BUYER, OTHER))
    yield sm
    await engine.dispose()


@pytest.fixture
def w(sm, monkeypatch):
    return World(sm, monkeypatch, LIVE)


def callbacks(m):
    return [b.callback_data for row in m.reply_markup.inline_keyboard for b in row if b.callback_data]


async def alert(w):
    return [x.text for x in w.sent if isinstance(x, AnswerCallbackQuery) and x.show_alert][-1]


async def buy(w, key="month", uid=BUYER, email="ivan@mail.ru"):
    """Нажать тариф, при первом разе написать email → счёт."""
    out = await w.press(f"prem:yk:{key}", uid)
    if out and isinstance(out[0], SendMessage):
        out = await w.say(email, uid)
    return next(x for x in out if isinstance(x, SendInvoice))


async def pre_checkout(w, inv, uid=BUYER, amount=None):
    await w._feed(pre_checkout_query=PreCheckoutQuery(
        id="q", from_user=TgUser(id=uid, is_bot=False, first_name="U"), currency=inv.currency,
        total_amount=amount or inv.prices[0].amount, invoice_payload=inv.payload))
    return [x for x in w.sent if isinstance(x, AnswerPreCheckoutQuery)][-1]


async def pay(w, inv, uid=BUYER, charge="tg1"):
    return await w.say(None, uid, successful_payment=SuccessfulPayment(
        currency=inv.currency, total_amount=inv.prices[0].amount, invoice_payload=inv.payload,
        telegram_payment_charge_id=charge, provider_payment_charge_id="2d8f-yk"))


async def test_full_purchase(w, sm):
    prem = (await w.say("/premium", BUYER))[0]
    assert "банковской картой (месяц или год, разовый платёж без автопродления)" in prem.text
    choice = (await w.press(button(prem, "💳 Картой").callback_data, BUYER))[0]
    assert callbacks(choice) == ["prem:yk:month", "prem:yk:year"] and "Тестовый" not in choice.text
    ask = (await w.press("prem:yk:month", BUYER))[0]
    assert "На какой email прислать чек" in ask.text
    for bad in ("ivan", "ivan@mail", "ivan@@mail.ru", "иван@mail.ru", "ivan@mail.ru, petr@mail.ru", ".a@mail.ru"):
        assert "не похоже на email" in (await w.say(bad, BUYER))[0].text, bad
    inv = (await w.say("  Ivan.Petrov+chek@Mail.RU ", BUYER))[0]

    assert isinstance(inv, SendInvoice) and inv.chat_id == BUYER and inv.currency == "RUB"
    assert inv.provider_token == LIVE.payment_token and [p.amount for p in inv.prices] == [39000]     # копейки
    assert json.loads(inv.provider_data) == {"receipt": {
        "customer": {"email": "Ivan.Petrov+chek@mail.ru"},
        "items": [{"description": "Премиум-доступ к Telegram-боту на 30 дней", "quantity": 1,
                   "amount": {"value": "390.00", "currency": "RUB"}, "vat_code": 7,
                   "payment_mode": "full_payment", "payment_subject": "service"}],
        "tax_system_code": 2}}
    assert inv.reply_markup.inline_keyboard[0][0].pay and len(inv.title) <= 32 and len(inv.description) <= 255
    assert inv.start_parameter                                               # пересланный счёт чужой человек не оплатит

    assert (await pre_checkout(w, inv)).ok is True
    out = await pay(w, inv)
    mine = next(x for x in out if x.chat_id == BUYER)
    assert "Премиум подключён" in mine.text and "Чек придёт на Ivan.Petrov+chek@mail.ru" in mine.text
    told = next(x for x in out if x.chat_id == OWNER)
    assert "390 ₽" in told.text and "2d8f-yk" in told.text and "mail.ru" not in told.text
    assert await pay(w, inv) == []                                           # повторная доставка — без второго Премиума
    async with sm() as s:
        sub = await s.get(Subscription, BUYER)
        left = sub.expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
        assert sub.source == "card" and not sub.auto_renew and timedelta(days=29) < left < timedelta(days=31)
        row = (await s.execute(select(Payment))).scalar_one()
        assert (row.currency, row.amount, row.charge_id) == ("RUB", 390, "yk:tg1") and "2d8f-yk" in row.payload
        assert (await plans.plan_for(s, LIVE, BUYER)).key == "premium"
    inv = (await w.press("prem:yk:year", BUYER))[0]                          # второй раз email не спрашиваем
    assert isinstance(inv, SendInvoice) and inv.prices[0].amount == 290000
    await pay(w, inv, charge="tg2")
    async with sm() as s:
        left = (await s.get(Subscription, BUYER)).expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
        assert timedelta(days=394) < left < timedelta(days=396)              # год поверх месяца


async def test_receipt_settings_and_every_product(w, sm):
    async with sm() as s:
        await runtime.set_value(s, "receipt_vat", "1")
        await runtime.set_value(s, "receipt_tax_system", "3")
        await offers.give_week(s, BUYER)
        await offers.give_sale(s, BUYER)
        await s.commit()
    choice = (await w.press("prem:card", BUYER))[0]
    assert callbacks(choice) == ["prem:yk:week", "prem:yk:sale", "prem:yk:year"]
    for key, rub in (("week", 99), ("sale", 290), ("year", 2900)):
        inv = await buy(w, key)
        r = json.loads(inv.provider_data)["receipt"]
        assert inv.prices[0].amount == rub * 100 and r["items"][0]["amount"]["value"] == f"{rub}.00"
        assert r["items"][0]["vat_code"] == 1 and r["tax_system_code"] == 3
        assert len(inv.description) <= 255 and len(inv.payload.encode()) <= 128 and len(inv.title) <= 32
    week = await buy(w, "week")
    assert (await pre_checkout(w, week)).ok
    await pay(w, week)
    ans = await pre_checkout(w, week)                                        # предложение одноразовое
    assert not ans.ok and "Деньги не списаны" in ans.error_message
    await w.press("prem:yk:week", BUYER)
    assert "уже не действует" in await alert(w)


async def test_pre_checkout_refuses_wrong_invoices(w, sm):
    inv = await buy(w)
    assert "другому человеку" in (await pre_checkout(w, inv, uid=OTHER)).error_message
    assert "Цена изменилась" in (await pre_checkout(w, inv, amount=100)).error_message
    assert "устарел" in (await pre_checkout(w, inv.model_copy(update={"payload": "rub:nope:2"}))).error_message
    async with sm() as s:
        await runtime.set_value(s, "access_mode", "allowlist")
        await s.commit()
    ans = await pre_checkout(w, inv)
    assert not ans.ok and "закрыт" in ans.error_message and "Деньги не списаны" in ans.error_message


async def test_test_token_is_only_for_owner_and_testers(sm, monkeypatch):
    """Номера тестовых карт знают все: с тестовым токеном обычный человек не должен получить Премиум даром."""
    w = World(sm, monkeypatch, TEST)
    prem = (await w.say("/premium", BUYER))[0]
    assert "prem:card" not in callbacks(prem) and "банковской картой" not in prem.text
    for data in ("prem:card", "prem:yk:month"):
        await w.press(data, BUYER)
        assert "недоступна" in await alert(w)
    prem = (await w.say("/premium", OWNER))[0]
    choice = (await w.press(button(prem, "(тест)").callback_data, OWNER))[0]
    assert "Тестовый режим" in choice.text and "5555 5555 5555 4477" in choice.text
    inv = await buy(w, uid=OWNER)
    stolen = inv.model_copy(update={"payload": f"rub:month:{BUYER}"})
    assert not (await pre_checkout(w, stolen)).ok
    assert (await pre_checkout(w, inv, uid=OWNER)).ok
    out = await pay(w, inv, uid=OWNER)
    assert any("тестовый платёж" in x.text for x in out) and any("Тестовая оплата" in x.text for x in out)
    await w.say(f"/tester {OTHER}", OWNER)
    assert isinstance(await buy(w, uid=OTHER), SendInvoice)
    async with sm() as s:                                                    # в выручку не попадает
        assert (await s.execute(select(Payment.currency))).scalars().all() == ["TEST"]
        assert not any("₽" in line for line in await stats._money(s, utcnow()))
        assert "390 ₽" not in await pulse.build(s, TEST, utcnow() + timedelta(days=1))


async def test_change_and_forget_email(w, sm):
    inv = await buy(w)
    ask = (await w.press(button(inv, "другой email").callback_data, BUYER))[0]
    assert "Сейчас чеки приходят на ivan@mail.ru" in ask.text
    inv = (await w.say("petr@example.org", BUYER))[0]
    assert json.loads(inv.provider_data)["receipt"]["customer"]["email"] == "petr@example.org"
    ask = (await w.press("prem:ykmail:month", BUYER))[0]
    await w.press(button(ask, "Удалить").callback_data, BUYER)
    async with sm() as s:
        assert await s.get(BuyerEmail, BUYER) is None
    assert await w.say("текст", BUYER) == [] and w.rest.pop() == "текст"     # больше не ждём адрес


async def test_changing_mind_while_asked_for_email(w):
    for text in ("https://youtu.be/dQw4w9WgXcQ", "youtu.be/dQw4w9WgXcQ", "📚 Библиотека", "/library"):
        await w.press("prem:yk:month", BUYER)
        assert await w.say(text, BUYER) == [] and w.rest.pop() == text


async def test_broken_token_is_explained(w, sm, caplog):
    w.bad_token = True
    await w.press("prem:yk:month", BUYER)
    out = await w.say("ivan@mail.ru", BUYER)
    assert "Не получилось создать счёт" in out[0].text and "PAYMENT_PROVIDER_INVALID" in caplog.text
    assert "777" not in caplog.text                                          # токен в сообщения не попадает
    await w.press("prem:yk:month", BUYER)
    assert "Не получилось создать счёт" in await alert(w)
    assert "❌ Токен есть" in (await w.say("/cardpay", OWNER))[0].text


async def test_unsaved_payment_alerts_owner(w, monkeypatch, caplog):
    inv = await buy(w)

    async def broken(*a, **kw):
        raise RuntimeError("база недоступна")
    monkeypatch.setattr(yookassa_pay, "apply_payment", broken)
    with pytest.raises(RuntimeError):
        await pay(w, inv)
    assert "ОПЛАТА КАРТОЙ НЕ УЧТЕНА" in caplog.text and "2d8f-yk" in caplog.text and "/grant 2 30" in caplog.text


async def test_cardpay_command(sm, monkeypatch):
    text = (await World(sm, monkeypatch, OFF).say("/cardpay", OWNER))[0].text
    assert "не подключена" in text and "PAYMENT_TOKEN" in text and "только за звёзды" in plain(text)
    text = (await World(sm, monkeypatch, TEST).say("/cardpay", OWNER))[0].text
    assert "Telegram принимает токен" in text and "тестовый" in text and "НДС 5%" in text and "Как проверить" in text
    w = World(sm, monkeypatch, LIVE)
    text = (await w.say("/cardpay", OWNER))[0].text
    assert "боевой" in text and "Как проверить" not in text
    assert await w.say("/cardpay", BUYER) == []
    assert "Оплата картой (ЮKassa) подключена" in (await w.say("/admin", OWNER))[0].text


async def test_without_token_nothing_changes(sm, monkeypatch):
    w = World(sm, monkeypatch, OFF)
    prem = (await w.say("/premium", BUYER))[0]
    assert "prem:card" not in callbacks(prem) and "только звёздами" in prem.text

"""Оплата Премиума картой через CloudPayments: счёт, проверка оплаты, кнопки в /premium, воркер, /cardpay."""
import base64
import json
from datetime import timedelta

import httpx
import pytest

from app import card_pay, runtime
from app.bot import admin, premium
from app.config import Settings
from app.db.models import CardOrder, Payment, Subscription, utcnow
from tests.helpers import buttons, cb, make_db, msg

KEYS = dict(cloudpayments_public_id="pk_test", cloudpayments_api_secret="secret")
ST = Settings(bot_token="1:x", owner_ids=[1], price_rub=299, **KEYS)
NO_KEYS = Settings(bot_token="1:x", owner_ids=[1], price_rub=299)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


def client(handler, calls: list) -> httpx.AsyncClient:
    def wrapped(request: httpx.Request):
        calls.append(request)
        return handler(request)
    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped))


def found(tx=555, status="Completed", amount=299, currency="RUB"):
    return {"Success": True, "Message": None, "Model": {"TransactionId": tx, "Status": status, "Amount": amount,
                                                        "Currency": currency, "InvoiceId": "x"}}


@pytest.fixture
def api(monkeypatch):
    """Подменяем CloudPayments: state["find"] — что ответит payments/find."""
    state = {"calls": [], "find": {"Success": False, "Message": "Not found"}, "n": 0}

    async def call(settings, endpoint, params=None, client=None):
        state["calls"].append((endpoint, params))
        if endpoint == "orders/create":
            state["n"] += 1
            return {"Success": True, "Model": {"Id": "o", "Url": f"https://orders.cloudpayments.ru/d/{state['n']}"}}
        if endpoint == "payments/find":
            return state["find"]
        return {"Success": True, "Message": "ok"}
    monkeypatch.setattr(card_pay, "_call", call)
    return state


async def test_order_request_and_reuse(sm):
    calls = []

    def ok(request):
        return httpx.Response(200, json={"Success": True, "Model": {"Id": "o1", "Url": "https://orders.cloudpayments.ru/d/o1"}})
    async with sm() as s:
        rt = await runtime.load(s, ST)
        order = await card_pay.create_order(s, ST, rt, 2, client(ok, calls))
        again = await card_pay.create_order(s, ST, rt, 2, client(ok, calls))
    req = calls[0]
    assert str(req.url) == "https://api.cloudpayments.ru/orders/create" and len(calls) == 1   # свежий счёт — тот же
    assert req.headers["authorization"] == "Basic " + base64.b64encode(b"pk_test:secret").decode()
    body = json.loads(req.content)
    assert body["Amount"] == 299 and body["Currency"] == "RUB" and body["AccountId"] == "2"
    assert body["InvoiceId"] == order.invoice_id and order.invoice_id.startswith("P2-")
    assert again.invoice_id == order.invoice_id and order.url == "https://orders.cloudpayments.ru/d/o1"


@pytest.mark.parametrize("response, error", [
    (httpx.Response(401), "не принял ключи"),
    (httpx.Response(500), "ошибкой 500"),
    (httpx.Response(200, json={"Success": False, "Message": "Invalid amount"}), "Invalid amount"),
])
async def test_order_errors_are_explained(sm, response, error):
    async with sm() as s:
        rt = await runtime.load(s, ST)
        with pytest.raises(card_pay.CardError, match=error):
            await card_pay.create_order(s, ST, rt, 2, client(lambda r: response, []))
    with pytest.raises(card_pay.CardError, match="не подключена"):
        await card_pay.ping(NO_KEYS)


async def test_check_grants_premium_once(sm, api):
    async with sm() as s:
        rt = await runtime.load(s, ST)
        order = await card_pay.create_order(s, ST, rt, 2)
        await s.commit()
    for answer in ({"Success": False, "Message": "Not found"}, found(status="Declined"), found(amount=1),
                   found(currency="USD")):
        api["find"] = answer
        got, sub = await card_pay.check_and_save(sm, ST, order.invoice_id)
        assert sub is None and got.status == "new"
    api["find"] = found()
    got, sub = await card_pay.check_and_save(sm, ST, order.invoice_id)
    assert got.status == "paid" and got.transaction_id == "555" and sub.source == "card"
    assert abs(sub.expires_at.replace(tzinfo=None) - (utcnow() + timedelta(days=30)).replace(tzinfo=None)) < timedelta(minutes=2)
    assert (await card_pay.check_and_save(sm, ST, order.invoice_id))[1] is None             # второй раз не продлеваем
    async with sm() as s:                                                                     # тот же платёж под другим счётом
        s.add(CardOrder(invoice_id="P2-dup", user_id=2, amount=299, url="u", status="new"))
        await s.commit()
    assert (await card_pay.check_and_save(sm, ST, "P2-dup"))[1] is None
    async with sm() as s:
        pays = (await s.execute(Payment.__table__.select())).all()
        assert [(p.currency, p.amount, p.charge_id) for p in pays] == [("RUB", 299, "cp:555")]
        sub = await s.get(Subscription, 2)
        assert abs(sub.expires_at.replace(tzinfo=None) - (utcnow() + timedelta(days=30)).replace(tzinfo=None)) < timedelta(minutes=2)


async def _order(sm, invoice):
    async with sm() as s:
        return await s.get(CardOrder, invoice)


async def test_card_button_and_paid_flow(sm, api):
    m = msg("/premium", uid=2)
    m.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.premium_cmd(m, ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert buttons(kb) == ["https://t.me/$inv", "https://t.me/$inv", "prem:card", "prem:terms"]
    assert "банковской картой (299 ₽ за 30 дней" in text

    m = msg("/premium", uid=2)                                                        # без ключей кнопки нет
    m.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.premium_cmd(m, NO_KEYS, sm)
    assert "prem:card" not in buttons(m.answer.await_args.kwargs["reply_markup"])

    c = cb("prem:card", uid=2)
    await premium.card_cb(c, ST, sm)
    text, kb = c.message.answer.await_args.args[0], c.message.answer.await_args.kwargs["reply_markup"]
    assert "299 ₽" in text and "без автопродления" in text
    url, check = buttons(kb)
    assert url == "https://orders.cloudpayments.ru/d/1" and check.startswith("prem:cardok:P2-")

    c = cb(check, uid=3)                                                                # чужой счёт
    await premium.card_paid_cb(c, ST, sm)
    assert "не найден" in c.answer.await_args.args[0]
    c = cb(check, uid=2)                                                                # ещё не оплатил
    await premium.card_paid_cb(c, ST, sm)
    assert "пока не пришла" in c.answer.await_args.args[0] and c.answer.await_args.kwargs["show_alert"]

    api["find"] = found()
    c = cb(check, uid=2)
    await premium.card_paid_cb(c, ST, sm)
    assert c.answer.await_args.args[0] == "✅ Оплата получена!"
    sent = {call.args[0]: call.args[1] for call in c.bot.send_message.await_args_list}
    assert "Премиум подключён" in sent[2] and "без автопродления" in sent[2] and "299 ₽" in sent[1]
    c = cb(check, uid=2)
    await premium.card_paid_cb(c, ST, sm)
    assert "уже пришла" in c.answer.await_args.args[0]


async def test_card_errors_and_closed_bot(sm, api, monkeypatch):
    async def broken(*a, **kw):
        raise card_pay.CardError("CloudPayments не отвечает")
    c = cb("prem:card", uid=2)
    await premium.card_cb(c, NO_KEYS, sm)
    assert "недоступна" in c.answer.await_args.args[0]
    async with sm() as s:
        await runtime.set_value(s, "access_mode", "allowlist")
        await s.commit()
    c = cb("prem:card", uid=2)
    await premium.card_cb(c, ST, sm)
    assert "временно закрыт" in c.answer.await_args.args[0]
    async with sm() as s:
        await runtime.set_value(s, "access_mode", "public")
        await s.commit()
    monkeypatch.setattr(card_pay, "_call", broken)
    c = cb("prem:card", uid=2)
    await premium.card_cb(c, ST, sm)
    assert "Не получилось создать счёт" in c.answer.await_args.args[0]


async def test_worker_finds_payments_and_retires_old_orders(sm, api):
    from unittest.mock import AsyncMock
    async with sm() as s:
        s.add(CardOrder(invoice_id="P2-new", user_id=2, amount=299, url="u", status="new"))
        s.add(CardOrder(invoice_id="P3-old", user_id=3, amount=299, url="u", status="new",
                        created_at=utcnow() - timedelta(days=2)))
        await s.commit()
    bot = AsyncMock()
    api["find"] = found()
    await card_pay.tick({"settings": ST, "sessionmaker": sm, "bot": bot})
    assert api["calls"] == [("payments/find", {"InvoiceId": "P2-new"})]
    assert (await _order(sm, "P2-new")).status == "paid" and (await _order(sm, "P3-old")).status == "expired"
    assert {call.args[0] for call in bot.send_message.await_args_list} == {1, 2}
    await card_pay.tick({"settings": NO_KEYS, "sessionmaker": sm, "bot": bot})                # без ключей — ничего


async def test_cardpay_command(sm, api):
    m = msg("/cardpay")
    await admin.cardpay_cmd(m, NO_KEYS, sm)
    assert "не подключена" in m.answer.await_args.args[0] and "CLOUDPAYMENTS_PUBLIC_ID" in m.answer.await_args.args[0]
    m = msg("/cardpay")
    await admin.cardpay_cmd(m, ST, sm)
    assert "✅ Оплата картой подключена" in m.answer.await_args.args[0]
    m = msg("/cardpay", uid=2)
    await admin.cardpay_cmd(m, ST, sm)
    m.answer.assert_not_awaited()

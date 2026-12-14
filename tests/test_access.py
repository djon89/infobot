"""Закрытый режим: разовое открытие при обновлении, закрытие только с подтверждением, уведомление владельцу,
когда закрытый бот отказал новому человеку."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import runtime
from app.bot import admin
from app.bot.middlewares import AccessMiddleware
from app.config import Settings
from app.db.models import BotMeta
from tests.helpers import buttons, cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], access_mode="allowlist")


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


async def mode(sm) -> str:
    async with sm() as s:
        return (await runtime.load(s, ST)).access_mode


async def test_opened_once_on_update_then_owner_decides(sm):
    assert await mode(sm) == "allowlist"                                  # как в .env при установке
    async with sm() as s:
        assert await runtime.open_once(s, "open_public_test") is True
        await s.commit()
    assert await mode(sm) == "public"
    async with sm() as s:
        await runtime.set_value(s, "access_mode", "allowlist")              # владелец потом закрыл сам
        assert await runtime.open_once(s, "open_public_test") is False      # повторный запуск не открывает
        await s.commit()
    assert await mode(sm) == "allowlist"


async def test_closing_needs_confirmation(sm):
    async with sm() as s:
        await runtime.set_value(s, "access_mode", "public")
        await s.commit()
    for data in ("adm:closeask", "adm:access"):                              # и старая кнопка тоже спрашивает
        c = cb(data)
        await admin.admin_cb(c, ST, sm, AsyncMock())
        assert "Закрыть бота?" in c.message.answer.await_args.args[0]
        assert buttons(c.message.answer.await_args.kwargs["reply_markup"]) == ["adm:close", "adm:keep"]
        assert await mode(sm) == "public"
    c = cb("adm:keep")
    c.message.delete = AsyncMock()
    await admin.admin_cb(c, ST, sm, AsyncMock())
    assert await mode(sm) == "public"
    await admin.admin_cb(cb("adm:close"), ST, sm, AsyncMock())
    assert await mode(sm) == "allowlist"
    c = cb("adm:open")
    await admin.admin_cb(c, ST, sm, AsyncMock())
    assert await mode(sm) == "public" and "Бот открыт" in c.answer.await_args.args[0]
    c = cb("adm:open", uid=2)                                                # не владелец — ничего
    await admin.admin_cb(c, ST, sm, AsyncMock())


async def test_owner_is_told_when_closed_bot_refuses_newcomer(sm):
    mw = AccessMiddleware(ST)
    handler = AsyncMock()
    m = msg("/start", uid=2)
    m.successful_payment = m.refunded_payment = None
    m.guest_query_id = None
    await mw(handler, m, {"sessionmaker": sm})
    handler.assert_not_awaited()
    assert "закрытом режиме" in m.answer.await_args.args[0]
    sent = m.bot.send_message.await_args
    assert sent.args[0] == 1 and "не смог начать" in sent.args[1]
    assert buttons(sent.kwargs["reply_markup"]) == ["adm:open", "adm:allow:2"]

    m2 = msg("привет", uid=3)                                                 # второй за 6 часов — без уведомления
    m2.successful_payment = m2.refunded_payment = None
    m2.guest_query_id = None
    await mw(handler, m2, {"sessionmaker": sm})
    m2.bot.send_message.assert_not_awaited()
    async with sm() as s:
        assert (await s.get(BotMeta, "closed_notice")) is not None

    c = cb("adm:allow:2")                                                     # «пустить только его»
    await admin.admin_cb(c, ST, sm, AsyncMock())
    assert c.bot.send_message.await_args.args[0] == 2
    async with sm() as s:
        assert await runtime.is_allowed(s, ST, 2)
    handler.reset_mock()
    m = msg("ссылка", uid=2)
    m.successful_payment = m.refunded_payment = None
    await mw(handler, m, {"sessionmaker": sm})
    handler.assert_awaited()

"""Общие заготовки для тестов."""
import os
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import event

from app.db import repo
from app.db.session import init_db, make_engine, make_sessionmaker


class FakeRouter:
    """Вместо LLMRouter: одна модель на все тарифы (или свои ранги через ranks)."""

    def __init__(self, llm=None, ranks: dict | None = None, by_plan: dict | None = None):
        self.llm, self.ranks, self.by_plan = llm, ranks or {}, by_plan or {}

    def for_plan(self, plan_key: str):
        return self.by_plan.get(plan_key, self.llm)

    def for_compare(self, model: str):
        return self.by_plan.get(model, self.llm)

    def rank_for(self, plan_key: str) -> int:
        return self.ranks.get(plan_key, 3 if plan_key == "owner" else 1)


def tg_user(uid: int = 1, username: str = "u"):
    return MagicMock(id=uid, username=username, first_name="U", language_code="ru")


async def make_db(users=(1,)):
    """База в памяти с включённой проверкой внешних ключей и готовыми пользователями.
    TEST_DATABASE_URL=postgresql+asyncpg://… — прогнать тесты на PostgreSQL, как на сервере (таблицы пересоздаются)."""
    url = os.environ.get("TEST_DATABASE_URL") or "sqlite+aiosqlite:///:memory:"
    engine = make_engine(url)
    if url.startswith("sqlite"):
        event.listen(engine.sync_engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
    else:
        from app.db.models import Base
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
    await init_db(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        for uid in users:
            await repo.upsert_user(s, tg_user(uid, f"user{uid}"))
        await s.commit()
    return engine, sm


def cb(data: str, uid: int = 1):
    """Нажатие инлайн-кнопки."""
    c = MagicMock()
    c.data = data
    c.from_user = tg_user(uid)
    c.message.chat.id = 10
    c.message.message_id = 55
    c.message.text = ""
    c.message.answer = AsyncMock(return_value=MagicMock(message_id=77))
    c.message.edit_text = AsyncMock()
    c.message.edit_reply_markup = AsyncMock()
    c.answer = AsyncMock()
    c.bot = AsyncMock()
    return c


def msg(text: str, uid: int = 1):
    """Входящее сообщение."""
    m = MagicMock(text=text, caption=None)
    m.from_user = tg_user(uid)
    m.chat.id, m.message_id = 10, 5
    m.answer = AsyncMock(return_value=MagicMock(message_id=99))
    m.reply = AsyncMock(return_value=MagicMock(message_id=98))
    m.bot = AsyncMock()
    return m


def buttons(markup) -> list[str]:
    return [b.callback_data or b.url for row in markup.inline_keyboard for b in row]


class World:
    """Бот с настоящим диспетчером и роутерами; вместо Telegram — список того, что он отправил."""

    def __init__(self, sm, monkeypatch, settings):
        from types import SimpleNamespace as NS

        from aiogram import Bot, Dispatcher, Router
        from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
        from aiogram.methods import CreateInvoiceLink, SendInvoice, SendMessage

        from app.bot import admin, marketing, onboarding, premium
        from app.bot.middlewares import AccessMiddleware
        self.sm, self.sent, self.blocked, self.n, self.bad_token = sm, [], set(), 0, False
        self.bot = Bot("1:x")
        world = self

        async def call(bot, method, request_timeout=None):
            if isinstance(method, SendMessage) and method.chat_id in world.blocked:
                raise TelegramForbiddenError(method=method, message="bot can't initiate conversation with a user")
            if world.bad_token and getattr(method, "provider_token", None):
                raise TelegramBadRequest(method=method, message="Bad Request: PAYMENT_PROVIDER_INVALID")
            world.sent.append(method)
            if isinstance(method, CreateInvoiceLink):
                return "https://t.me/$inv"
            if isinstance(method, SendInvoice):
                return world.message(None, method.chat_id)
            if isinstance(method, SendMessage):
                return world.message(method.text, method.chat_id)
            return True
        monkeypatch.setattr(Bot, "__call__", call)
        monkeypatch.setattr(Bot, "me", AsyncMock(return_value=NS(username="seven_bot", first_name="7 идей")))
        self.dp = Dispatcher(settings=settings, sessionmaker=sm, arq=AsyncMock())
        for obs in (self.dp.message, self.dp.callback_query):
            obs.middleware(AccessMiddleware(settings))
        self.rest = []                       # что дошло до обычных обработчиков бота
        routers = (admin.router, marketing.router, premium.router, onboarding.router)
        for r in routers:
            r._parent_router = None
        last = Router()                      # как в боте: «любой текст» — последним
        last.message.register(self._rest)
        self.dp.include_routers(*routers, last)

    async def _rest(self, m):
        self.rest.append(m.text)

    def message(self, text, uid, **kw):
        from datetime import datetime, timezone

        from aiogram.types import Chat, Message, User as TgUser
        self.n += 1
        return Message(message_id=self.n, date=datetime.now(timezone.utc), chat=Chat(id=uid, type="private"),
                       from_user=TgUser(id=uid, is_bot=False, first_name=f"U{uid}", username=f"user{uid}"),
                       text=text, **kw)

    async def _feed(self, **kw):
        from aiogram.methods import EditMessageText, SendInvoice, SendMessage
        from aiogram.types import Update
        self.n += 1
        before = len(self.sent)
        await self.dp.feed_update(self.bot, Update(update_id=self.n, **kw))
        return [x for x in self.sent[before:] if isinstance(x, (SendMessage, EditMessageText, SendInvoice))]

    async def say(self, text, uid, **kw):
        return await self._feed(message=self.message(text, uid, **kw))

    async def press(self, data, uid, on=None):
        """Нажать кнопку под сообщением on (отправленным ранее ботом)."""
        from aiogram.types import CallbackQuery, User as TgUser
        text = plain(on.text) if on else "сообщение"
        return await self._feed(callback_query=CallbackQuery(
            id=str(self.n), chat_instance="x", data=data, message=self.message(text, uid),
            from_user=TgUser(id=uid, is_bot=False, first_name=f"U{uid}", username=f"user{uid}")))


def plain(t):
    import re
    from html import unescape
    return unescape(re.sub(r"<[^>]+>", "", t))


def button(method, label):
    return next(b for row in method.reply_markup.inline_keyboard for b in row if label in b.text)

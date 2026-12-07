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

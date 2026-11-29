from unittest.mock import AsyncMock, MagicMock

import pytest

from app import byo_prompt
from app import library as lib
from app.bot import handlers
from app.config import Settings
from app.db import repo
from app.db.models import Video
from app.db.session import init_db, make_engine, make_sessionmaker


def test_byo_caption_fits_and_has_prompt():
    h = byo_prompt.caption_html("Очень длинное название " * 10)
    assert byo_prompt.fits_caption(h)
    assert "<blockquote expandable><code>" in h and "Сделай подробный разбор" in h
    assert "Claude, ChatGPT" in h


@pytest.fixture
async def env():
    import json
    from tests.fixtures_summary import SUMMARY
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        await repo.upsert_user(s, MagicMock(id=1, username="u", first_name="U", language_code="ru"))
        for i in range(10):
            s.add(Video(id=f"v{i:010d}", title=f"Видео {i}", author="Канал",
                        summary=json.dumps(SUMMARY, ensure_ascii=False)))
        await s.flush()
        for i in range(10):
            await lib.add(s, 1, f"v{i:010d}")
        await s.commit()
    yield {"settings": Settings(bot_token="1:x", owner_ids=[1]), "sessionmaker": sm}
    await engine.dispose()


def cb(data):
    c = MagicMock()
    c.data = data
    c.from_user = MagicMock(id=1, username="u", first_name="U", language_code="ru")
    c.message.chat.id = 10
    c.message.text = "📚 Библиотека"
    c.message.answer = AsyncMock()
    c.message.edit_text = AsyncMock()
    c.message.edit_reply_markup = AsyncMock()
    c.answer = AsyncMock()
    c.bot = AsyncMock()
    return c


async def test_library_list_and_read(env):
    m = MagicMock(from_user=MagicMock(id=1, username="u", first_name="U", language_code="ru"), answer=AsyncMock())
    await handlers.library_cmd(m, env["sessionmaker"])
    text, kw = m.answer.await_args.args[0], m.answer.await_args.kwargs
    assert "непрочитанных 10 из 10" in text and "стр. 1/2" in text and "/o_10" in text  # новые сверху
    cbs = [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]
    assert all(len(x.encode()) <= 64 for x in cbs)

    await handlers.library_read_cb(cb("lr:10:u:0"), env["sessionmaker"])     # отметить прочитанным
    async with env["sessionmaker"]() as s:
        assert (await lib.get(s, 1, 10)).read_at is not None
        rows, total, unread, *_ = await lib.page(s, 1, True, 0)
        assert (total, unread) == (10, 9) and all(it.id != 10 for it, _ in rows)


async def test_read_button_under_summary(env):
    c = cb("rd:v0000000003:1")
    await handlers.read_toggle_cb(c, env["settings"], env["sessionmaker"])
    kbd = c.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard
    assert kbd[-1][0].callback_data == "rd:v0000000003:0"  # кнопка сменилась на «вернуть»
    async with env["sessionmaker"]() as s:
        assert (await lib.by_video(s, 1, "v0000000003")).read_at is not None


async def test_open_from_library_sends_cached_summary(env):
    c = cb("lo:4")
    await handlers.library_open_cb(c, env["settings"], env["sessionmaker"])
    a = c.bot.send_rich_message.await_args
    assert a.kwargs["rich_message"].blocks[1].text.startswith("Сон важнее")
    m = MagicMock(text="/o_999", from_user=MagicMock(id=1), answer=AsyncMock())
    await handlers.library_open_cmd(m, env["settings"], env["sessionmaker"])
    assert "Не нашёл" in m.answer.await_args.args[0]


async def test_multiple_links_partial_quota(env):
    st = Settings(bot_token="1:x", owner_ids=[], free_summaries=2)
    m = MagicMock(text=" ".join(f"https://youtu.be/{c * 11}" for c in "abcd"), caption=None)
    m.from_user = MagicMock(id=1, username="u", first_name="U", language_code="ru")
    m.chat.id, m.message_id = 10, 5
    m.answer = AsyncMock(return_value=MagicMock(message_id=7))
    arq = AsyncMock()
    await handlers.on_text(m, st, env["sessionmaker"], arq)
    assert arq.enqueue_job.await_count == 2
    assert "Беру в работу 2 видео" in m.answer.await_args_list[0].args[0] and "Ещё 2 не влезли" in m.answer.await_args_list[0].args[0]

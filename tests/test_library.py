from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import byo_prompt, render
from app import library as lib
from app.bot import handlers
from app.config import Settings
from app.db import repo
from app.db.models import Video
from app.db.session import init_db, make_engine, make_sessionmaker
from app.services.youtube import VideoMeta
from tests.helpers import buttons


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
            await lib.add(s, 1, f"v{i:010d}")       # так библиотека выглядела до версии 1.13 — без отметок
        await s.commit()
    async with sm() as s:
        assert await lib.backfill_marks(s) == 10    # разовый перенос: старые записи — конспекты
        assert await lib.backfill_marks(s) == 0     # второй раз — ничего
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


def _msg(text="/library"):
    m = MagicMock(text=text, caption=None, answer=AsyncMock(return_value=MagicMock(message_id=7)))
    m.from_user = MagicMock(id=1, username="u", first_name="U", language_code="ru")
    m.chat.id, m.message_id = 10, 5
    m.bot = AsyncMock()
    return m


async def test_library_history_icons_tags_and_filters(env):
    sm = env["sessionmaker"]
    async with sm() as s:
        await lib.mark(s, 1, "v0000000002", "download", "720p")      # скачал — поднялось наверх
        await lib.mark(s, 1, "v0000000002", "transcript")
        it = await lib.ensure(s, 1, "v0000000009")                    # без отметок (скачивание не удалось) — не видно
        s.add(Video(id="vnomarks001", title="Пусто"))
        await s.flush()
        await lib.ensure(s, 1, "vnomarks001")
        assert await lib.tag_for(s, 1, "v0000000002") == "#v003"      # номер — порядковый у человека
        assert it.id and await lib.tag_for(s, 1, "vnomarks001") == "#v011"
        await s.commit()
    m = _msg()
    await handlers.library_cmd(m, sm)
    text, kw = m.answer.await_args.args[0], m.answer.await_args.kwargs
    assert "Библиотека</b> · 10 видео" in text and "стр. 1/2" in text and "Пусто" not in text
    first = text.split("1️⃣", 1)[1].split("2️⃣")[0]
    assert "Видео 2" in first and "#v003" in first and "📝 конспект · 📄 текст · ⬇️ 720p" in first
    assert "<i>Автор разбирает исследования сна." in first            # описание — суть из конспекта
    cbs = [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]
    assert all(len(x.encode()) <= 64 for x in cbs) and "lib:d:0" in cbs and "отмет" not in text.lower()

    c = cb("lib:d:0")                                                  # фильтр «скачанные»
    await handlers.library_cb(c, sm)
    t = c.message.edit_text.await_args.args[0]
    assert "Видео 2" in t and "Видео 5" not in t and "⬇️ скачано" in t

    c = cb("lib:u:0")                                                  # старая кнопка «непрочитанные» — просто все
    await handlers.library_cb(c, sm)
    assert "10 видео" in c.message.edit_text.await_args.args[0]


async def test_library_read_watched_archive(env):
    """Свои отметки: 📖 прочитано и 👁 просмотрено убирают из «Новых», 🗄 архив — из всех списков, кроме «Архива».
    Если с видео снова что-то сделать — оно возвращается из архива."""
    sm = env["sessionmaker"]
    async with sm() as s:
        assert await lib.set_state(s, 1, "v0000000001", read=True)
        assert await lib.set_state(s, 1, "v0000000002", watched=True)
        assert await lib.set_state(s, 1, "v0000000003", archived=True, read=True)
        assert not await lib.set_state(s, 1, "nosuchvideo", archived=True)      # не в библиотеке — нечего отмечать
        await s.commit()
        rows, counts, *_ = await lib.page(s, 1, "a")
        assert counts == {"a": 9, "n": 7, "s": 9, "d": 0, "t": 0, "z": 1}
        rows, *_ = await lib.page(s, 1, "z")
        assert [it.video_id for it, *_ in rows] == ["v0000000003"]
        rows, *_ = await lib.page(s, 1, "n", size=20)
        assert {"v0000000001", "v0000000002", "v0000000003"}.isdisjoint(it.video_id for it, *_ in rows)
        st = await lib.states_for(s, 1, ["v0000000001", "v0000000002", "v0000000003", "v0000000004"])
        assert st["v0000000003"] == {"read": True, "watched": False, "archived": True}
        assert st["v0000000004"] == {"read": False, "watched": False, "archived": False}
        await lib.mark(s, 1, "v0000000003", "download", "720p")                # снова скачал — из архива вернулось
        await s.commit()
        assert (await lib.states_for(s, 1, ["v0000000003"]))["v0000000003"]["archived"] is False
        await lib.set_state(s, 1, "v0000000005", archived=True)
        await s.commit()
    m = _msg()
    await handlers.library_cmd(m, sm)
    text, kw = m.answer.await_args.args[0], m.answer.await_args.kwargs
    cbs = [b.callback_data for row in kw["reply_markup"].inline_keyboard for b in row]
    assert "9 видео" in text and "Видео 5" not in text and "lib:z:0" in cbs     # в чате архив — отдельной кнопкой
    c = cb("lib:z:0")
    await handlers.library_cb(c, sm)
    t = c.message.edit_text.await_args.args[0]
    assert "🗄 архив (1)" in t and "Видео 5" in t


async def test_library_search(env):
    async with env["sessionmaker"]() as s:
        (await s.get(Video, "v0000000004")).title = "Как устроена ПАМЯТЬ"
        await s.commit()
    m = _msg("/library память")
    await handlers.library_cmd(m, env["sessionmaker"], NS(args="память"))
    text = m.answer.await_args.args[0]
    assert "Поиск «память»" in text and "найдено: 1" in text and "ПАМЯТЬ" in text


async def test_card_from_library_and_old_buttons(env):
    c = cb("lo:4")
    await handlers.library_open_cb(c, env["settings"], env["sessionmaker"])
    text, kw = c.bot.send_message.await_args.args[1], c.bot.send_message.await_args.kwargs
    assert "Видео 3" in text and "#v004" in text and "Уже есть: 📝 конспект" in text
    cbs = buttons(kw["reply_markup"])
    assert cbs[:5] == ["s:v0000000003", "tr:v0000000003", "s3:v0000000003",            # владельцу — «Конспект ×3»
                       "dl:v0000000003:d:d", "pick:v0000000003"]
    assert kw["reply_markup"].inline_keyboard[0][0].text == "📝 Открыть конспект" and "lib:a:0" in cbs

    c = cb("s:v0000000003")                                            # конспект уже есть — открывается сразу
    arq = AsyncMock()
    await handlers.summary_cb(c, env["settings"], env["sessionmaker"], arq)
    assert arq.enqueue_job.await_count == 0
    blocks = c.bot.send_rich_message.await_args.kwargs["rich_message"].blocks
    assert blocks[1].text.startswith("Сон важнее") and any(render.is_tag_block(b) for b in blocks)

    c = cb("rd:v0000000003:1")                                         # «прочитано» под старым конспектом
    await handlers.read_toggle_cb(c, env["settings"], env["sessionmaker"])
    kbd = buttons(c.message.edit_reply_markup.await_args.kwargs["reply_markup"])
    assert not any(x.startswith("rd:") for x in kbd) and "tr:v0000000003" in kbd

    m = MagicMock(text="/o_999", from_user=MagicMock(id=1), answer=AsyncMock())
    await handlers.library_open_cmd(m, env["settings"], env["sessionmaker"])
    assert "Не нашёл" in m.answer.await_args.args[0]


async def test_link_shows_choice_instead_of_starting_summary(env, monkeypatch):
    monkeypatch.setattr(handlers, "fetch_meta", AsyncMock(side_effect=lambda vid, proxy=None: VideoMeta(vid, f"Ролик {vid[0]}", "Автор")))
    m = _msg(" ".join(f"https://youtu.be/{c * 11}" for c in "ab") + " https://youtu.be/v0000000001")
    arq = AsyncMock()
    await handlers.on_text(m, Settings(bot_token="1:x", owner_ids=[]), env["sessionmaker"], arq)
    jobs = arq.enqueue_job.await_args_list                             # ничего не запускаем без выбора —
    assert [j.args[0] for j in jobs] == ["card_sizes"] * 3                # только узнаём размер для кнопки
    assert jobs[0].kwargs == {"chat_id": 10, "message_id": 7, "user_id": 1, "video_id": "a" * 11, "from_library": False}
    cards = m.answer.await_args_list
    assert len(cards) == 3
    assert "Ролик a" in cards[0].args[0] and "<i>Автор</i>" in cards[0].args[0] and "Что сделать с видео?" in cards[0].args[0]
    assert buttons(cards[0].kwargs["reply_markup"]) == ["s:aaaaaaaaaaa", "tr:aaaaaaaaaaa", "dl:aaaaaaaaaaa:d:d",
                                                        "pick:aaaaaaaaaaa", "chx:aaaaaaaaaaa",
                                                        "fv:aaaaaaaaaaa"]       # «➕ Следить за каналом» — сразу
    texts = [b.text for row in cards[0].kwargs["reply_markup"].inline_keyboard for b in row]
    assert "📄 Текст видео" in texts and "📺 Ещё видео канала" in texts and not any("асшифров" in t for t in texts)
    assert "Видео 1" in cards[2].args[0] and "Уже есть: 📝 конспект" in cards[2].args[0] and "#v" in cards[2].args[0]
    async with env["sessionmaker"]() as s:
        assert (await lib.page(s, 1))[1]["a"] == 10                     # просто посмотреть — в историю не попадает

"""Ссылки, спрятанные в текст; ответ «что я умею»; мягкие подсказки о функциях, которыми человек не пользовался."""
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import MessageEntity

from app import tips
from app.bot import handlers
from app.config import Settings
from app.db.models import Channel, Job, UserChannel, UserProfile, WatchedPlaylist, utcnow
from tests.helpers import buttons, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


async def test_link_hidden_in_words_is_found(sm, monkeypatch):
    monkeypatch.setattr(handlers, "fetch_meta", AsyncMock(return_value=None))
    text = "Новый выпуск — смотрите на YouTube, там всё подробно."
    m = msg(text, uid=2)
    m.entities = [MessageEntity(type="text_link", offset=text.index("смотрите"), length=20,
                                url="https://youtu.be/dQw4w9WgXcQ")]
    m.caption_entities = None
    m.link_preview_options = None
    await handlers.on_text(m, ST, sm, AsyncMock())
    data = buttons(m.answer.await_args.kwargs["reply_markup"])
    assert "s:dQw4w9WgXcQ" in data                                       # карточка видео, а не «нужна ссылка»

    m = msg("пост без ссылок", uid=2)
    m.entities = m.caption_entities = None
    m.caption = None
    m.link_preview_options = MagicMock(url="https://vk.com/video-1_2")    # ссылка только в превью
    await handlers.on_text(m, ST, sm, AsyncMock())
    assert "VK Видео" in m.answer.await_args.args[0]


async def test_unknown_message_lists_everything_bot_can_do(sm):
    for text, head in (("привет", "Не нашёл в сообщении ссылку"), ("https://t.me/some_channel", "Эту ссылку я не узнаю")):
        m = msg(text, uid=2)
        m.entities = m.caption_entities = m.link_preview_options = None
        m.bot.me = AsyncMock(return_value=MagicMock(username="infobot", first_name="Инфобот"))
        await handlers.on_text(m, ST, sm, AsyncMock())
        out = m.answer.await_args.args[0]
        assert head in out and "TikTok" in out and "/playlists" in out and "/channels" in out
        assert "@infobot" in out and "переслать сюда пост" in out


def stats(**kw):
    base = {"done": 0, "summaries": 0, "downloads": 0, "other_sites": 0, "channels": 0, "playlists": 0, "google": False}
    return {**base, **kw}


def test_choose_the_most_useful_tip():
    yt = "dQw4w9WgXcQ"
    assert tips.choose("download", yt, stats(done=2, downloads=2), set(), False) == "summary"
    assert tips.choose("summary", yt, stats(done=2, summaries=2), set(), False) == "channel"
    assert tips.choose("summary", yt, stats(done=3, summaries=3, channels=1), set(), False) == "platforms"
    assert tips.choose("summary", yt, stats(done=4, channels=1, other_sites=1), set(), False) == "playlists"
    assert tips.choose("summary", yt, stats(done=7, channels=1, other_sites=1, playlists=1), set(), False) == "inline"
    assert tips.choose("summary", yt, stats(done=9, channels=1, other_sites=1, playlists=1), {"inline"}, True) == "youtube"
    assert tips.choose("download", ".rabcdefghi", stats(done=2, downloads=2), set(), False) is None   # не YouTube
    assert tips.choose("summary", yt, stats(done=1), set(), False) is None                            # рано


async def _done(sm, n, kind="youtube_video"):
    async with sm() as s:
        for i in range(n):
            s.add(Job(user_id=2, target=f"vid{i:08d}", kind=kind, status="done"))
        await s.commit()


async def test_tips_once_with_gap_and_not_for_owner(sm):
    await _done(sm, 2)
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username="infobot", first_name="Инфобот"))
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST}
    assert await tips.maybe_tip(ctx, 2, 10, "vid00000001", "download") == "summary"
    assert buttons(bot.send_message.await_args.kwargs["reply_markup"]) == ["s:vid00000001"]
    assert await tips.maybe_tip(ctx, 2, 10, "vid00000001", "download") is None          # чаще раза в 2 дня — нет
    async with sm() as s:
        prof = await s.get(UserProfile, 2)
        prof.tips = [t for t in prof.tips if not t.startswith("tiplast:")] + [f"tiplast:{int(time.time()) - 3 * 86400}"]
        await s.commit()
    assert await tips.maybe_tip(ctx, 2, 10, "vid00000001", "download") == "channel"      # следующая — уже другая
    assert buttons(bot.send_message.await_args.kwargs["reply_markup"]) == ["fv:vid00000001"]
    assert await tips.maybe_tip(ctx, 1, 10, "vid00000001", "download") is None          # владельцу — нет


async def test_playlists_tip_text_and_button(sm):
    await _done(sm, 4, "youtube_summary")
    async with sm() as s:
        s.add(Channel(id="UCxxxxxxxxxxxxxxxxxxxxxx", title="Канал"))
        await s.flush()
        s.add(UserChannel(user_id=2, channel_id="UCxxxxxxxxxxxxxxxxxxxxxx"))
        s.add(Job(user_id=2, target=".rabcdefghi:360:orig", kind="youtube_video", status="done"))
        await s.commit()
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username="infobot", first_name="Инфобот"))
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST}
    assert await tips.maybe_tip(ctx, 2, 10, "vid00000001", "summary") == "playlists"
    text = bot.send_message.await_args.args[1]
    assert "перед перелётом" in text and "два" in text
    assert buttons(bot.send_message.await_args.kwargs["reply_markup"]) == ["plv"]
    async with sm() as s:
        s.add(WatchedPlaylist(user_id=2, playlist_id="PLx0123456789abcdef", mode="both", next_check_at=utcnow()))
        await s.commit()

"""Плейлисты для автозагрузки: ссылка → режим → первая проверка → новые видео сами приходят в личку."""
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import limits, playlists as pl
from app.bot import handlers
from app.config import Settings
from app.db.models import Job, PlaylistItem, WatchedPlaylist, utcnow
from app.services.downloader import PlaylistGone
from tests.helpers import buttons, cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])
PID = "PLx0123456789abcdefABCDEF"
LINK = f"https://youtube.com/playlist?list={PID}&si=abc"


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


def test_links():
    assert pl.extract_playlist(f"вот {LINK}") == PID
    assert pl.extract_playlist(f"https://www.youtube.com/playlist?si=x&list={PID}") == PID
    assert pl.extract_playlist(f"https://youtu.be/dQw4w9WgXcQ?list={PID}") is None        # это ссылка на видео
    assert pl.extract_playlist("https://www.youtube.com/playlist?list=WL") == "WL"
    assert "личный" in pl.problem("WL") and "Микс" in pl.problem("RDdQw4w9WgXcQ") and pl.problem(PID) is None


async def test_link_offer_and_watch(sm):
    m = msg(LINK, uid=2)
    await handlers.on_text(m, ST, sm, AsyncMock())
    assert "Плейлист для автозагрузки" in m.answer.await_args.args[0]
    assert buttons(m.answer.await_args.kwargs["reply_markup"]) == [f"plw:s:{PID}", f"plw:d:{PID}", f"plw:b:{PID}"]
    m = msg("https://www.youtube.com/playlist?list=WL", uid=2)
    await handlers.on_text(m, ST, sm, AsyncMock())
    assert "личный" in m.answer.await_args.args[0]

    c = cb(f"plw:b:{PID}", uid=2)
    await handlers.playlist_watch_cb(c, ST, sm)
    assert "И то и другое" not in c.message.edit_text.await_args.args[0] and "конспекты и ⬇️ скачивание" in \
        c.message.edit_text.await_args.args[0]
    c = cb("plw:s:PLanother0123456789", uid=2)                       # бесплатно — один плейлист
    await handlers.playlist_watch_cb(c, ST, sm)
    assert "можно следить за 1 плейлистом" in c.message.answer.await_args.args[0]
    async with sm() as s:
        rows = (await s.execute(WatchedPlaylist.__table__.select())).all()
        assert [(r.user_id, r.playlist_id, r.mode) for r in rows] == [(2, PID, "both")]


class FakePlaylists:
    def __init__(self, ids):
        self.ids, self.calls = (None if ids is None else list(ids)), 0

    async def playlist(self, playlist_id, limit=500):
        self.calls += 1
        if self.ids is None:
            raise PlaylistGone("нет")
        return "Мой плейлист", list(self.ids)


def ctx_for(sm, ids, settings=ST):
    bot = AsyncMock()
    bot.send_message.return_value = MagicMock(message_id=7)
    return {"bot": bot, "sessionmaker": sm, "settings": settings, "downloader": FakePlaylists(ids),
            "redis": AsyncMock()}


def texts(ctx):
    return [c.args[1] for c in ctx["bot"].send_message.await_args_list]


async def test_first_check_then_new_videos_are_sent(sm):
    async with sm() as s:
        await pl.watch(s, ST, 2, PID, "both")
        await s.commit()
    ctx = ctx_for(sm, ["aaaaaaaaaaa", "bbbbbbbbbbb"])
    assert await pl.tick(ctx) == 1
    assert "Слежу за плейлистом «Мой плейлист»" in texts(ctx)[-1] and "Сейчас в нём 2 видео" in texts(ctx)[-1]
    ctx["redis"].enqueue_job.assert_not_awaited()                        # то, что уже было, не трогаем
    assert await pl.tick(ctx) == 0                                       # следующая проверка — через 15 минут
    async with sm() as s:
        wp = (await s.execute(WatchedPlaylist.__table__.select())).one()
        assert timedelta(minutes=14) < limits._aware(wp.next_check_at) - utcnow() <= timedelta(minutes=15)
        await s.execute(WatchedPlaylist.__table__.update().values(next_check_at=utcnow()))
        await s.commit()

    ctx["downloader"].ids.append("ccccccccccc")                         # добавил новое видео
    await pl.tick(ctx)
    jobs = [c.args[0] for c in ctx["redis"].enqueue_job.await_args_list]
    assert jobs == ["process_youtube", "download_video"]
    assert ctx["redis"].enqueue_job.await_args_list[0].kwargs["video_id"] == "ccccccccccc"
    assert any("Новое в плейлисте «Мой плейлист»" in t for t in texts(ctx))
    async with sm() as s:
        states = {r.video_id: r.state for r in (await s.execute(PlaylistItem.__table__.select())).all()}
        assert states == {"aaaaaaaaaaa": "seen", "bbbbbbbbbbb": "seen", "ccccccccccc": "done"}


async def test_limit_reached_videos_wait_with_one_notice(sm):
    async with sm() as s:
        for vid in ("x0000000001", "x0000000002"):                     # бесплатные конспекты кончились
            assert await limits.reserve(s, ST, 2, "summary", vid) is None
            s.add(Job(user_id=2, target=vid, status="done"))
        await pl.watch(s, ST, 2, PID, "summary")
        await s.commit()
    ctx = ctx_for(sm, ["aaaaaaaaaaa"])
    await pl.tick(ctx)                                                   # первая проверка
    ctx["downloader"].ids += ["ddddddddddd", "eeeeeeeeeee"]
    for _ in range(2):
        async with sm() as s:
            await s.execute(WatchedPlaylist.__table__.update().values(next_check_at=utcnow()))
            await s.commit()
        await pl.tick(ctx)
    ctx["redis"].enqueue_job.assert_not_awaited()
    notices = [t for t in texts(ctx) if "ждут 2 новых видео" in t]
    assert len(notices) == 1 and "лимит конспектов" in notices[0] and "Премиум" in notices[0]
    async with sm() as s:
        states = [r.state for r in (await s.execute(PlaylistItem.__table__.select())).all()]
        assert states.count("pending") == 2


async def test_gone_playlist_stops_watching(sm):
    async with sm() as s:
        await pl.watch(s, ST, 2, PID, "download")
        await s.commit()
    ctx = ctx_for(sm, None)
    await pl.tick(ctx)
    assert "удалили или закрыли" in texts(ctx)[-1]
    async with sm() as s:
        assert (await s.execute(WatchedPlaylist.__table__.select())).one().active is False


async def test_manage_screen(sm):
    async with sm() as s:
        await pl.watch(s, ST, 3, PID, "summary")
        await s.commit()
    m = msg("/playlists", uid=3)
    await handlers.playlists_cmd(m, ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert "проверяю…" in text and "📝 конспекты" in text
    labels = [b.text for row in kb.inline_keyboard for b in row]
    assert labels == ["1. ✅ 📝", "⬇️", "📝+⬇️", "✖️ Не следить"]
    wid = kb.inline_keyboard[0][0].callback_data.split(":")[1]
    c = cb(f"plm:{wid}:d", uid=3)
    await handlers.playlist_manage_cb(c, ST, sm)
    assert "скачивать" in c.answer.await_args.args[0]
    c = cb(f"plm:{wid}:s", uid=2)                                      # чужой — нельзя
    await handlers.playlist_manage_cb(c, ST, sm)
    assert c.answer.await_args.kwargs.get("show_alert")
    c = cb(f"plx:{wid}", uid=3)
    await handlers.playlist_manage_cb(c, ST, sm)
    assert "Создайте на YouTube плейлист" in c.message.edit_text.await_args.args[0]

"""Скачивание с RuTube, VK и Instagram: распознавание ссылок, карточка, скачивание по ссылке, ошибки площадок."""
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
import yt_dlp

from app.bot import handlers
from app.bot import keyboards as kb
from app.config import Settings
from app.db.models import ExtVideo, Job, VideoFile
from app.downloads import DlOption
from app.services import platforms
from app.services.downloader import (Blocked, DownloadedFile, DownloadError, ProbeResult, _user_error, format_selector,
                                     site_name)
from app.services.youtube import extract_video_ids
from app.worker import tasks
from tests.helpers import cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])
RT = "https://rutube.ru/video/0123456789abcdef0123456789abcdef/"


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def test_links_are_recognized_and_normalized():
    text = ("смотри https://rutube.ru/shorts/0123456789ABCDEF0123456789abcdef/ и vk.com/video-22822305_456239018 "
            "и https://vkvideo.ru/clip-1_2 и https://vk.com/videos-5?z=video-5_77%2Fpl_-5 "
            "и https://www.instagram.com/reel/DAbc123xyz/?igsh=1 и https://instagram.com/user.name/p/Cq9_-x1/ "
            "и ещё раз " + RT + " и https://youtu.be/dQw4w9WgXcQ")
    links = platforms.extract_links(text)
    assert [(x.platform, x.url) for x in links] == [
        ("rutube", RT),
        ("vk", "https://vk.com/video-22822305_456239018"),
        ("vk", "https://vk.com/video-1_2"),
        ("vk", "https://vk.com/video-5_77"),
        ("instagram", "https://www.instagram.com/p/DAbc123xyz/"),
        ("instagram", "https://www.instagram.com/p/Cq9_-x1/"),
    ]                                                                   # тот же RuTube дважды — одна ссылка
    private = platforms.extract_links("https://rutube.ru/video/private/0123456789abcdef0123456789abcdef/?p=Key_1")
    assert private[0].url == "https://rutube.ru/video/private/0123456789abcdef0123456789abcdef/?p=Key_1"
    assert platforms.extract_links("https://example.com/video/1 и просто текст") == []

    ids = [x.id for x in links]
    assert all(len(i) == 11 and i.startswith(".") for i in ids) and len(set(ids)) == len(ids)
    assert [i[1] for i in ids] == ["r", "v", "v", "v", "i", "i"]
    assert ids[0] == platforms.ext_id("rutube", "0123456789abcdef0123456789abcdef")    # номер не меняется
    assert extract_video_ids(" ".join(ids)) == []                      # с YouTube не путается
    assert [platforms.name_of(i) for i in (ids[0], ids[1], ids[4], "dQw4w9WgXcQ")] == [
        "RuTube", "VK Видео", "Instagram", "YouTube"]
    assert platforms.is_ext(ids[0]) and not platforms.is_ext("dQw4w9WgXcQ") and not platforms.is_ext(None)


def test_formats_and_errors_of_other_sites():
    assert format_selector("audio", "orig") == "ba[ext=m4a]/ba"                     # YouTube — как раньше
    assert format_selector("audio", "orig", any_site=True).endswith("/ba/b[height<=480]/w")
    assert format_selector("720", "orig", any_site=True).endswith("/b[height<=720]/b")
    assert [site_name(u) for u in (RT, "https://vk.com/video1_2", "https://www.instagram.com/p/x/", None)] == [
        "RuTube", "VK", "Instagram", "YouTube"]

    def err(msg, url):
        return _user_error(yt_dlp.utils.DownloadError(msg), url)
    ig = "https://www.instagram.com/p/abc/"
    assert isinstance(err("ERROR: [Instagram] abc: login required", ig), Blocked)
    assert "Instagram не отдал" in str(err("Requested content is not available, rate-limit reached", ig))
    assert "только после входа" in str(err("This video is only available for registered users", "https://vk.com/video1_2"))
    assert "закрыто автором" in str(err("This video is private", RT))
    assert "не найдено" in str(err("HTTP Error 404: Not Found", RT))
    assert "нет видео" in str(err("There is no video in this post", ig))
    assert str(err("something odd", RT)) == "Не удалось скачать видео с RuTube."
    assert "YouTube" in str(_user_error(yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")))


def test_card_buttons_fit_and_offer_audio():
    vid = platforms.ext_id("vk", "-22822305_456239018")
    board = kb.ext_card(vid, DlOption("720", size=30 * 2**20), [DlOption("audio", "orig", 10**6, True, True)])
    data = [b.callback_data for row in board.inline_keyboard for b in row]
    assert data == [f"dl:{vid}:d:d", f"dl:{vid}:audio:orig", f"dl:{vid}:audio:orig", f"pick:{vid}"]
    assert all(len(d.encode()) <= 64 for d in data)
    assert [b.callback_data for b in kb.ext_card(vid, DlOption("audio")).inline_keyboard[-1]] == [f"pick:{vid}"]


async def test_link_gets_a_download_card(sm, monkeypatch):
    arq = AsyncMock()
    m = msg(f"глянь {RT} и https://vk.com/video-1_2", uid=2)
    m.answer.return_value = MagicMock(message_id=99)
    await handlers.on_text(m, ST, sm, arq)
    cards = m.answer.await_args_list
    assert len(cards) == 2
    text, markup = cards[0].args[0], cards[0].kwargs["reply_markup"]
    rt_id = platforms.ext_id("rutube", "0123456789abcdef0123456789abcdef")
    assert "RuTube" in text and RT in text and "только для YouTube" in text
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert data == [f"dl:{rt_id}:d:d", f"dl:{rt_id}:audio:orig", f"pick:{rt_id}"]
    assert "VK Видео" in cards[1].args[0]
    assert [j.kwargs["video_id"] for j in arq.enqueue_job.await_args_list] == [rt_id, platforms.ext_id("vk", "-1_2")]
    async with sm() as s:
        assert (await s.get(ExtVideo, rt_id)).url == RT

    m = msg(f"https://youtu.be/dQw4w9WgXcQ {RT}", uid=2)                  # YouTube и RuTube в одном сообщении
    m.answer.return_value = MagicMock(message_id=100)
    monkeypatch.setattr(handlers, "fetch_meta", AsyncMock(return_value=None))
    await handlers.on_text(m, ST, sm, AsyncMock())
    assert len(m.answer.await_args_list) == 2 and "RuTube" in m.answer.await_args_list[1].args[0]

    c_arq = AsyncMock()                                                    # «Скачать» — та же очередь и лимиты
    c = cb(f"dl:{rt_id}:d:d", uid=2)
    await handlers.download_cb(c, ST, sm, c_arq)
    job = c_arq.enqueue_job.await_args
    assert job.args[0] == "download_video" and job.kwargs["video_id"] == rt_id and job.kwargs["quality"] == "360"


class SiteDownloader:
    def __init__(self, tmp):
        self.tmp, self.calls = tmp, []

    async def download(self, video_id, quality, audio, on_progress=None, url=None):
        self.calls.append(url)
        p = os.path.join(self.tmp, f"{video_id.lstrip('.')}-{quality}.mp4")
        open(p, "wb").write(b"x" * 1000)
        return DownloadedFile(p, False, "Ролик с RuTube", 30, 640, 360, 1000, author="Автор",
                              description="Описание ролика")

    async def probe(self, video_id, url=None):
        self.calls.append(url)
        return ProbeResult(video_id, "Настоящее название", 30, {"360": 5 * 2**20, "audio": 2**20}, author="Канал")


@pytest.fixture
async def wctx(sm, tmp_path):
    bot = AsyncMock()
    bot.send_video.return_value = MagicMock(video=MagicMock(file_id="EXT1"))
    bot.me.return_value = MagicMock(username="infobot", first_name="Инфобот")
    async with sm() as s:
        for _ in range(2):
            s.add(Job(user_id=2, target="x", kind="youtube_video"))
        await platforms.remember(s, platforms.extract_links(RT)[0])
        await s.commit()
    return {"bot": bot, "sessionmaker": sm, "settings": ST, "downloader": SiteDownloader(str(tmp_path)),
            "redis": AsyncMock(get=AsyncMock(return_value=None))}


async def test_download_by_link_with_own_caption_and_cache(wctx):
    vid = platforms.extract_links(RT)[0].id
    kw = dict(user_id=2, chat_id=10, video_id=vid, quality="360", audio="orig", status_message_id=5)
    await tasks.download_video(wctx, job_id=1, **kw)
    sent = wctx["bot"].send_video.await_args
    assert wctx["downloader"].calls == [RT]
    caption = sent.kwargs["caption"]
    assert f'href="{RT}"' in caption and "Ролик с RuTube" in caption and "Описание ролика" in caption
    assert "youtube.com" not in caption and "Конспект" not in caption and "#v" not in caption
    assert "Скачано с помощью бота" in caption
    assert sent.kwargs["reply_markup"] is None                         # без «Конспект» и «Ещё видео канала»
    async with wctx["sessionmaker"]() as s:
        assert (await s.get(ExtVideo, vid)).title == "Ролик с RuTube"
        assert (await s.get(Job, 1)).status == "done"
    await tasks.download_video(wctx, job_id=2, **kw)                   # второй раз — из кэша
    assert wctx["downloader"].calls == [RT] and wctx["bot"].send_video.await_args.args[1] == "EXT1"
    assert "Ролик с RuTube" in wctx["bot"].send_video.await_args.kwargs["caption"]


async def test_stale_link_and_site_errors(wctx):
    gone = platforms.ext_id("vk", "-9_9")
    await tasks.download_video(wctx, job_id=1, user_id=2, chat_id=10, video_id=gone, quality="360", audio="orig",
                               status_message_id=5)
    assert "Ссылка устарела" in wctx["bot"].edit_message_text.await_args.args[0]
    vid = platforms.extract_links(RT)[0].id
    wctx["downloader"].download = AsyncMock(side_effect=DownloadError("Видео закрыто автором — скачать нельзя."))
    await tasks.download_video(wctx, job_id=2, user_id=2, chat_id=10, video_id=vid, quality="360", audio="orig",
                               status_message_id=5)
    assert "закрыто автором" in wctx["bot"].edit_message_text.await_args.args[0]
    async with wctx["sessionmaker"]() as s:
        assert (await s.get(Job, 2)).status == "failed"
        assert (await s.execute(VideoFile.__table__.select())).first() is None


async def test_card_gets_title_and_size_in_background(wctx):
    vid = platforms.extract_links(RT)[0].id
    await tasks.card_sizes(wctx, chat_id=10, message_id=77, user_id=2, video_id=vid)
    a = wctx["bot"].edit_message_text.await_args
    assert "Настоящее название" in a.args[0] and "Канал" in a.args[0] and a.kwargs["message_id"] == 77
    texts = [b.text for row in a.kwargs["reply_markup"].inline_keyboard for b in row]
    assert texts[0] == "⬇️ Скачать 360p · ~5 МБ"
    wctx["downloader"].probe = AsyncMock(side_effect=Blocked("Instagram не отдал это видео"))
    await tasks.card_sizes(wctx, chat_id=10, message_id=78, user_id=2, video_id=vid)
    assert "Instagram не отдал" in wctx["bot"].send_message.await_args.args[1]
    wctx["bot"].edit_message_reply_markup.assert_awaited()             # кнопки скачивания убраны

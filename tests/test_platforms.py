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
    assert str(err("something odd", RT)) == "Не удалось скачать видео (RuTube). Попробуйте позже."
    tt = "https://www.tiktok.com/@/video/7301234567890123456"
    assert str(err("Your IP address is blocked from accessing this post", tt)).startswith("TikTok не отдал")
    assert "нет видео" in str(err("No video could be found in this tweet", "https://x.com/i/status/1790000000000000000"))
    assert "только после входа в аккаунт (Одноклассники)" in str(err("Login required", "https://ok.ru/video/123456"))
    assert "YouTube" in str(_user_error(yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")))


NEW = {   # ссылка, как её присылают → (площадка, ссылка для yt-dlp)
    "https://www.tiktok.com/@user.name/video/7301234567890123456?is_from_webapp=1":
        ("tiktok", "https://www.tiktok.com/@/video/7301234567890123456"),
    "https://m.tiktok.com/v/7301234567890123457.html": ("tiktok", "https://www.tiktok.com/@/video/7301234567890123457"),
    "https://vm.tiktok.com/ZMabcd123/": ("tiktok", "https://vm.tiktok.com/ZMabcd123/"),
    "vt.tiktok.com/ZSabcd124": ("tiktok", "https://vt.tiktok.com/ZSabcd124/"),
    "https://www.tiktok.com/t/ZTabcd125/": ("tiktok", "https://www.tiktok.com/t/ZTabcd125/"),
    "https://x.com/someone/status/1790000000000000000?s=46": ("x", "https://x.com/i/status/1790000000000000000"),
    "https://twitter.com/a_b/status/1790000000000000001/video/1": ("x", "https://x.com/i/status/1790000000000000001"),
    "https://mobile.twitter.com/i/web/status/1790000000000000002": ("x", "https://x.com/i/status/1790000000000000002"),
    "https://dzen.ru/video/watch/64F1C0A1B2C3D4E5F6A7B8C9": ("dzen", "https://dzen.ru/video/watch/64f1c0a1b2c3d4e5f6a7b8c9"),
    "https://dzen.ru/shorts/64f1c0a1b2c3d4e5f6a7b8ca": ("dzen", "https://dzen.ru/video/watch/64f1c0a1b2c3d4e5f6a7b8ca"),
    "https://m.ok.ru/video/1234567890123": ("ok", "https://ok.ru/video/1234567890123"),
    "https://ok.ru/live/1234567890124": ("ok", "https://ok.ru/video/1234567890124"),
    "https://likee.video/@user/video/7123456789012345678": ("likee", "https://likee.video/@user/video/7123456789012345678"),
    "https://l.likee.video/v/AbCdE": ("likee", "https://l.likee.video/v/AbCdE"),
    "https://ru.pinterest.com/pin/123456789012345678/": ("pinterest", "https://www.pinterest.com/pin/123456789012345678/"),
    "https://pin.it/AbCdEf123": ("pinterest", "https://pin.it/AbCdEf123"),
    "https://www.facebook.com/watch/?v=1234567890": ("facebook", "https://www.facebook.com/watch/?v=1234567890"),
    "https://web.facebook.com/reel/1234567891": ("facebook", "https://www.facebook.com/watch/?v=1234567891"),
    "https://www.facebook.com/some.page/videos/1234567892/": ("facebook", "https://www.facebook.com/watch/?v=1234567892"),
    "https://www.facebook.com/share/v/AbCdEf/": ("facebook", "https://www.facebook.com/share/v/AbCdEf/"),
    "https://fb.watch/abcDEF123/": ("facebook", "https://fb.watch/abcDEF123/"),
    "https://www.twitch.tv/streamer/clip/SomeClip-Slug_1": ("twitch", "https://clips.twitch.tv/SomeClip-Slug_1"),
    "https://clips.twitch.tv/OtherClip": ("twitch", "https://clips.twitch.tv/OtherClip"),
    "https://www.twitch.tv/videos/1234567890": ("twitch", "https://www.twitch.tv/videos/1234567890"),
}


def test_more_platforms_are_recognized():
    for raw, (platform, url) in NEW.items():
        links = platforms.extract_links(f"вот {raw} ок")
        assert [(x.platform, x.url) for x in links] == [(platform, url)], raw
        assert links[0].id[1] == platforms.LETTER[platform] and len(links[0].id) == 11
    ids = [x.id for x in platforms.extract_links(" ".join(NEW))]
    assert len(ids) == len(set(ids)) == len(NEW)                      # у каждого видео свой номер
    assert platforms.extract_links("https://box.com/user/status/1234567890") == []          # не x.com
    assert platforms.extract_links("https://www.tiktok.com/@user/photo/7301234567890123456") == []   # фото — не видео
    assert platforms.name_of(platforms.ext_id("x", "1")) == "X (Twitter)"


def test_ytdlp_understands_every_link_we_build():
    """Каждую ссылку, которую бот отдаёт yt-dlp, тот узнаёт по своим правилам (короткие — через переадресацию)."""
    from yt_dlp.extractor import gen_extractor_classes
    ies = [ie for ie in gen_extractor_classes() if ie.IE_NAME != "generic"]
    short = ("pin.it", "fb.watch", "l.likee.video", "facebook.com/share/")
    for _, url in [*NEW.values(), ("rutube", RT), ("vk", "https://vk.com/video-1_2"),
                   ("instagram", "https://www.instagram.com/p/DAbc123xyz/")]:
        if any(s in url for s in short):
            continue
        assert any(ie.suitable(url) for ie in ies), url


def test_card_buttons_fit_and_offer_audio():
    vid = platforms.ext_id("vk", "-22822305_456239018")
    board = kb.ext_card(vid, DlOption("720", size=30 * 2**20), [DlOption("audio", "orig", 10**6, True, True)])
    data = [b.callback_data for row in board.inline_keyboard for b in row]
    assert data == [f"s:{vid}", f"tr:{vid}",                       # конспект и текст — по речи
                    f"dl:{vid}:d:d", f"dl:{vid}:audio:orig", f"dl:{vid}:audio:orig", f"pick:{vid}"]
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
    assert "RuTube" in text and RT in text and "распознаю речь" in text
    data = [b.callback_data for row in markup.inline_keyboard for b in row]
    assert data == [f"s:{rt_id}", f"tr:{rt_id}", f"dl:{rt_id}:d:d", f"dl:{rt_id}:audio:orig", f"pick:{rt_id}"]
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
    cbs = [b.callback_data for row in sent.kwargs["reply_markup"].inline_keyboard for b in row]
    assert cbs == [f"s:{vid}"]                                         # конспект по речи; «Ещё видео канала» — нет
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
    assert texts == ["📝 Конспект", "📄 Текст видео", "360p · ~5 МБ", "🎧 Только звук · ~1 МБ"]  # и все качества
    wctx["downloader"].probe = AsyncMock(side_effect=Blocked("Instagram не отдал это видео"))
    await tasks.card_sizes(wctx, chat_id=10, message_id=78, user_id=2, video_id=vid)
    assert "Instagram не отдал" in wctx["bot"].send_message.await_args.args[1]
    wctx["bot"].edit_message_reply_markup.assert_awaited()             # кнопки скачивания убраны


VK_PAYLOAD = ["0", "<div></div>", {
    "mvData": {"title": "Тест VK", "duration": 10},
    "player": {"params": [{"url240": "https://vk.test/v240.mp4", "url480": "https://vk.test/v480.mp4", "duration": 10,
                           "subs": [{"lang": "ru", "title": None, "url": "https://vk.test/auto.vtt"},
                                    {"lang": "en", "title": "en.srt", "url": "https://vk.test/en.srt"}]}]}}]


def test_vk_video_with_untitled_subtitles_is_extracted(monkeypatch):
    """VK присылает автосубтитры без названия — yt-dlp падал «'NoneType' object has no attribute 'split'»."""
    import copy

    import yt_dlp
    from yt_dlp.extractor import vk

    import app.services.downloader  # noqa: F401 — заплатки применяются при загрузке модуля
    from app.services import ytdlp_fixes
    assert ytdlp_fixes.apply() == {"vk_subs": True}                          # повторно — без двойной обёртки
    assert getattr(vk.VKBaseIE._download_payload, "_infobot_fixed", False)
    monkeypatch.setattr(vk.VKBaseIE, "_infobot_orig_download_payload", lambda self, *a, **k: copy.deepcopy(VK_PAYLOAD))
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        info = ydl.extract_info("https://vk.com/video-1_2", download=False, process=False)
    assert info["title"] == "Тест VK" and len(info["formats"]) == 2
    assert info["subtitles"]["ru"][0]["ext"] == "vtt" and info["subtitles"]["en"][0]["ext"] == "srt"
    data = copy.deepcopy(VK_PAYLOAD)
    assert ytdlp_fixes.fix_vk_subs(data) == 1 and ytdlp_fixes.fix_vk_subs(data) == 0


def test_vk_access_key_is_kept():
    links = platforms.extract_links("https://vkvideo.ru/video-220754053_456242564?list=ln-AbC123xyz&t=1")
    assert links[0].url == "https://vk.com/video-220754053_456242564?list=ln-AbC123xyz"
    assert links[0].id == platforms.extract_links("https://vk.com/video-220754053_456242564")[0].id   # то же видео
    from yt_dlp.extractor import gen_extractor_classes
    assert any(ie.IE_NAME == "vk" and ie.suitable(links[0].url) for ie in gen_extractor_classes())


async def test_link_with_access_key_updates_known_video(sm):
    plain, keyed = (platforms.extract_links(u)[0] for u in (
        "https://vk.com/video-1_2", "https://vk.com/video-1_2?list=ln-Key1"))
    async with sm() as s:
        await platforms.remember(s, plain)
        row = await platforms.remember(s, keyed)
        assert row.url == "https://vk.com/video-1_2?list=ln-Key1"
        assert (await platforms.remember(s, plain)).url == "https://vk.com/video-1_2?list=ln-Key1"   # ключ не теряем


def test_alert_shows_where_it_failed():
    import sys

    from app.alerts import _where
    try:
        None.split()  # type: ignore[union-attr]
    except AttributeError:
        where = _where(sys.exc_info()[2])
    assert "tests/test_platforms.py:" in where and where.startswith("\n📍")



async def test_other_site_card_marks_premium_qualities(wctx):
    """Бесплатному в карточке сразу видны все качества; выше его потолка — 💎 и предложение Премиума."""
    from app.services.downloader import ProbeResult
    vid = platforms.extract_links(RT)[0].id
    sizes = {"360": 5 * 2**20, "720": 20 * 2**20, "1080": 40 * 2**20, "audio": 2**20}
    wctx["downloader"].probe = AsyncMock(return_value=ProbeResult(vid, "Ролик", 60, sizes))
    await tasks.card_sizes(wctx, chat_id=10, message_id=77, user_id=2, video_id=vid)
    kb = wctx["bot"].edit_message_text.await_args.kwargs["reply_markup"]
    by_text = {b.text: b.callback_data for row in kb.inline_keyboard for b in row}
    assert by_text == {"📝 Конспект": f"s:{vid}", "📄 Текст видео": f"tr:{vid}",
                       "360p · ~5 МБ": f"dl:{vid}:360:orig", "💎 720p": f"dl:{vid}:720:orig",
                       "💎 1080p": f"dl:{vid}:1080:orig", "🎧 Только звук · ~1 МБ": f"dl:{vid}:audio:orig"}
    c = cb(f"dl:{vid}:1080:orig", uid=2)
    arq = AsyncMock()
    await handlers.download_cb(c, ST, wctx["sessionmaker"], arq)
    arq.enqueue_job.assert_not_awaited()
    text = c.message.answer.await_args.args[0]
    assert "💎 На бесплатном тарифе видео скачивается в качестве до 360p" in text and "Премиум" in text


async def test_small_video_by_link_downloads_right_away(wctx, monkeypatch):
    """Рилс или мем из X до 10 МБ — бот сразу скачивает, без выбора качества (лимиты — как у кнопки «Скачать»)."""
    from app.bot import handlers as h
    from app.services.downloader import ProbeResult
    vid = platforms.extract_links(RT)[0].id
    enq = AsyncMock()
    monkeypatch.setattr(h, "_enqueue_download", enq)
    wctx["downloader"].probe = AsyncMock(return_value=ProbeResult(vid, "Мем", 20, {"360": 4 * 2**20}))
    await tasks.card_sizes(wctx, chat_id=10, message_id=77, user_id=2, video_id=vid, auto=True)
    assert enq.await_args.args[4:] == (vid, "d", "d") and enq.await_args.args[0].user.id == 2

    enq.reset_mock()                                                     # большой ролик — только карточка
    wctx["redis"].get = AsyncMock(return_value=None)
    big = platforms.extract_links("https://vk.com/video-1_2")[0]
    async with wctx["sessionmaker"]() as s:
        await platforms.remember(s, big)
        await s.commit()
    wctx["downloader"].probe = AsyncMock(return_value=ProbeResult(big.id, "Лекция", 3600, {"360": 300 * 2**20}))
    await tasks.card_sizes(wctx, chat_id=10, message_id=78, user_id=2, video_id=big.id, auto=True)
    enq.assert_not_awaited()

    from app import limits
    monkeypatch.setattr(limits, "available", AsyncMock(return_value=0))  # обычные скачивания закончились…
    other = platforms.extract_links("https://www.tiktok.com/@a/video/7234567890123456789")[0]
    async with wctx["sessionmaker"]() as s:
        await platforms.remember(s, other)
        await s.commit()
    wctx["downloader"].probe = AsyncMock(return_value=ProbeResult(other.id, "Мем", 15, {"360": 2**20}))
    await tasks.card_sizes(wctx, chat_id=10, message_id=79, user_id=2, video_id=other.id, auto=True)
    kw = enq.await_args.kwargs                                           # …но есть бесплатный резерв коротких
    assert kw["free_reason"] == limits.RESERVE and "бесплатно, осталось 2 из 3" in kw["note"]

    enq.reset_mock()                                                     # и резерв кончился — молча, карточка
    monkeypatch.setattr(limits, "reserve_used", AsyncMock(return_value=3))
    await tasks.card_sizes(wctx, chat_id=10, message_id=80, user_id=2, video_id=other.id, auto=True)
    enq.assert_not_awaited()


async def test_short_reserve_is_free_and_explained(wctx):
    """Короткий ролик из резерва: задача не тратит лимит скачиваний, резерв уменьшается, статус объясняет правило."""
    from app import limits, texts
    from app.services.downloader import ProbeResult
    wctx["redis"].zcard = AsyncMock(return_value=0)
    link = platforms.extract_links("https://www.tiktok.com/@a/video/7234567890123456700")[0]
    async with wctx["sessionmaker"]() as s:
        await platforms.remember(s, link)
        await s.commit()
    wctx["downloader"].probe = AsyncMock(return_value=ProbeResult(link.id, "Мем", 15, {"360": 2**20}))
    await tasks.card_sizes(wctx, chat_id=10, message_id=81, user_id=2, video_id=link.id, auto=True)
    status = wctx["bot"].send_message.await_args.args[1]
    assert "⚡ короткий ролик — бесплатно, осталось 2 из 3" in status
    assert wctx["redis"].enqueue_job.await_args.args[0] == "download_video"
    async with wctx["sessionmaker"]() as s:
        u = await limits.usage(s, ST, 2)
        assert u.used["download"] == 0 and u.short == (1, 3)              # лимит скачиваний не тронут
        line = texts.plan_status(u, None, "Europe/Moscow")
    assert "⚡ Короткие ролики скачиваются сразу: бесплатно ещё 2 из 3" in line


async def test_link_card_asks_for_auto_download(sm):
    arq = AsyncMock()
    m = msg(f"{RT} и https://youtube.com/shorts/abcdefghijk", uid=2)
    m.answer.return_value = MagicMock(message_id=99)
    from unittest.mock import patch
    with patch.object(handlers, "fetch_meta", AsyncMock(return_value=None)):
        await handlers.on_text(m, ST, sm, arq)
    calls = {c.kwargs["video_id"]: c.kwargs for c in arq.enqueue_job.await_args_list if c.args[0] == "card_sizes"}
    assert calls["abcdefghijk"]["auto"] is True                              # Shorts
    assert calls[platforms.extract_links(RT)[0].id]["auto"] is True         # другие площадки

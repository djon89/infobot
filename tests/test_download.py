import json
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.bot import keyboards as kb
from app.config import Settings
from app.db import repo
from app.db.models import Job, VideoFile
from app.db.session import init_db, make_engine, make_sessionmaker
from app.downloads import DlOption
from app.services.downloader import DownloadedFile, DownloadError, format_selector, summarize_formats
from app.worker import tasks

INFO = {
    "id": "dQw4w9WgXcQ", "title": "Тест", "duration": 600,
    "formats": [
        {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "language": "en",
         "format_note": "English original (default), medium", "filesize": 10_000_000},
        {"format_id": "140-1", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "language": "ru",
         "format_note": "Russian, medium", "filesize": 10_000_000},
        {"format_id": "136", "vcodec": "avc1.4d401f", "acodec": "none", "height": 720, "filesize": 80_000_000},
        {"format_id": "247", "vcodec": "vp9", "acodec": "none", "height": 720, "filesize": 60_000_000},
        {"format_id": "134", "vcodec": "avc1.4d401e", "acodec": "none", "height": 360, "tbr": 400},
        {"format_id": "401", "vcodec": "av01", "acodec": "none", "height": 2160, "filesize": 900_000_000},
    ],
}


def test_format_selector():
    s = format_selector("720", "ru")
    assert s.startswith("bv*[height<=720][vcodec^=avc1]+ba[language^=ru][ext=m4a]/")
    assert s.endswith("/b[height<=720]/b")
    assert format_selector("audio", "orig") == "ba[ext=m4a]/ba"
    assert format_selector("best", "orig").startswith("bv*+ba[ext=m4a]")


def test_summarize_formats():
    p = summarize_formats(INFO)
    assert [t.lang for t in p.audio_tracks] == ["en", "ru"] and p.audio_tracks[0].is_original
    assert p.sizes["720"] == 90_000_000          # avc1 видео + аудио
    assert p.sizes["360"] == 400 * 1000 / 8 * 600 + 10_000_000  # по битрейту
    assert p.sizes["1080"] == 90_000_000          # 1080 нет — лучшее ≤1080
    assert p.sizes["best"] == 910_000_000
    assert p.sizes["audio"] == 10_000_000


def test_callback_data_fits_64_bytes():
    vid = "dQw4w9WgXcQ"
    p = summarize_formats(INFO)
    extras = [DlOption("best", "en-US-very-long", 10**9, True, True), DlOption("audio", "orig", 10**6, True, True)]
    boards = [kb.video_actions(vid, DlOption("1080", "ru"), extras), kb.video_card(vid, DlOption("720"), extras, True, True),
              kb.summary_actions(vid, DlOption("720"), extras), kb.quality_picker(vid, p.sizes, 50 * 2**20),
              kb.audio_picker(vid, "1080", p.audio_tracks), kb.settings_kb("720", "orig")]
    for b in boards:
        for row in b.inline_keyboard:
            for btn in row:
                assert len(btn.callback_data.encode()) <= 64
    # варианты, которые Telegram не примет, вообще не показываются
    texts = [b.text for row in kb.quality_picker(vid, p.sizes, 50 * 2**20).inline_keyboard for b in row]
    assert not any("Максимум" in t for t in texts) and any("Только звук" in t for t in texts)


class FakeDownloader:
    def __init__(self, tmp):
        self.tmp, self.calls = tmp, 0

    async def download(self, video_id, quality, audio, on_progress=None):
        self.calls += 1
        p = os.path.join(self.tmp, f"{video_id}-{quality}.mp4")
        open(p, "wb").write(b"x" * 1000)
        return DownloadedFile(p, False, 'Видео: "тест"', 60, 1280, 720, 1000)


@pytest.fixture
async def ctx(tmp_path):
    from sqlalchemy import event
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    event.listen(engine.sync_engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
    await init_db(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        await repo.upsert_user(s, MagicMock(id=1, username="u", first_name="U", language_code="ru"))
        for _ in range(3):
            await repo.create_job(s, 1, "x", kind="youtube_video")
        await s.commit()
    bot = AsyncMock()
    bot.send_video.return_value = MagicMock(video=MagicMock(file_id="FILE123"))
    yield {"bot": bot, "sessionmaker": sm, "settings": Settings(bot_token="1:x"),
           "downloader": FakeDownloader(str(tmp_path)), "redis": AsyncMock(), "tmp": tmp_path}
    await engine.dispose()


async def test_download_flow_and_file_id_cache(ctx):
    kw = dict(user_id=1, chat_id=10, video_id="dQw4w9WgXcQ", quality="720", audio="orig", status_message_id=5)
    await tasks.download_video(ctx, job_id=1, **kw)
    sent = ctx["bot"].send_video.await_args
    assert os.path.basename(sent.args[1].path) == "Видео тест.mp4"   # человеческое имя
    assert sent.kwargs["supports_streaming"] and sent.kwargs["height"] == 720
    assert [b.callback_data for row in sent.kwargs["reply_markup"].inline_keyboard for b in row] == [
        "s:dQw4w9WgXcQ", "chx:dQw4w9WgXcQ"]                          # под видео: конспект и ещё видео канала
    assert os.listdir(ctx["tmp"]) == []                                # файл удалён после отправки
    # второй раз — по file_id, без скачивания
    await tasks.download_video(ctx, job_id=2, **kw)
    assert ctx["downloader"].calls == 1
    assert ctx["bot"].send_video.await_args.args[1] == "FILE123"
    async with ctx["sessionmaker"]() as s:
        assert (await s.get(Job, 2)).status == "done"


async def test_local_api_sends_by_path(ctx):
    ctx["settings"] = Settings(bot_token="1:x", telegram_api_url="http://telegram-bot-api:8081")
    await tasks.download_video(ctx, job_id=1, user_id=1, chat_id=10, video_id="abc", quality="720",
                               audio="orig", status_message_id=5)
    assert ctx["bot"].send_video.await_args.args[1].startswith("file:///")


async def test_download_error(ctx):
    ctx["downloader"].download = AsyncMock(side_effect=DownloadError("YouTube заблокировал скачивание с сервера. Нужен прокси."))
    await tasks.download_video(ctx, job_id=1, user_id=1, chat_id=10, video_id="abc", quality="720",
                               audio="orig", status_message_id=5)
    assert "Нужен прокси" in ctx["bot"].edit_message_text.await_args.args[0]
    async with ctx["sessionmaker"]() as s:
        assert (await s.get(Job, 1)).status == "failed"


async def test_probe_stores_and_shows_picker(ctx):
    ctx["downloader"].probe = AsyncMock(return_value=summarize_formats(INFO))
    await tasks.probe_video(ctx, chat_id=10, video_id="dQw4w9WgXcQ", status_message_id=5)
    key, raw = ctx["redis"].set.await_args.args
    assert key == "probe2:dQw4w9WgXcQ" and len(json.loads(raw)["audio_tracks"]) == 2
    assert ctx["bot"].edit_message_text.await_args.kwargs["reply_markup"] is not None


# ---------- больше 2 ГБ: Telegram не пускает — присылаем частями ----------

def test_limits_with_own_bot_api_server():
    local = Settings(bot_token="1:x", telegram_api_url="http://telegram-bot-api:8081")
    assert local.max_upload_bytes == 2000 * 2**20 and local.part_bytes == 1950 * 2**20
    assert local.max_download_bytes == 6 * 2**30 and local.file_limit_label == "2 ГБ"
    assert Settings(bot_token="1:x", telegram_api_url="http://x", max_video_gb=1).max_download_bytes == 2000 * 2**20
    plain = Settings(bot_token="1:x")
    assert plain.part_bytes == 45 * 2**20 and plain.file_limit_label == "50 МБ"


async def test_picker_explains_telegram_limit_and_offers_parts(ctx):
    from app.services.downloader import ProbeResult
    ctx["settings"] = Settings(bot_token="1:x", telegram_api_url="http://telegram-bot-api:8081")
    sizes = {"360": 1100 * 2**20, "480": 1700 * 2**20, "720": int(3.2 * 2**30), "1080": 7 * 2**30,
             "audio": 260 * 2**20}
    ctx["downloader"].probe = AsyncMock(return_value=ProbeResult("dQw4w9WgXcQ", "Фильм", 8000, sizes))
    await tasks.probe_video(ctx, chat_id=10, video_id="dQw4w9WgXcQ", status_message_id=5)
    a = ctx["bot"].edit_message_text.await_args
    assert "Telegram не принимает от ботов файлы больше 2 ГБ" in a.args[0] and "частями" in a.args[0]
    assert "Варианты больше 6.0 ГБ не показаны" in a.args[0]
    labels = [b.text for row in a.kwargs["reply_markup"].inline_keyboard for b in row]
    assert "✂️ 720p · ~3.2 ГБ" in labels and "480p · ~1.7 ГБ" in labels and not any("1080p" in x for x in labels)


def test_too_big_and_no_space_messages(tmp_path, monkeypatch):
    import shutil
    from app.services import downloader
    assert "больше 6.0 ГБ: такое большое видео бот не скачивает даже частями" in str(downloader.TooBig(7 * 2**30, 6 * 2**30))
    monkeypatch.setattr(shutil, "disk_usage", lambda p: MagicMock(free=10 * 2**20))
    with pytest.raises(DownloadError, match="не хватает места"):
        downloader.check_space(str(tmp_path), 100 * 2**20)
    downloader.check_space(str(tmp_path), 5 * 2**20)                       # места хватает — молчим


def test_parallel_downloads_share_disk_space(tmp_path, monkeypatch):
    """Несколько скачиваний сразу: каждое «обещает» себе место, и вместе они не переполнят диск."""
    import shutil
    from app.services import downloader
    monkeypatch.setattr(downloader, "_reserved", 0)
    monkeypatch.setattr(shutil, "disk_usage", lambda p: MagicMock(free=100 * 2**20))
    first = downloader.check_space(str(tmp_path), 60 * 2**20, reserve=True)
    assert first == 60 * 2**20 and downloader.reserved_space() == first
    with pytest.raises(DownloadError, match="не хватает места"):          # второму 60 МБ уже не хватает
        downloader.check_space(str(tmp_path), 60 * 2**20, reserve=True)
    downloader.check_space(str(tmp_path), 90 * 2**20, own=first)            # своё обещание себе не мешает
    downloader.release_space(first)
    assert downloader.reserved_space() == 0
    assert downloader.check_space(str(tmp_path), 60 * 2**20, reserve=True) == 60 * 2**20
    downloader.release_space(60 * 2**20)


async def test_download_task_releases_reserved_space(ctx, monkeypatch):
    from app.services import downloader
    monkeypatch.setattr(downloader, "_reserved", 0)

    class Reserving(FakeDownloader):
        async def download(self, video_id, quality, audio, on_progress=None):
            f = await super().download(video_id, quality, audio, on_progress)
            f.reserved = downloader.check_space(self.tmp, 1000, reserve=True)
            return f
    ctx["downloader"] = Reserving(str(ctx["tmp"]))
    await tasks.download_video(ctx, job_id=1, user_id=1, chat_id=10, video_id="dQw4w9WgXcQ", quality="720",
                               audio="orig", status_message_id=5)
    assert downloader.reserved_space() == 0
    ctx["bot"].send_video.side_effect = RuntimeError("telegram down")      # и при ошибке отправки — тоже
    await tasks.download_video(ctx, job_id=2, user_id=1, chat_id=10, video_id="otherVideo1", quality="720",
                               audio="orig", status_message_id=5)
    assert downloader.reserved_space() == 0


# ---------- большие видео: нарезка на части ----------

async def test_split_keeps_parts_under_limit(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("нет ffmpeg")
    from app.services.splitter import _duration, parts_needed, split_media
    src = tmp_path / "in.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "40", "-c:v", "libx264", "-g", "25",
                    "-b:v", "300k", "-c:a", "aac", "-b:a", "64k", str(src)], check=True)
    size = src.stat().st_size
    limit = size // 3
    parts = await split_media(str(src), str(tmp_path / "parts"), limit)
    assert len(parts) >= 3 and all(p.size <= limit for p in parts)
    assert abs(sum(p.duration for p in parts) - round(_duration(str(src)))) <= 2   # ничего не потеряно
    assert parts_needed(size, limit) >= 3 and src.exists()                            # исходник не тронут


class RealFileDownloader:
    """Отдаёт настоящий маленький ролик — чтобы проверить нарезку и отправку целиком."""

    def __init__(self, src):
        self.src, self.calls = src, 0

    async def download(self, video_id, quality, audio, on_progress=None):
        import shutil
        self.calls += 1
        p = os.path.join(os.path.dirname(self.src), f"{video_id}-{quality}.mp4")
        shutil.copy(self.src, p)
        return DownloadedFile(p, False, "Большое видео", 40, 320, 180, os.path.getsize(p), author="Канал",
                              description="Про нарезку видео.\nhttps://example.com", chapters=[[0, "Начало"], [25, "Финал"]])


async def test_big_video_is_sent_in_parts_and_cached(ctx, tmp_path, monkeypatch):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("нет ffmpeg")
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "40", "-c:v", "libx264", "-g", "25",
                    "-b:v", "300k", "-c:a", "aac", "-b:a", "64k", str(src)], check=True)
    size = src.stat().st_size
    monkeypatch.setattr(Settings, "max_upload_bytes", property(lambda self: size // 2))   # «лимит Telegram» меньше файла
    monkeypatch.setattr(Settings, "part_bytes", property(lambda self: size // 3))
    work = tmp_path / "work"
    work.mkdir()
    shutil.copy(src, work / "src.mp4")
    ctx["downloader"] = RealFileDownloader(str(work / "src.mp4"))
    n = {"i": 0}

    async def send_video(chat_id, media, **kw):
        n["i"] += 1
        return MagicMock(video=MagicMock(file_id=f"PART{n['i']}"))
    ctx["bot"].send_video.side_effect = send_video

    kw = dict(user_id=1, chat_id=10, video_id="bigvideo001", quality="720", audio="orig", status_message_id=5)
    await tasks.download_video(ctx, job_id=1, **kw)
    calls = ctx["bot"].send_video.await_args_list
    total = len(calls)
    assert total >= 3
    caps = [c.kwargs["caption"] for c in calls]
    assert all(f"часть {i} из {total}" in cap for i, cap in enumerate(caps, 1))
    assert "00:00 Начало" in caps[0] and "Про нарезку видео." in caps[0] and "example.com" not in caps[0]
    last = next(i for i, cap in enumerate(caps) if "Финал" in cap)               # глава «Финал» (0:25) —
    assert last > 0 and "00:25 Финал" not in caps[last]                          # со временем от начала своей части
    assert "Начало (продолжение)" in caps[-1] or "Финал" in caps[-1]
    assert os.path.basename(calls[0].args[1].path) == f"Большое видео — часть 1 из {total}.mp4"
    assert calls[0].kwargs["disable_notification"] is False and calls[1].kwargs["disable_notification"] is True
    assert all(c.kwargs["duration"] for c in calls[:-1])
    assert [p for p in os.listdir(work) if p != "src.mp4"] == []                 # временные файлы убраны
    async with ctx["sessionmaker"]() as s:
        vf = (await s.execute(VideoFile.__table__.select())).one()
        stored = json.loads(vf.file_id)
        assert [x[0] for x in stored] == [f"PART{i}" for i in range(1, total + 1)] and vf.size == size
        assert stored[0][1] == 0 and stored[1][1] == stored[0][2]                # начало каждой части запомнено
        assert (await s.get(Job, 1)).status == "done"

    await tasks.download_video(ctx, job_id=2, **kw)                             # второй раз — из кэша, все части
    assert ctx["downloader"].calls == 1
    again = ctx["bot"].send_video.await_args_list[total:]
    assert [c.args[1] for c in again] == [f"PART{i}" for i in range(1, total + 1)]
    assert [c.kwargs["caption"] for c in again] == caps                         # из кэша — те же подписи



def _yt_like_info():
    """Как у настоящего YouTube: у обычных (DASH) форматов точный размер, а рядом — потоковые (HLS)
    версии тех же разрешений без размера и с завышенным битрейтом. Раньше оценка брала их и ошибалась в разы."""
    dur = 3088  # 51:28
    f = []
    for fid, h, size in (("134", 360, 25_000_000), ("135", 480, 45_000_000), ("136", 720, 80_000_000),
                         ("137", 1080, 160_000_000)):
        f.append({"format_id": fid, "vcodec": "avc1.4d401f", "acodec": "none", "height": h, "ext": "mp4",
                  "filesize": size, "tbr": size * 8 / 1000 / dur, "protocol": "https", "url": "http://x"})
    for fid, h, tbr in (("230", 360, 600), ("231", 480, 900), ("232", 720, 1300), ("270", 1080, 2500)):
        f.append({"format_id": fid, "vcodec": "avc1.4d401f", "acodec": "none", "height": h, "ext": "mp4",
                  "tbr": tbr, "protocol": "m3u8_native", "url": "http://x"})
    f.append({"format_id": "313", "vcodec": "vp9", "acodec": "none", "height": 2160, "ext": "webm",
              "filesize": 6_700_000_000, "tbr": 17000, "protocol": "https", "url": "http://x"})
    f.append({"format_id": "140", "vcodec": "none", "acodec": "mp4a.40.2", "ext": "m4a", "filesize": 48_000_000,
              "tbr": 128, "protocol": "https", "url": "http://x", "language": "ru", "format_note": "medium"})
    return {"id": "dQw4w9WgXcQ", "title": "Т", "duration": dur, "formats": f}


def test_sizes_match_what_will_be_downloaded():
    import yt_dlp
    from app.services.downloader import selected_formats, selector_sizes
    info = _yt_like_info()
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        ydl.sort_formats(info)
        assert [f["format_id"] for f in selected_formats(ydl, info, "720")] == ["136", "140"]
        sizes = selector_sizes(ydl, info)
    assert sizes["720"] == 80_000_000 + 48_000_000          # ровно то, что скачается: 128 МБ, а не ~500
    assert sizes["360"] == 25_000_000 + 48_000_000
    assert sizes["audio"] == 48_000_000
    assert sizes["best"] == 6_700_000_000 + 48_000_000      # покажем, только если влезает в лимит
    kbd = kb.quality_picker("dQw4w9WgXcQ", sizes, 2000 * 2**20)
    labels = [b.text for row in kbd.inline_keyboard for b in row]
    assert labels[2].startswith("720p · ~122 МБ") and not any("Максимум" in t for t in labels)


def test_same_file_is_not_offered_twice():
    import yt_dlp
    from app.services.downloader import selector_sizes
    info = _yt_like_info()
    info["formats"] = [f for f in info["formats"] if (f.get("height") or 0) <= 480 or f["vcodec"] == "none"]
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        ydl.sort_formats(info)
        sizes = selector_sizes(ydl, info)
    assert set(sizes) == {"360", "480", "audio"}             # 720/1080/«Максимум» дали бы тот же 480p — не показываем



def test_progress_counts_video_and_audio_together():
    from app.services.downloader import OverallProgress
    seen = []
    p = OverallProgress(lambda done, total: seen.append((done, total)), expected=128)
    p({"status": "downloading", "filename": "v.mp4", "downloaded_bytes": 40, "total_bytes": 80})
    p({"status": "finished", "filename": "v.mp4", "downloaded_bytes": 80, "total_bytes": 80})
    p({"status": "downloading", "filename": "a.m4a", "downloaded_bytes": 24, "total_bytes": 48})
    assert seen == [(40, 128), (80, 128), (104, 128)]          # раньше было бы «24 из 48» — по одной звуковой дорожке
    OverallProgress(None)({"status": "downloading"})             # без получателя — тихо


# ---------- размер на кнопке, ⚡ готовые файлы, прогресс отправки ----------

class FakeRedis:
    def __init__(self):
        self.d = {}

    async def get(self, key):
        return self.d.get(key)

    async def set(self, key, value, ex=None):
        self.d[key] = value.encode() if isinstance(value, str) else value


async def test_download_button_shows_size_and_ready_files(ctx):
    from app import downloads, plans
    sm, st, vid = ctx["sessionmaker"], ctx["settings"], "dQw4w9WgXcQ"
    async with sm() as s:
        dl, extras = await downloads.options(s, st, 1, vid)
        assert (dl.quality, dl.size, dl.cached, extras) == ("360", None, False, [])   # бесплатный: 360p, размер неизвестен
        dl, _ = await downloads.options(s, st, 1, vid, {"360": 30 * 2**20, "720": 90 * 2**20})
        assert dl.label() == "360p · ~30 МБ" and dl.icon == "⬇️"
        for q, a, size in (("360", "orig", 28 * 2**20), ("1080", "orig", 200 * 2**20), ("audio", "orig", 5 * 2**20),
                           ("480", "ru", 50 * 2**20)):
            s.add(VideoFile(video_id=vid, quality=q, audio=a, is_audio=q == "audio", size=size, file_id="F"))
        await s.flush()
        dl, extras = await downloads.options(s, st, 1, vid, {"360": 30 * 2**20})
        assert dl.cached and dl.label() == "360p · 28 МБ" and dl.icon == "⚡"           # готовый файл — точный размер
        assert [o.label() for o in extras] == ["Только звук · 5 МБ"]                     # 1080p и 480p не по тарифу
        await plans.grant(s, 1, 30)
        dl, extras = await downloads.options(s, st, 1, vid)                              # Премиум: по умолчанию 720p
        assert (dl.quality, dl.cached) == ("720", False)
        assert [o.label() for o in extras] == ["1080p · 200 МБ", "480p · 50 МБ · Русская"]   # готовое в другом качестве
        markup = kb.video_card(vid, dl, extras)
        texts = [b.text for row in markup.inline_keyboard for b in row]
        assert "⬇️ Скачать 720p" in texts and "⚡ 1080p · 200 МБ — сразу" in texts
        assert [b.text for b in markup.inline_keyboard[1]] == ["⬇️ Скачать 720p"]   # на всю ширину — размер виден
        assert any(b.callback_data == f"dl:{vid}:480:ru" for row in markup.inline_keyboard for b in row)


async def test_card_sizes_probes_once_and_updates_buttons(ctx):
    ctx["redis"] = FakeRedis()
    ctx["downloader"].probe = AsyncMock(return_value=summarize_formats(INFO))
    kw = dict(chat_id=10, message_id=77, user_id=1, video_id="dQw4w9WgXcQ")
    await tasks.card_sizes(ctx, **kw)
    a = ctx["bot"].edit_message_reply_markup.await_args.kwargs
    assert a["message_id"] == 77
    texts = [b.text for row in a["reply_markup"].inline_keyboard for b in row]
    assert any(t.startswith("⬇️ Скачать 360p · ~") for t in texts)
    await tasks.card_sizes(ctx, **kw)                                  # второй раз — из Redis, без yt-dlp
    assert ctx["downloader"].probe.await_count == 1
    ctx["downloader"].probe = AsyncMock(side_effect=DownloadError("недоступно"))
    await tasks.card_sizes(ctx, **{**kw, "video_id": "x" * 11})          # не вышло — карточку не трогаем
    assert ctx["bot"].edit_message_reply_markup.await_count == 2


async def test_upload_progress_real_and_estimated(ctx, monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(tasks, "PROGRESS_EVERY", 0.01)
    big = 30 * 2**20

    class BigDownloader(FakeDownloader):
        async def download(self, video_id, quality, audio, on_progress=None):
            p = os.path.join(self.tmp, f"{video_id}.mp4")
            with open(p, "wb") as fh:
                fh.truncate(big)
            return DownloadedFile(p, False, "Большое", 60, 1280, 720, big)

    async def slow_upload(chat_id, media, **kw):                       # «сеть»: читаем файл кусками с паузами
        async for _ in media.read(ctx["bot"]):
            await asyncio.sleep(0.002)
        return MagicMock(video=MagicMock(file_id="F"))
    ctx["downloader"] = BigDownloader(str(tmp_path))
    ctx["bot"].send_video.side_effect = slow_upload
    monkeypatch.setattr(Settings, "max_upload_bytes", property(lambda self: 2 * big))
    await tasks.download_video(ctx, job_id=1, user_id=1, chat_id=10, video_id="dQw4w9WgXcQ", quality="360",
                               audio="orig", status_message_id=5)
    shown = [c.args[0] for c in ctx["bot"].edit_message_text.await_args_list if c.args[0].startswith("⬆️")]
    assert shown[0].startswith("⬆️ Отправляю в Telegram · 30 МБ\n▱▱▱▱▱▱▱▱▱▱ 0%")
    assert any("%" in t and "▰" in t and " из 30 МБ" in t and "~" not in t.split("·")[1] for t in shown[1:])

    # свой сервер Bot API: сколько ушло, не видно — оценка по скорости прошлых отправок
    ctx["redis"] = FakeRedis()
    ctx["redis"].d[tasks.UPLOAD_SPEED_KEY] = str(big * 4).encode()     # ~0,25 с на файл
    ctx["settings"] = Settings(bot_token="1:x", telegram_api_url="http://telegram-bot-api:8081")
    ctx["bot"].edit_message_text.reset_mock()

    async def local_upload(chat_id, media, **kw):
        await asyncio.sleep(0.15)
        return MagicMock(video=MagicMock(file_id="F2"))
    ctx["bot"].send_video.side_effect = local_upload
    await tasks.download_video(ctx, job_id=2, user_id=1, chat_id=10, video_id="dQw4w9WgXcQ", quality="720",
                               audio="orig", status_message_id=5)
    shown = [c.args[0] for c in ctx["bot"].edit_message_text.await_args_list if c.args[0].startswith("⬆️")]
    assert any("▰" in t and "% · осталось ~" in t.split("\n")[1] and "~" in t for t in shown)
    assert float(ctx["redis"].d[tasks.UPLOAD_SPEED_KEY]) == big * 4     # меньше секунды — слишком мало, чтобы учиться

    import time
    up = tasks.UploadProgress({**ctx, "redis": FakeRedis()}, 10, 5, big, estimate=True)
    up.started = time.monotonic() - 10                                 # 30 МБ за 10 с — запомним ~3 МБ/с
    up._task = asyncio.create_task(asyncio.sleep(0))
    await up.__aexit__(None, None, None)
    assert abs(float(up.ctx["redis"].d[tasks.UPLOAD_SPEED_KEY]) - big / 10) < big / 100


def test_progress_bar():
    assert tasks.progress_bar(0) == "▱" * 10 and tasks.progress_bar(0.5) == "▰" * 5 + "▱" * 5
    assert tasks.progress_bar(1.3) == "▰" * 10 and tasks._eta(75) == "1 мин 15 с" and tasks._eta(30) == "30 с"


async def test_parts_go_by_path_with_own_bot_api_server(ctx, tmp_path, monkeypatch):
    """Со своим сервером Bot API части (до 2 ГБ каждая) отдаются по пути на диске, как и целое видео."""
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("нет ffmpeg")
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440", "-t", "20", "-c:v", "libx264", "-g", "25",
                    "-b:v", "300k", "-c:a", "aac", "-b:a", "64k", str(src)], check=True)
    size = src.stat().st_size
    ctx["settings"] = Settings(bot_token="1:x", telegram_api_url="http://telegram-bot-api:8081")
    monkeypatch.setattr(Settings, "max_upload_bytes", property(lambda self: size // 2))
    monkeypatch.setattr(Settings, "part_bytes", property(lambda self: size // 2 - 1000))
    work = tmp_path / "work"
    work.mkdir()
    shutil.copy(src, work / "src.mp4")
    ctx["downloader"] = RealFileDownloader(str(work / "src.mp4"))
    seen = []

    async def send_video(chat_id, media, **kw):
        seen.append(media)
        return MagicMock(video=MagicMock(file_id=f"P{len(seen)}"))
    ctx["bot"].send_video.side_effect = send_video
    await tasks.download_video(ctx, job_id=1, user_id=1, chat_id=10, video_id="bigvideo002", quality="720",
                               audio="orig", status_message_id=5)
    assert len(seen) >= 2 and all(isinstance(m, str) and m.startswith("file:///") for m in seen)
    statuses = [c.args[0] for c in ctx["bot"].edit_message_text.await_args_list]
    assert any("Telegram принимает от ботов файлы до 2 ГБ — это его ограничение" in s for s in statuses)


# ---------- оценка размера: у HLS только пиковая скорость — поправляем и учимся на настоящих файлах ----------

HLS = {"id": "hlsvideo001", "title": "HLS", "duration": 8000, "formats": [
    {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "filesize": 130_000_000, "protocol": "https"},
    {"format_id": "230", "vcodec": "avc1.4d401e", "acodec": "none", "height": 360, "tbr": 900, "ext": "mp4",
     "protocol": "m3u8_native"},
    {"format_id": "231", "vcodec": "avc1.4d401e", "acodec": "none", "height": 480, "tbr": 1600, "ext": "mp4",
     "protocol": "m3u8_native"},
]}   # как у yt-dlp после разбора: от худшего к лучшему


def test_hls_estimate_is_corrected():
    import yt_dlp
    from app.services.downloader import approx_kind, estimate, selector_sizes
    fmts = HLS["formats"]
    assert [approx_kind(f) for f in fmts] == [None, "hls", "hls"]
    peak = 1600 * 1000 / 8 * 8000                                              # 1.6 ГБ «по пиковой скорости»
    fmts = [fmts[0], fmts[2]]
    assert estimate(fmts[:2], 8000) == (int(130_000_000 + peak * 0.5), 130_000_000, {"hls": int(peak)})
    assert estimate(fmts[:2], 8000, {"hls": 0.3})[0] == int(130_000_000 + peak * 0.3)
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        sizes = selector_sizes(ydl, HLS, ratios={"hls": 0.3})
    assert sizes["480"] == int(130_000_000 + peak * 0.3) and sizes["audio"] == 130_000_000


async def test_size_ratio_is_learned_from_real_files(tmp_path):
    from app import downloads
    from app.services.downloader import Downloader
    redis = FakeRedis()
    f = DownloadedFile("x", False, "t", 8000, 854, 480, 600_000_000, est_exact=100_000_000,
                       est_approx={"hls": 1_600_000_000})
    assert await downloads.learn_size(redis, "YouTube", f) == 0.312          # (600 − 100) / 1600
    f.size = 900_000_000
    assert await downloads.learn_size(redis, "YouTube", f) == round(0.312 * 0.6 + 0.5 * 0.4, 3)
    assert await downloads.size_ratios(redis) == {"YouTube": {"hls": 0.387}}
    f.is_audio = True                                                            # звук перекодируется — не учимся
    assert await downloads.learn_size(redis, "YouTube", f) is None
    f.is_audio, f.est_approx = False, {"hls": 1, "approx": 1}                    # не понять, что поправлять
    assert await downloads.learn_size(redis, "YouTube", f) is None
    assert await downloads.size_ratios(None) == {} and await downloads.size_ratios(AsyncMock()) == {}
    d = Downloader(str(tmp_path), 10**9)
    d.size_ratios = await downloads.size_ratios(redis)
    assert d._ratios(None) == {"hls": 0.387} and d._ratios("https://rutube.ru/video/x/") == {}


async def test_download_teaches_estimate(ctx):
    ctx["redis"] = FakeRedis()

    class Est(FakeDownloader):
        async def download(self, video_id, quality, audio, on_progress=None):
            f = await super().download(video_id, quality, audio, on_progress)
            f.size, f.est_exact, f.est_approx = 500, 100, {"hls": 1000}
            return f
    ctx["downloader"] = Est(str(ctx["tmp"]))
    await tasks.download_video(ctx, job_id=1, user_id=1, chat_id=10, video_id="dQw4w9WgXcQ", quality="480",
                               audio="orig", status_message_id=5)
    assert json.loads(ctx["redis"].d["stat:size_ratios"]) == {"YouTube": {"hls": 0.4}}
    assert ctx["downloader"].size_ratios == {}                                  # загружено до скачивания
    await tasks.download_video(ctx, job_id=2, user_id=1, chat_id=10, video_id="other000001", quality="480",
                               audio="orig", status_message_id=5)
    assert ctx["downloader"].size_ratios == {"YouTube": {"hls": 0.4}}           # следующая оценка — уже с поправкой


# ---------- нарезка по весу, а не по времени: наименьшее число частей ----------

def test_plan_cuts_fewest_and_even_parts():
    from app.services.splitter import plan_cuts
    keys = [float(s) for s in range(0, 20)]                                   # ключевой кадр каждую секунду
    heavy = [(s + 0.5, 100) for s in range(10)] + [(s + 0.5, 5) for s in range(10, 20)]   # тяжёлая первая половина
    total = sum(x for _, x in heavy)                                          # 1050
    cuts = plan_cuts(keys, heavy, int(total * 0.55))
    assert len(cuts) == 1 and 4 <= cuts[0] <= 6                              # 2 части, поровну по весу
    assert len(plan_cuts(keys, heavy, int(total * 0.4))) == 2                 # 3 части
    assert plan_cuts([0.0, 10.0], [(1, 600), (11, 600)], 500) is None         # между ключевыми кадрами больше лимита


async def test_uneven_video_is_cut_into_fewest_parts(tmp_path):
    import shutil
    import subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("нет ffmpeg")
    from app.services.splitter import split_media
    src = tmp_path / "uneven.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "nullsrc=s=320x180:r=25:d=10,geq=random(1)*255:128:128",
                    "-f", "lavfi", "-i", "color=c=gray:s=320x180:r=25:d=10", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a", "-c:v", "libx264",
                    "-g", "25", "-b:v", "2M", "-maxrate", "4M", "-bufsize", "4M", "-c:a", "aac", "-b:a", "64k", str(src)],
                   check=True)
    size = src.stat().st_size
    parts = await split_media(str(src), str(tmp_path / "parts"), int(size * 0.55))
    assert len(parts) == 2 and all(p.size <= size * 0.55 for p in parts)      # раньше по времени выходило 5
    assert abs(parts[0].size - parts[1].size) < size * 0.15                   # примерно поровну
    assert abs(sum(p.duration for p in parts) - 20) <= 1                      # ничего не потеряно


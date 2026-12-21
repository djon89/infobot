"""Распознавание речи: звук → куски по 10 минут → текст с таймкодами; конспекты и текст для видео без субтитров,
других площадок и файлов, присланных боту."""
import base64
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app import llm_usage, render, speech
from app.bot import files, handlers
from app.bot import keyboards as kb
from app.config import Settings
from app.db import repo
from app.db.models import ExtVideo, Job, LlmUsage, Video
from app.services import platforms, stt
from app.services.downloader import DownloadedFile
from app.services.transcript.base import NoTranscript, Segment
from app.services.youtube import VideoMeta
from app.worker import tasks
from tests.helpers import FakeRouter, make_db
from tests.test_worker import FakeLLM

FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not FFMPEG, reason="нужен ffmpeg")
ST = Settings(bot_token="1:x", owner_ids=[1], openrouter_api_key="or-key")


# ---------- движок ----------

def test_parse_lines():
    text = ("[00:00] Привет всем.\n[00:07] Сегодня о сне.\nпродолжение фразы без времени\n"
            "[1:02:03] Час спустя.\n[99:00] Время за пределами куска.\n\n[00:10] (нет речи)")
    segs = stt.parse_lines(text, offset=600, limit=600)
    assert [(s.start, s.text) for s in segs] == [
        (600, "Привет всем."), (607, "Сегодня о сне. продолжение фразы без времени"),
        (600 + 599, "Час спустя."), (600 + 599, "Время за пределами куска.")]   # дальше конца куска — прижали
    assert stt.parse_lines("[00:00] (нет речи)", 0) == []
    assert stt.language_of("Привет, как дела") == "ru" and stt.language_of("hello there") == "en"


class FakeEngine:
    name = "fake"

    def __init__(self, fail_once: bool = False):
        self.calls, self.fail_once = [], fail_once

    async def chunk(self, path, offset, length):
        self.calls.append((offset, length))
        llm_usage.report("google/fake-flash", 100, 10, cost_usd=0.001, provider="openrouter")
        if self.fail_once:
            self.fail_once = False
            raise stt.SttError("сбой")
        return [Segment(offset + 1, f"кусок с {int(offset)}")]


async def test_transcribe_merges_chunks_with_offsets(tmp_path):
    parts = [str(tmp_path / f"p{i}.mp3") for i in range(3)]
    audio = stt.Audio(str(tmp_path), parts, 1500)
    seen = []

    async def progress(done, total):
        seen.append((done, total))
    eng = FakeEngine(fail_once=True)                     # случайный сбой — один повтор
    t = await stt.transcribe(eng, audio, ".tabcdefghi", progress)
    assert [s.start for s in t.segments] == [1, 601, 1201] and t.source == "stt:fake" and t.is_generated
    assert sorted(eng.calls)[-1] == (1200, 300) and seen[-1] == (3, 3) and t.language == "ru"

    class Silent(FakeEngine):
        async def chunk(self, path, offset, length):
            return []
    with pytest.raises(stt.SttError, match="не нашлось речи"):
        await stt.transcribe(Silent(), audio, "x")


async def test_openrouter_engine_sends_audio_and_counts_cost(tmp_path):
    p = tmp_path / "part.mp3"
    p.write_bytes(b"ID3fake-mp3")
    sent = {}

    def handler(request: httpx.Request):
        sent.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "[00:03] Раз.\n[00:09] Два."}}],
                                         "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "cost": 0.002}})
    eng = stt.OpenRouterStt("k", "google/gemini-x-flash", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with llm_usage.collect() as bucket:
        segs = await eng.chunk(str(p), 600, 600)
    assert [(s.start, s.text) for s in segs] == [(603, "Раз."), (609, "Два.")]
    audio_part = sent["messages"][0]["content"][1]
    assert audio_part["type"] == "input_audio" and audio_part["input_audio"]["format"] == "mp3"
    assert base64.b64decode(audio_part["input_audio"]["data"]) == b"ID3fake-mp3"
    assert bucket[0]["cost_usd"] == 0.002 and bucket[0]["model"] == "google/gemini-x-flash"

    eng = stt.OpenRouterStt("k", "m", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(402, json={"error": {"message": "Insufficient credits"}}))))
    with pytest.raises(stt.SttError, match="закончились деньги"):
        await eng.chunk(str(p), 0, 60)


async def test_whisper_engine(tmp_path):
    p = tmp_path / "part.mp3"
    p.write_bytes(b"x")

    def handler(request: httpx.Request):
        assert request.url.path.endswith("/audio/transcriptions") and b"whisper-large-v3-turbo" in request.content
        return httpx.Response(200, json={"text": "a b", "segments": [{"start": 1.5, "text": " a"}, {"start": 4, "text": "b"}]})
    eng = stt.WhisperStt("k", "https://api.groq.com/openai/v1", "whisper-large-v3-turbo", 0.04,
                         httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with llm_usage.collect() as bucket:
        segs = await eng.chunk(str(p), 600, 600)
    assert [(s.start, s.text) for s in segs] == [(601.5, "a"), (604, "b")]
    assert abs(bucket[0]["cost_usd"] - 0.04 / 6) < 1e-9


async def test_engine_choice(monkeypatch):
    from app.services.llm import catalog

    def m(id_, created, inputs=("text", "audio")):
        return catalog.ORModel(id_, id_, created, 10**6, 1e-7, 1e-6, frozenset(), frozenset({"text"}), frozenset(inputs))
    models = [m("google/gemini-2.5-flash", 1), m("google/gemini-3-flash", 5), m("google/gemini-3-flash-lite", 9),
              m("google/gemini-3-pro", 9), m("google/gemini-4-flash-image", 10), m("google/gemma-flash", 11, ("text",))]
    assert stt.pick_model(models) == "google/gemini-3-flash"
    assert stt.pick_model([]) == stt.DEFAULT_MODEL
    monkeypatch.setattr(catalog, "fetch", AsyncMock(return_value=models))
    eng = await stt.engine_for(ST)
    assert isinstance(eng, stt.OpenRouterStt) and eng.model == "google/gemini-3-flash"
    eng = await stt.engine_for(ST, SimpleNamespace(stt_model="google/gemini-2.5-flash-lite"))
    assert eng.model == "google/gemini-2.5-flash-lite"                         # владелец задал модель в /set
    w = await stt.engine_for(Settings(bot_token="1:x", openrouter_api_key="k", whisper_api_key="g"))
    assert isinstance(w, stt.WhisperStt)                                        # ключ Whisper — главнее
    assert await stt.engine_for(Settings(bot_token="1:x")) is None


@needs_ffmpeg
async def test_prepare_cuts_audio_into_ten_minute_parts(tmp_path):
    src = tmp_path / "v.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=1300",
                    "-c:a", "aac", str(src)], check=True)
    audio = await stt.prepare(str(src))
    try:
        assert len(audio.parts) == 3 and round(audio.duration) == 1300
        assert [round(await stt.duration_of(p)) for p in audio.parts] == [600, 600, 100]
    finally:
        audio.cleanup()


# ---------- конспекты и текст по речи ----------

@pytest.fixture
async def wctx(monkeypatch, tmp_path):
    engine, sm = await make_db(users=(1, 2))
    monkeypatch.setattr(tasks, "fetch_meta", AsyncMock(return_value=VideoMeta("dQw4w9WgXcQ", "Без субтитров", "Канал")))
    fake = FakeEngine()
    monkeypatch.setattr(stt, "engine_for", AsyncMock(return_value=fake))
    monkeypatch.setattr(stt, "prepare", AsyncMock(return_value=stt.Audio(str(tmp_path / "a"), ["p0", "p1"], 900)))
    src = tmp_path / "audio.m4a"
    src.write_bytes(b"x")
    downloader = MagicMock()
    downloader.probe = AsyncMock(return_value=SimpleNamespace(duration=900))
    downloader.download = AsyncMock(return_value=DownloadedFile(str(src), True, "Ролик из TikTok", 900, None, None, 1,
                                                                author="@автор"))
    transcripts = MagicMock()
    transcripts.get = AsyncMock(side_effect=NoTranscript("У этого видео нет субтитров."))
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    ctx = {"bot": AsyncMock(), "sessionmaker": sm, "settings": ST, "llm": FakeRouter(FakeLLM()),
           "transcripts": transcripts, "downloader": downloader, "redis": redis, "_stt": fake}
    yield ctx
    await engine.dispose()


async def test_youtube_without_subtitles_gets_summary_by_speech(wctx):
    async with wctx["sessionmaker"]() as s:
        await repo.create_job(s, 2, "dQw4w9WgXcQ")
        await s.commit()
    await tasks.process_youtube(wctx, job_id=1, user_id=2, chat_id=20, video_id="dQw4w9WgXcQ", status_message_id=5)
    bot = wctx["bot"]
    statuses = [c.args[0] for c in bot.edit_message_text.await_args_list]
    assert any("Субтитров нет — достаю звук" in x for x in statuses) and any("1 из 2 частей" in x or "2 из 2" in x
                                                                            for x in statuses)
    assert bot.send_rich_message.await_count == 1                           # конспект пришёл
    wctx["downloader"].download.assert_awaited_once_with("dQw4w9WgXcQ", "audio", "orig", url=None)
    async with wctx["sessionmaker"]() as s:
        v = await s.get(Video, "dQw4w9WgXcQ")
        assert v.transcript_source == "stt:fake" and v.segments[0] == [1, "кусок с 0"]
        assert (await s.get(Job, 1)).status == "done"
    note = bot.send_rich_message.await_args.kwargs["rich_message"].blocks[-1].text
    assert "распознано по речи" in note


async def test_free_user_limit_on_long_video(wctx):
    wctx["downloader"].probe = AsyncMock(return_value=SimpleNamespace(duration=2 * 3600))
    async with wctx["sessionmaker"]() as s:
        await repo.create_job(s, 2, "dQw4w9WgXcQ", kind="transcript")
        await s.commit()
    await tasks.make_transcript(wctx, job_id=1, user_id=2, chat_id=20, video_id="dQw4w9WgXcQ", status_message_id=5)
    last = wctx["bot"].edit_message_text.await_args.args[0]
    assert "Видео длится 2 ч 00 мин" in last and "до 30 мин" in last and "В Премиуме — до 3 ч" in last
    assert "Лимит не потрачен" in last
    wctx["downloader"].download.assert_not_awaited()                        # звук даже не качали
    assert wctx["_stt"].calls == []


async def test_other_platform_summary_without_youtube_links(wctx):
    link = platforms.extract_links("https://www.tiktok.com/@a/video/7234567890123456789")[0]
    async with wctx["sessionmaker"]() as s:
        await platforms.remember(s, link)
        await repo.create_job(s, 2, link.id)
        await s.commit()
    await tasks.process_youtube(wctx, job_id=1, user_id=2, chat_id=20, video_id=link.id, status_message_id=5)
    wctx["downloader"].download.assert_awaited_once_with(link.id, "audio", "orig", url=link.url)
    blocks = wctx["bot"].send_rich_message.await_args.kwargs["rich_message"].blocks
    flat = json.dumps([b.model_dump() for b in blocks], ensure_ascii=False, default=str)
    assert "youtu" not in flat and "Ролик из TikTok" in flat and link.url in flat      # ссылка на оригинал
    assert blocks[0].type != "photo"                                                  # обложки YouTube нет
    markup = wctx["bot"].send_rich_message.await_args.kwargs["reply_markup"]
    cbs = [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]
    assert not any(c.startswith(("chx:", "fv:")) for c in cbs)                         # «Ещё видео канала» — нет
    async with wctx["sessionmaker"]() as s:
        assert (await s.get(ExtVideo, link.id)).title == "Ролик из TikTok"           # название узнали при скачивании
        usage = (await s.execute(LlmUsage.__table__.select())).all()
        assert [(u.kind, u.user_id, u.video_id, u.cost_usd) for u in usage] == [("stt", 2, link.id, 0.001)] * 2


def test_render_keeps_timecodes_as_text_off_youtube():
    from tests.fixtures_summary import SUMMARY
    meta = VideoMeta(".tabcdefghi", "Ролик", "Автор", link="https://www.tiktok.com/@/video/1")
    h = render.summary_html(meta, SUMMARY)
    assert "youtu" not in h and '<a href="https://www.tiktok.com/@/video/1">Ролик</a>' in h and "▶ 01:15" in h
    f = VideoMeta(".uabcdefghi", "Голосовое", None, link="")
    assert "<a" not in render.summary_html(f, SUMMARY).split("\n")[1]
    assert "youtu" not in render.summary_markdown(f, SUMMARY) and "youtu" not in render.summary_web(".uabcdefghi", SUMMARY)
    assert VideoMeta(".vabcdefghi", "x").url == "" and VideoMeta("dQw4w9WgXcQ", "x").url.endswith("dQw4w9WgXcQ")


def test_keyboards_for_files_and_other_platforms():
    from app.downloads import DlOption
    fid, tid = ".uabcdefghi", ".tabcdefghi"
    assert [b.callback_data for row in kb.file_card(fid).inline_keyboard for b in row] == [f"s:{fid}", f"tr:{fid}"]
    s = [b.callback_data for row in kb.summary_actions(fid, DlOption("720")).inline_keyboard for b in row]
    assert not any((c or "").startswith(("dl:", "pick:", "chx:", "fv:")) for c in s) and f"tr:{fid}" in s
    s = [b.callback_data for row in kb.summary_actions(tid, DlOption("720")).inline_keyboard for b in row]
    assert f"dl:{tid}:d:d" in s and not any((c or "").startswith(("chx:", "fv:")) for c in s)
    assert [b.callback_data for row in kb.after_video(tid).inline_keyboard for b in row] == [f"s:{tid}"]
    a = [b.callback_data for row in kb.after_transcript(fid, DlOption("720")).inline_keyboard for b in row]
    assert a == [f"s:{fid}"]


# ---------- файлы, присланные боту ----------

async def test_telegram_file_local_and_cloud(tmp_path):
    from aiogram.exceptions import TelegramBadRequest
    local = tmp_path / "voice.oga"
    local.write_bytes(b"x")
    bot = MagicMock()
    bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path=str(local)))
    bot.session.api.is_local = True
    bot.session.api.wrap_local_file.to_local = lambda p: p
    assert await speech._telegram_file(bot, "F", str(tmp_path)) == str(local)      # свой сервер: файл уже на диске
    bot.session.api.is_local = False
    bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path="voice/file_1.oga"))
    bot.download_file = AsyncMock()
    assert (await speech._telegram_file(bot, "F", str(tmp_path))).endswith("input.oga")
    bot.get_file = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: file is too big"))
    with pytest.raises(speech.TranscriptError, match="больше 20 МБ"):
        await speech._telegram_file(bot, "F", str(tmp_path))


def _media_msg(uid=2, **kw):
    from datetime import datetime, timezone
    m = MagicMock(text=None, caption=None, voice=None, video_note=None, audio=None, video=None, document=None,
                  forward_origin=None, forward_date=None, entities=None, caption_entities=None,
                  link_preview_options=None, message_id=7, date=datetime(2026, 12, 15, 10, 52, tzinfo=timezone.utc))
    m.from_user = MagicMock(id=uid, username="u", first_name="U", language_code="ru")
    m.chat.id = uid
    m.answer = AsyncMock(return_value=MagicMock(message_id=8))
    for k, v in kw.items():
        setattr(m, k, v)
    return m


async def test_voice_goes_straight_to_text_and_video_gets_a_card():
    engine, sm = await make_db(users=(1, 2))
    arq = AsyncMock()
    voice = SimpleNamespace(file_id="VOICE_ID", file_unique_id="uq1", duration=42, file_size=50_000)
    await files.on_media(_media_msg(voice=voice), ST, sm, arq)
    vid = platforms.ext_id("file", "uq1")
    assert vid.startswith(".u") and len(vid) == 11
    call = arq.enqueue_job.await_args
    assert call.args == ("make_transcript",) and call.kwargs["video_id"] == vid
    async with sm() as s:
        row = await s.get(ExtVideo, vid)
        assert row.url == "tg:VOICE_ID" and row.title == "Голосовое от 15.12 10:52"
        assert (await s.get(Job, call.kwargs["job_id"])).kind == "transcript"

    video = SimpleNamespace(file_id="VID", file_unique_id="uq2", duration=600, file_size=10 * 2**20, file_name="Созвон.mp4")
    m = _media_msg(video=video)
    await files.on_media(m, ST, sm, arq)
    text, markup = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert "Созвон.mp4" in text and "10:00" in text
    fid = platforms.ext_id("file", "uq2")
    assert [b.callback_data for row in markup.inline_keyboard for b in row] == [f"s:{fid}", f"tr:{fid}"]
    await engine.dispose()


async def test_file_limits_and_links_in_caption(monkeypatch):
    engine, sm = await make_db(users=(1, 2))
    arq = AsyncMock()
    big = SimpleNamespace(file_id="B", file_unique_id="uq3", duration=60, file_size=30 * 2**20, file_name="b.mp4")
    m = _media_msg(video=big)
    await files.on_media(m, ST, sm, arq)
    assert "больше 20 МБ" in m.answer.await_args.args[0]
    local = Settings(bot_token="1:x", openrouter_api_key="k", telegram_api_url="http://tg:8081")
    m = _media_msg(video=big)
    await files.on_media(m, local, sm, arq)                       # свой сервер Bot API — до 2 ГБ, карточка
    assert "Распознаю речь" in m.answer.await_args.args[0]

    long = SimpleNamespace(file_id="L", file_unique_id="uq4", duration=2 * 3600, file_size=1000, file_name="l.mp3")
    m = _media_msg(audio=SimpleNamespace(**vars(long), performer=None, title=None))
    await files.on_media(m, ST, sm, arq)
    assert "до 30 мин" in m.answer.await_args.args[0]

    m = _media_msg(voice=SimpleNamespace(file_id="V", file_unique_id="uq5", duration=5, file_size=10))
    await files.on_media(m, Settings(bot_token="1:x", owner_ids=[2]), sm, arq)
    assert "не включено" in m.answer.await_args.args[0] and "OPENROUTER_API_KEY" in m.answer.await_args.args[0]

    on_text = AsyncMock()
    monkeypatch.setattr(handlers, "on_text", on_text)
    m = _media_msg(video=SimpleNamespace(file_id="X", file_unique_id="uq6", duration=5, file_size=10, file_name=None),
                   caption="смотри https://youtu.be/dQw4w9WgXcQ")
    await files.on_media(m, ST, sm, arq)
    on_text.assert_awaited_once()                                  # ссылка в подписи — работаем со ссылкой
    await engine.dispose()


async def test_file_summary_uses_telegram_file(wctx, monkeypatch, tmp_path):
    vid = platforms.ext_id("file", "uq9")
    async with wctx["sessionmaker"]() as s:
        s.add(ExtVideo(id=vid, platform="file", url="tg:FILE9", title="Голосовое от 15.12 10:52"))
        await repo.create_job(s, 2, vid, kind="transcript")
        await s.commit()
    got = AsyncMock(return_value=str(tmp_path / "in.oga"))
    monkeypatch.setattr(speech, "_telegram_file", got)
    await tasks.make_transcript(wctx, job_id=1, user_id=2, chat_id=20, video_id=vid, status_message_id=5)
    assert got.await_args.args[1] == "FILE9"
    wctx["downloader"].download.assert_not_awaited()
    msg = wctx["bot"].send_message.await_args
    assert msg.args[1].startswith("📄 <b>Голосовое от 15.12 10:52</b>") and "кусок с 0" in msg.args[1]
    cbs = [b.callback_data for row in msg.kwargs["reply_markup"].inline_keyboard for b in row]
    assert cbs == [f"s:{vid}"]                                     # дальше — конспект; скачивать файл не нужно


async def test_unplayable_video_falls_back_to_speech(wctx, monkeypatch):
    """YouTube не отдал субтитры серверу («не бот», блокировка по стране) — бот сам достаёт звук и делает конспект."""
    from app.services.transcript.base import Blocked
    monkeypatch.setattr(tasks, "fetch_meta", AsyncMock(return_value=VideoMeta("D5g7EId3bvc", "Ролик", "Канал")))
    wctx["transcripts"].get = AsyncMock(side_effect=Blocked("YouTube не отдал субтитры серверу."))
    async with wctx["sessionmaker"]() as s:
        await repo.create_job(s, 2, "D5g7EId3bvc")
        await s.commit()
    await tasks.process_youtube(wctx, job_id=1, user_id=2, chat_id=20, video_id="D5g7EId3bvc", status_message_id=5)
    assert wctx["bot"].send_rich_message.await_count == 1
    wctx["downloader"].download.assert_awaited_once_with("D5g7EId3bvc", "audio", "orig", url=None)


async def test_tgfiles_serves_only_media(tmp_path, monkeypatch):
    """Сервис tgfiles отдаёт воркеру присланные файлы своего сервера Bot API — и ничего больше."""
    from aiohttp.test_utils import TestClient, TestServer
    from app import tgfiles
    (tmp_path / "123:ABC" / "voice").mkdir(parents=True)
    (tmp_path / "123:ABC" / "voice" / "file_0.oga").write_bytes(b"OGG")
    (tmp_path / "123:ABC" / "td.binlog").write_bytes(b"SECRET")
    monkeypatch.setattr(tgfiles, "ROOT", str(tmp_path))
    client = TestClient(TestServer(tgfiles.build()))
    await client.start_server()
    try:
        r = await client.get("/123:ABC/voice/file_0.oga")
        assert r.status == 200 and await r.read() == b"OGG"
        for bad in ("/123:ABC/td.binlog", "/123:ABC/voice/", "/123:ABC/voice/%2e%2e/td.binlog", "/123:ABC"):
            assert (await client.get(bad)).status == 404, bad
    finally:
        await client.close()
    assert tgfiles.resolve("../etc/passwd") is None and tgfiles.resolve("123:ABC/photos/x.jpg") is None


async def test_unreadable_local_file_comes_through_tgfiles(tmp_path, monkeypatch):
    """Свой сервер Bot API хранит файлы «только для себя» — воркер берёт их через tgfiles (раньше: Permission denied)."""
    local = "/var/lib/telegram-bot-api/123:ABC/voice/file_7.oga"
    bot = MagicMock()
    bot.get_file = AsyncMock(return_value=SimpleNamespace(file_path=local))
    bot.session.api.is_local = True
    bot.session.api.wrap_local_file.to_local = lambda p: p
    monkeypatch.setattr(speech.os, "access", lambda p, mode: False)
    asked = []

    def handler(request: httpx.Request):
        asked.append(request.url.path)
        return httpx.Response(200, content=b"OGGDATA")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    path = await speech._telegram_file(bot, "F", str(tmp_path), "http://tgfiles:8090", http)
    assert open(path, "rb").read() == b"OGGDATA" and asked == ["/123:ABC/voice/file_7.oga"]
    with pytest.raises(speech.TranscriptError, match="прочитать файл на сервере"):
        await speech._telegram_file(bot, "F", str(tmp_path))           # сервиса нет — понятная ошибка, а не падение

"""«Уже чиню — пришлю сам»: сбой по нашей вине не заканчивается отказом, бот повторяет и присылает результат."""
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramForbiddenError

from app import limits, repair
from app.bot import handlers
from app.config import DOWNLOAD_QUEUE, Settings
from app.db import repo
from app.db.models import Job, PendingRetry, utcnow
from app.services.downloader import Blocked as DlBlocked
from app.services.downloader import DownloadError, DownloadedFile
from app.services.errors import BUG, SHORT, TEMP
from app.services.llm.base import LLMError
from app.services.transcript.base import Blocked, Segment, Transcript, TranscriptError
from app.services.youtube import VideoMeta
from app.worker import tasks
from tests.helpers import FakeRouter, buttons, make_db
from tests.test_worker import FakeLLM

VID = "9yWJgrInndg"
ST = Settings(bot_token="1:x", owner_ids=[1])


@pytest.fixture
async def ctx(monkeypatch, tmp_path):
    engine, sm = await make_db(users=(1, 2))
    monkeypatch.setattr(tasks, "fetch_meta", AsyncMock(return_value=VideoMeta(VID, "Ролик", "Канал")))
    transcripts = MagicMock()
    transcripts.get = AsyncMock(return_value=Transcript(VID, "ru", True, [Segment(0, "привет"), Segment(61, "мир")], "f"))
    downloader = MagicMock()
    src = tmp_path / "v.mp4"

    async def download(*a, **kw):
        src.write_bytes(b"x")
        return DownloadedFile(str(src), False, "Ролик", 60, 640, 360, 1, author="Канал")
    downloader.download = AsyncMock(side_effect=download)
    bot = AsyncMock()
    bot.send_video.return_value = SimpleNamespace(video=SimpleNamespace(file_id="F1"), document=None)
    yield {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": FakeRouter(FakeLLM()),
           "transcripts": transcripts, "downloader": downloader, "redis": AsyncMock(get=AsyncMock(return_value=None))}
    await engine.dispose()


async def _job(ctx, kind="youtube_summary", target=VID):
    async with ctx["sessionmaker"]() as s:
        j = await repo.create_job(s, 2, target, kind=kind)
        await s.commit()
        return dict(job_id=j.id, user_id=2, chat_id=20, video_id=VID, status_message_id=5)


async def _row(ctx, job_id):
    async with ctx["sessionmaker"]() as s:
        return await s.get(PendingRetry, job_id), await s.get(Job, job_id)


async def _shift(ctx, job_id, **kw):
    """Перевести часы: поправить запись вручную."""
    async with ctx["sessionmaker"]() as s:
        row = await s.get(PendingRetry, job_id)
        for k, v in kw.items():
            setattr(row, k, v)
        await s.commit()


async def _rerun(ctx):
    """Воркер взял из очереди то, что поставил tick()."""
    call = ctx["redis"].enqueue_job.await_args
    kw = {k: v for k, v in call.kwargs.items() if not k.startswith("_")}
    await getattr(tasks, call.args[0])(ctx, **kw)


async def test_blocked_summary_is_retried_and_delivered(ctx, caplog):
    kw = await _job(ctx)
    good = ctx["transcripts"].get
    ctx["transcripts"].get = AsyncMock(side_effect=Blocked("YouTube временно ограничил запросы с сервера."))
    with caplog.at_level(logging.INFO):
        await tasks.process_youtube(ctx, **kw)
    edit = ctx["bot"].edit_message_text.await_args
    assert "уже чиню" in edit.args[0] and "Пришлю конспект сюда сам" in edit.args[0] and "через 1 мин" in edit.args[0]
    assert buttons(edit.kwargs["reply_markup"]) == [f"rx:{kw['job_id']}"]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]      # временный сбой — без тревоги владельцу
    row, job = await _row(ctx, kw["job_id"])
    assert (row.state, row.attempts, job.status) == ("waiting", 0, "queued")

    assert await repair.tick(ctx) == 0                                        # ещё не время
    await _shift(ctx, kw["job_id"], next_at=utcnow() - timedelta(seconds=1))
    assert await repair.tick(ctx) == 1
    assert await repair.tick(ctx) == 0                                        # уже запущено — второй раз не ставим
    ctx["transcripts"].get = good
    await _rerun(ctx)
    assert ctx["bot"].send_rich_message.await_count == 1                      # человек получил, что просил
    await repair.tick(ctx)
    row, job = await _row(ctx, kw["job_id"])
    assert (row.state, job.status) == ("done", "done")
    async with ctx["sessionmaker"]() as s:
        assert await limits.known(s, 2, "summary", VID)                       # лимит — один раз, за одну задачу


async def test_bug_waits_for_new_version_and_owner_hears_once(ctx, caplog, monkeypatch):
    """Неизвестная ошибка в боте: два повтора, потом ждём исправленной версии и сразу перезапускаем."""
    kw = {**await _job(ctx, "youtube_video", f"{VID}:360:orig"), "quality": "360", "audio": "orig"}
    good = ctx["downloader"].download
    ctx["downloader"].download = AsyncMock(side_effect=NameError("name '_url' is not defined"))
    with caplog.at_level(logging.INFO):
        await tasks.download_video(ctx, **kw)
        for _ in range(2):
            await _shift(ctx, kw["job_id"], next_at=utcnow() - timedelta(seconds=1))
            assert await repair.tick(ctx) == 1
            await _rerun(ctx)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and "Человеку написал, что уже чиню" in errors[0].getMessage() and errors[0].exc_info
    assert "Пришлю файл сразу, как исправлю" in ctx["bot"].edit_message_text.await_args.args[0]
    row, _ = await _row(ctx, kw["job_id"])
    assert row.next_at is None and row.attempts == 2
    assert await repair.tick(ctx) == 0                                        # на той же версии больше не мучаем

    monkeypatch.setattr(repair, "VERSION", "99.0.0")                          # вышло исправление
    ctx["downloader"].download = good
    assert await repair.tick(ctx) == 1
    assert ctx["redis"].enqueue_job.await_args.kwargs["_queue_name"] == DOWNLOAD_QUEUE
    await _rerun(ctx)
    assert ctx["bot"].send_video.await_count == 1
    await repair.tick(ctx)
    note = ctx["bot"].send_message.await_args
    assert note.args[0] == 1 and "✅ Починилось" in note.args[1]               # владельцу — что всё закончилось хорошо


async def test_final_errors_are_told_at_once(ctx):
    kw = await _job(ctx)
    ctx["transcripts"].get = AsyncMock(side_effect=TranscriptError("Видео приватное — его видит только автор."))
    await tasks.process_youtube(ctx, **kw)
    assert ctx["bot"].edit_message_text.await_args.args[0].startswith("❌ Видео приватное")
    row, job = await _row(ctx, kw["job_id"])
    assert row is None and job.status == "failed"
    assert repair.policy_of(TelegramForbiddenError(method=MagicMock(), message="bot was blocked")) is None
    assert [repair.policy_of(e) for e in (DlBlocked("x"), DownloadError("x"), DownloadError("x", retry=SHORT), LLMError("x"),
                                          LLMError("x", retry=None), KeyError("x"))] == [TEMP, None, SHORT, TEMP, None, BUG]


async def test_gives_up_with_a_reason_and_a_notification(ctx, caplog):
    kw = {**await _job(ctx, "transcript"), "reply_to": None}
    ctx["transcripts"].get = AsyncMock(side_effect=Blocked("YouTube временно ограничил запросы с сервера."))
    await tasks.make_transcript(ctx, **kw)
    await _shift(ctx, kw["job_id"], attempts=len(repair.DELAYS[TEMP]))
    await tasks.make_transcript(ctx, **kw)
    assert ctx["bot"].edit_message_text.await_args.args[0].startswith("❌ YouTube временно ограничил")
    note = ctx["bot"].send_message.await_args                                 # правка уведомления не даёт — пишем отдельно
    assert "Пробовал несколько раз" in note.args[1] and note.kwargs["reply_parameters"].message_id == 5
    row, job = await _row(ctx, kw["job_id"])
    assert (row.state, job.status) == ("gave_up", "failed")
    assert any("человеку сообщил" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)

    kw = await _job(ctx)                                                      # ошибку так и не исправили за двое суток
    ctx["transcripts"].get = AsyncMock(side_effect=RuntimeError("баг"))
    await tasks.process_youtube(ctx, **kw)
    await _shift(ctx, kw["job_id"], next_at=None, created_at=utcnow() - timedelta(hours=49), attempts=2)
    await repair.tick(ctx)
    row, job = await _row(ctx, kw["job_id"])
    assert (row.state, job.status) == ("gave_up", "failed")


async def test_same_request_again_replaces_or_settles_the_waiting_one(ctx):
    ctx["transcripts"].get = AsyncMock(side_effect=Blocked("x"))
    first, second = await _job(ctx), {**await _job(ctx), "status_message_id": 6}
    await tasks.process_youtube(ctx, **first)
    await tasks.process_youtube(ctx, **second)                                # прислал ту же ссылку ещё раз
    (a, ja), (b, jb) = await _row(ctx, first["job_id"]), await _row(ctx, second["job_id"])
    assert (a.state, ja.status, b.state, jb.status) == ("cancelled", "failed", "waiting", "queued")
    ctx["bot"].delete_message.assert_awaited_once_with(20, 5)

    third = await _job(ctx)                                                   # а третий запрос прошёл сразу
    async with ctx["sessionmaker"]() as s:
        await repo.finish_job(s, third["job_id"], True)
        await s.commit()
    await _shift(ctx, second["job_id"], next_at=utcnow() - timedelta(seconds=1))
    assert await repair.tick(ctx) == 0                                        # второй раз то же самое не присылаем
    assert (await _row(ctx, second["job_id"]))[0].state == "done"


async def test_person_can_stop_waiting(ctx):
    kw = await _job(ctx)
    ctx["transcripts"].get = AsyncMock(side_effect=Blocked("x"))
    await tasks.process_youtube(ctx, **kw)

    def press(uid):
        c = MagicMock(data=f"rx:{kw['job_id']}", answer=AsyncMock())
        c.from_user = SimpleNamespace(id=uid)
        c.message.edit_text = AsyncMock()
        return c
    stranger = press(1)
    await handlers.stop_waiting_cb(stranger, ctx["sessionmaker"])
    stranger.message.edit_text.assert_not_awaited()                           # чужое отменить нельзя
    c = press(2)
    await handlers.stop_waiting_cb(c, ctx["sessionmaker"])
    assert "Отменено" in c.message.edit_text.await_args.args[0]
    await _shift(ctx, kw["job_id"], next_at=utcnow() - timedelta(seconds=1))
    assert await repair.tick(ctx) == 0
    assert (await _row(ctx, kw["job_id"]))[1].status == "failed"


async def test_failure_after_delivery_is_not_repeated(ctx, monkeypatch):
    kw = await _job(ctx)
    monkeypatch.setattr(tasks, "_first_summary_tip", AsyncMock(side_effect=RuntimeError("подсказка")))
    await tasks.process_youtube(ctx, **kw)
    assert ctx["bot"].send_rich_message.await_count == 1
    row, job = await _row(ctx, kw["job_id"])
    assert row is None and job.status == "done"                               # дубль не придёт

    kw = {**await _job(ctx, "youtube_video", f"{VID}:360:orig"), "quality": "360", "audio": "orig"}
    ctx["bot"].send_video.return_value = SimpleNamespace(video=SimpleNamespace(file_id=object()), document=None)
    await tasks.download_video(ctx, **kw)                                     # файл ушёл, а запись в базу сорвалась
    row, job = await _row(ctx, kw["job_id"])
    assert row is None and job.status == "done" and ctx["bot"].send_video.await_count == 1


async def test_too_many_requests_page_is_a_temporary_block(monkeypatch, caplog):
    """google.com/sorry (429) при запросе субтитров — временная блокировка, а не ошибка бота."""
    from requests.exceptions import RetryError
    from app.services.transcript import yta
    from app.services.transcript.chain import TranscriptChain

    class Api:
        def __init__(self, proxy_config=None):
            pass

        def list(self, video_id):
            raise RetryError("HTTPSConnectionPool(host='www.google.com', port=443): /sorry/index too many 429")
    monkeypatch.setattr(yta, "YouTubeTranscriptApi", Api)
    with caplog.at_level(logging.INFO), pytest.raises(Blocked) as e:
        await TranscriptChain([yta.YTATranscriptProvider(["ru"])]).get(VID)
    assert e.value.retry == TEMP and not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_every_scheduled_task_really_runs(monkeypatch):
    """arq ищет задачу по имени: у нескольких tick() оно одинаковое, и работала только последняя в списке."""
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    from arq.worker import Worker
    from app.worker.main import DownloadWorkerSettings, WorkerSettings
    crons = WorkerSettings.cron_jobs
    w = Worker(functions=WorkerSettings.functions, cron_jobs=crons, redis_pool=AsyncMock(), handle_signals=False)
    assert {c.coroutine for c in crons} == {w.functions[c.name].coroutine for c in crons}
    assert {"app.retention", "app.pulse", "app.card_pay", "app.playlists", "app.repair"} <= {
        w.functions[c.name].coroutine.__module__ for c in crons}
    known = {f.name for f in WorkerSettings.functions + DownloadWorkerSettings.functions}
    from app import texts
    assert set(texts.REPAIR_WHAT) <= known                                    # все задачи, которые умеем повторять


async def test_long_video_waits_for_subtitles_instead_of_refusal(ctx, monkeypatch):
    """Субтитры не отдали, а для распознавания речи видео слишком длинное: ждём субтитры, а не пишем про лимит."""
    from app import speech
    monkeypatch.setattr(speech, "available", lambda s: True)
    monkeypatch.setattr(speech, "transcribe", AsyncMock(side_effect=speech.TooLong("Видео длится 2 ч")))
    ctx["transcripts"].get = AsyncMock(side_effect=Blocked("YouTube временно ограничил запросы с сервера."))
    kw = await _job(ctx)
    await tasks.process_youtube(ctx, **kw)
    assert "уже чиню" in ctx["bot"].edit_message_text.await_args.args[0]

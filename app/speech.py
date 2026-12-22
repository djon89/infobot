"""Текст видео из речи — когда субтитров нет: YouTube без субтитров (или YouTube их не отдаёт), видео с других
площадок (Instagram, TikTok, VK…) и файлы, которые прислали боту (видео, звук, голосовые, кружки).

Порядок: проверяем длительность (потолок тарифа: бесплатно — stt_free_minutes, в Премиуме — stt_premium_minutes,
у владельца без потолка) → берём только звук (yt-dlp скачивает звуковую дорожку; файл из Telegram — как есть)
→ services/stt.py режет его на куски и распознаёт → расшифровка кэшируется в videos, как субтитры YouTube,
и дальше по ней делаются конспекты и «Текст видео». Стоимость распознавания пишется в llm_usage (kind «stt»).
"""
import logging
import os
import shutil
import tempfile
from urllib.parse import quote

import httpx

from aiogram.exceptions import TelegramBadRequest

from app import downloads, llm_usage, plans, runtime
from app.db.models import ExtVideo
from app.services import platforms, stt
from app.services.downloader import DownloadError, release_space
from app.services.errors import BUG, TEMP
from app.services.transcript.base import NoTranscript, Transcript, TranscriptError

log = logging.getLogger(__name__)

CLOUD_FILE_LIMIT = 20 * 1024 * 1024     # облачный Bot API отдаёт ботам файлы до 20 МБ
TGAPI_DIR = "/var/lib/telegram-bot-api"  # где свой сервер Bot API хранит файлы (том tgapi)


class TooLong(TranscriptError):
    pass


def _minutes(sec: float) -> str:
    m = max(1, round(sec / 60))
    return f"{m // 60} ч {m % 60:02d} мин" if m >= 60 else f"{m} мин"


def _cap_text(cap: int) -> str:
    return f"{cap // 60} ч" + (f" {cap % 60} мин" if cap % 60 else "") if cap >= 60 else f"{cap} мин"


async def limit(ctx, user_id: int | None):
    """(потолок длительности в минутах или None — без потолка, настройки, тариф)."""
    async with ctx["sessionmaker"]() as db:
        rt = await runtime.load(db, ctx["settings"])
        plan = await plans.plan_for(db, ctx["settings"], user_id, rt) if user_id else None
    if plan is None or plan.key == "owner":
        return None, rt, plan
    return (rt.stt_premium_minutes if plan.key == "premium" else rt.stt_free_minutes), rt, plan


def too_long_text(duration: float, cap: int, plan, rt) -> str:
    if cap <= 0:
        return "Распознавание речи (видео без субтитров, другие площадки, файлы) — в Премиуме: /premium"
    text = f"Видео длится {_minutes(duration)}, а речь я распознаю в видео до {_cap_text(cap)}."
    if plan is not None and plan.key == "free" and rt.stt_premium_minutes > cap:
        text += f" В Премиуме — до {_cap_text(rt.stt_premium_minutes)}: /premium"
    return text


def check(duration: float, cap: int | None, plan, rt) -> None:
    if cap is not None and (cap <= 0 or duration > cap * 60 + 30):   # полминуты запаса на неточную длительность
        raise TooLong(too_long_text(duration, cap, plan, rt))


async def _say(status, text: str) -> None:
    if status is not None:
        try:
            await status(text)
        except Exception:  # noqa: BLE001 — сообщение о ходе работы не должно мешать
            pass


async def _from_tgfiles(base_url: str, local: str, dest: str, http: httpx.AsyncClient | None = None) -> None:
    """Скачать файл своего сервера Bot API через сервис tgfiles (app/tgfiles.py): сами мы его прочитать не можем —
    сервер Bot API хранит файлы только для своего пользователя."""
    rel = os.path.relpath(local, TGAPI_DIR) if local.startswith(TGAPI_DIR + "/") else local.lstrip("/")
    url = base_url.rstrip("/") + "/" + quote(rel)
    client = http or httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10))
    try:
        async with client.stream("GET", url) as r:
            if r.status_code != 200:
                raise TranscriptError("Не получилось получить файл — пришлите его ещё раз.", retry=TEMP)
            with open(dest, "wb") as out:
                async for chunk in r.aiter_bytes(1 << 20):
                    out.write(chunk)
    except httpx.HTTPError as e:
        log.error("tgfiles %s: %s", url.split("/")[-1], e)
        raise TranscriptError("Не получилось получить файл — пришлите его ещё раз.", retry=TEMP) from e
    finally:
        if http is None:
            await client.aclose()


async def _telegram_file(bot, file_id: str, workdir: str, files_url: str | None = None,
                         http: httpx.AsyncClient | None = None) -> str:
    """Путь к файлу из Telegram. Свой сервер Bot API (до 2 ГБ) — файл уже на его диске: читаем сами, если можно,
    иначе через сервис tgfiles (files_url); облачный Bot API — скачиваем (до 20 МБ)."""
    try:
        f = await bot.get_file(file_id)
    except TelegramBadRequest as e:
        if "too big" in str(e).lower():
            raise TranscriptError("Файл больше 20 МБ — Telegram не отдаёт ботам такие файлы. Пришлите файл поменьше "
                                  "или ссылку на видео.") from e
        raise TranscriptError("Не получилось получить файл из Telegram — пришлите его ещё раз.") from e
    api = getattr(getattr(bot, "session", None), "api", None)
    path = os.path.join(workdir, "input" + os.path.splitext(f.file_path or "")[1])
    if getattr(api, "is_local", False):
        local = api.wrap_local_file.to_local(f.file_path)
        if os.access(local, os.R_OK):
            return local
        if files_url:
            await _from_tgfiles(files_url, local, path, http)
            return path
        log.error("local Bot API file is not readable and TGFILES_URL is not set: %s", os.path.basename(local))
        raise TranscriptError("Не получилось прочитать файл на сервере — владельцу пришло сообщение.", retry=BUG)
    await bot.download_file(f.file_path, path, timeout=600)
    return path


async def _remember(ctx, video_id: str, title: str | None, author: str | None) -> None:
    """Название и автора видео другой площадки — для заголовка конспекта (если раньше не знали)."""
    if not title:
        return
    try:
        async with ctx["sessionmaker"]() as db:
            row = await db.get(ExtVideo, video_id)
            if row is not None and not row.title:
                row.title, row.author = title[:500], (author or "")[:200] or row.author
                await db.commit()
    except Exception:  # noqa: BLE001
        log.exception("ext title for %s failed", video_id)


def available(settings) -> bool:
    """Есть чем распознавать речь: ключ OpenRouter или Whisper."""
    return bool(getattr(settings, "whisper_api_key", None) or getattr(settings, "openrouter_api_key", None))


async def transcribe(ctx, video_id: str, user_id: int | None, status=None) -> Transcript:
    """Расшифровать речь видео. status(text) — сообщить человеку, как идут дела (распознавание — минуты)."""
    settings = ctx["settings"]
    cap, rt, plan = await limit(ctx, user_id)
    engine = await stt.engine_for(settings, rt)
    if engine is None:
        raise NoTranscript("У видео нет субтитров, а распознавание речи на сервере не настроено.")
    url = None
    if platforms.is_ext(video_id):
        async with ctx["sessionmaker"]() as db:
            url = await platforms.url_of(db, video_id)
        if not url:
            raise TranscriptError("Ссылка устарела — пришлите видео ещё раз.")

    workdir = tempfile.mkdtemp(prefix="speech-")
    downloaded = None
    audio = None
    try:
        if platforms.is_file(video_id):
            await _say(status, "🎧 Получаю файл…")
            src = await _telegram_file(ctx["bot"], url[3:], workdir, getattr(settings, "tgfiles_url", None))
        else:
            known = await downloads.cached_duration(ctx.get("redis"), video_id)
            if known is None and cap is not None:
                try:
                    known = (await ctx["downloader"].probe(video_id, url=url)).duration or None
                except DownloadError as e:
                    raise TranscriptError(str(e), retry=e.retry) from e
            if known:
                check(known, cap, plan, rt)
            await _say(status, "🎧 Субтитров нет — достаю звук из видео…" if not url else "🎧 Достаю звук из видео…")
            try:
                downloaded = await ctx["downloader"].download(video_id, "audio", "orig", url=url)
            except DownloadError as e:
                raise TranscriptError(str(e), retry=e.retry) from e
            src = downloaded.path
            if url:
                await _remember(ctx, video_id, downloaded.title, downloaded.author)
        audio = await stt.prepare(src, workdir)
        check(audio.duration, cap, plan, rt)
        n = len(audio.parts)
        await _say(status, f"🎧 Распознаю речь ({_minutes(audio.duration)})…")

        async def progress(done: int, total: int):
            if total > 1:
                await _say(status, f"🎧 Распознаю речь: {done} из {total} частей…")
        with llm_usage.collect() as bucket:
            try:
                t = await stt.transcribe(engine, audio, video_id, progress if n > 1 else None)
            finally:
                await llm_usage.save_now(ctx["sessionmaker"], bucket, "stt", user_id, video_id)
        log.info("stt %s: %d parts, %.0fs, %d segments via %s", video_id, n, audio.duration, len(t.segments), engine.name)
        return t
    finally:
        if downloaded is not None:
            release_space(downloaded.reserved)
            try:
                os.remove(downloaded.path)
            except OSError:
                pass
        if audio is not None:
            audio.cleanup()
        shutil.rmtree(workdir, ignore_errors=True)

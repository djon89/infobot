"""Конспект и видео для чужих чатов (inline-режим и гостевой режим).

В чате уже стоит сообщение бота «⏳ готовлю…» (inline-сообщение). Задача делает конспект или скачивает видео
и подменяет это сообщение результатом по inline_message_id.

Видео в inline-сообщение можно поставить только по file_id — уже загруженное в Telegram. Поэтому новое видео
бот сначала тихо отправляет в личный чат тому, кто его позвал (если тот когда-нибудь запускал бота), иначе —
владельцу, берёт file_id, удаляет это служебное сообщение и ставит видео в чат.
"""
import asyncio
import logging
import os
import shutil
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app import inline_msgs, library, referrals
from app.bot import keyboards as kb
from app.db import repo
from app.db.models import VideoFile
from app.services.downloader import QUALITY_LABELS, DownloadError, human_size, release_space
from app.services.llm.base import LLMError
from app.services.transcript.base import TranscriptError
from app.telegram_format import nice_name

from . import tasks

log = logging.getLogger(__name__)


async def _finish(ctx, job_id: int, ok: bool, err: str | None = None, provider: str | None = None):
    async with ctx["sessionmaker"]() as db:
        await repo.finish_job(db, job_id, ok, provider, err)
        await db.commit()


async def inline_summary(ctx, *, job_id: int, user_id: int, video_id: str, inline_message_id: str):
    bot, iid = ctx["bot"], inline_message_id
    username, _ = await referrals.bot_identity(bot)
    url = inline_msgs.open_url(username, video_id, user_id)
    wait = kb.inline_wait(url)
    used: dict = {}
    try:
        await inline_msgs.edit_text(bot, iid, "⏳ Получаю текст видео…", wait)
        meta, transcript = await tasks._get_transcript(ctx, video_id)
        await inline_msgs.edit_text(bot, iid, inline_msgs.waiting("s", meta.title), wait)
        summary = await tasks._ensure_summary(ctx, user_id, video_id, meta, transcript, used)
        async with ctx["sessionmaker"]() as db:
            await library.mark(db, user_id, video_id, "summary")
            await db.commit()
        await inline_msgs.show_summary(bot, iid, meta, summary, kb.inline_summary(video_id, url), transcript.is_generated)
        await _finish(ctx, job_id, True, provider=used.get("llm"))
        await tasks._referral_activated(ctx, user_id)
    except asyncio.CancelledError:
        await asyncio.shield(_finish(ctx, job_id, False, "прервано перезапуском"))
        await asyncio.shield(inline_msgs.edit_text(bot, iid, "⚠️ Бот обновлялся и не успел. Позовите его ещё раз.", None))
        raise
    except TranscriptError as e:
        await inline_msgs.edit_text(bot, iid, f"❌ {e}", None)
        await _finish(ctx, job_id, False, repr(e))
    except LLMError as e:
        await inline_msgs.edit_text(bot, iid, f"❌ Конспект не получился: {e}", None)
        await _finish(ctx, job_id, False, repr(e), used.get("llm"))
    except Exception as e:  # noqa: BLE001
        log.exception("inline summary %s failed", video_id)
        await inline_msgs.edit_text(bot, iid, "❌ Что-то пошло не так. Попробуйте позже.", None)
        await _finish(ctx, job_id, False, repr(e), used.get("llm"))


async def _upload_for_file_id(ctx, user_id: int, path: str, f, caption: str, progress) -> str:
    """Загрузить файл в Telegram, чтобы получить file_id: в личный чат тому, кто позвал бота, иначе владельцу.
    Служебное сообщение сразу удаляем — file_id остаётся рабочим."""
    bot, settings = ctx["bot"], ctx["settings"]
    last_error: Exception | None = None
    for target in (user_id, *settings.owner_ids):
        media = f"file://{path}" if settings.telegram_api_url else progress.file(path)
        try:
            file_id, msg = await tasks._send_media_msg(
                bot, target, media, is_audio=f.is_audio, caption=caption, title=f.title, duration=f.duration,
                width=f.width, height=f.height, silent=True)
        except (TelegramForbiddenError, TelegramBadRequest) as e:  # человек не запускал бота — пробуем дальше
            last_error = e
            continue
        try:
            await bot.delete_message(target, msg.message_id)
        except Exception:  # noqa: BLE001
            pass
        return file_id
    raise last_error or RuntimeError("нет чата для загрузки")


async def inline_download(ctx, *, job_id: int, user_id: int, video_id: str, quality: str, audio: str,
                          inline_message_id: str):
    bot, sm, settings, iid = ctx["bot"], ctx["sessionmaker"], ctx["settings"], inline_message_id
    username, _ = await referrals.bot_identity(bot)
    url = inline_msgs.open_url(username, video_id, user_id)
    wait = kb.inline_wait(url)
    label = QUALITY_LABELS.get(quality, quality)
    path = None
    f = None
    async with sm() as db:
        cached = await repo.find_video_file(db, video_id, quality, audio)
    try:
        if cached and not cached.file_id.startswith("["):
            file_id, is_audio, size = cached.file_id, cached.is_audio, cached.size or 0
            await tasks._mark_download(ctx, user_id, video_id, quality)
            make, _ = await tasks._captions_or_plain(ctx, user_id, video_id)
        else:
            if cached:  # раньше пришлось резать на части — в одно сообщение не поместится
                raise DownloadError("Видео слишком большое для одного сообщения — скачайте его в боте.")
            loop = asyncio.get_running_loop()
            last = {"t": 0.0}

            def on_progress(done: int, total: int):
                now = time.monotonic()
                if now - last["t"] < tasks.PROGRESS_EVERY or not total:
                    return
                last["t"] = now
                frac = min(0.99, done / total)
                text = (f"⬇️ Скачиваю с YouTube · {label}\n"
                        f"{tasks.progress_bar(frac)} {int(frac * 100)}% · {human_size(done)} из ~{human_size(total)}")
                asyncio.run_coroutine_threadsafe(inline_msgs.edit_text(bot, iid, text, wait), loop)

            await inline_msgs.edit_text(bot, iid, f"⬇️ Скачиваю с YouTube · {label}…", wait)
            await tasks._use_size_ratios(ctx)
            f = await ctx["downloader"].download(video_id, quality, audio, on_progress)
            ext = f.path.rsplit(".", 1)[-1]
            job_dir = os.path.join(os.path.dirname(f.path), f"inline{job_id}")
            os.makedirs(job_dir, exist_ok=True)
            path = os.path.join(job_dir, f"{nice_name(f.title)}.{ext}")
            os.replace(f.path, path)
            if f.size > settings.max_upload_bytes:
                raise DownloadError(f"Видео весит {human_size(f.size)} — в одно сообщение не поместится. "
                                    "Скачайте его в боте: там большие видео приходят частями.")
            await tasks._mark_download(ctx, user_id, video_id, quality, f.title, f.author)
            make, _ = await tasks._captions_or_plain(ctx, user_id, video_id, f)

            async def show(text):
                await inline_msgs.edit_text(bot, iid, text, wait)
            async with tasks.UploadProgress(ctx, None, None, f.size, bool(settings.telegram_api_url), show) as up:
                file_id = await _upload_for_file_id(ctx, user_id, path, f, make(), up)
            is_audio, size = f.is_audio, f.size
            async with sm() as db:
                db.add(VideoFile(video_id=video_id, quality=quality, audio=audio, is_audio=is_audio, size=size,
                                 file_id=file_id))
                await db.commit()
        await inline_msgs.show_media(bot, iid, file_id, is_audio, make(), kb.inline_video(video_id, url))
        await _finish(ctx, job_id, True)
        await tasks._log_download(ctx, user_id=user_id, video_id=video_id, quality=quality, bytes=size,
                                  cached=path is None)
        await tasks._referral_activated(ctx, user_id)
    except asyncio.CancelledError:
        await asyncio.shield(_finish(ctx, job_id, False, "прервано перезапуском"))
        await asyncio.shield(inline_msgs.edit_text(bot, iid, "⚠️ Бот обновлялся и не успел. Позовите его ещё раз.", None))
        raise
    except DownloadError as e:
        await inline_msgs.edit_text(bot, iid, f"❌ {e}", kb.inline_video(video_id, url))
        await _finish(ctx, job_id, False, repr(e))
    except Exception as e:  # noqa: BLE001
        log.exception("inline download %s failed", video_id)
        await inline_msgs.edit_text(bot, iid, "❌ Не получилось скачать или отправить видео.", None)
        await _finish(ctx, job_id, False, repr(e))
    finally:
        if path:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        release_space(getattr(f, "reserved", 0) or 0)


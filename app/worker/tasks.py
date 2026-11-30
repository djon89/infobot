import asyncio
import dataclasses
import html
import json
import logging
import os
import shutil
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from sqlalchemy import delete

from app.bot import keyboards as kb
from app.db import repo
from app.db.models import DownloadLog, SectionDeepDive, UserProfile, Video, VideoFile, utcnow
from app.services.downloader import QUALITY_LABELS, DownloadError, human_size
from app.services.llm.base import LLMError
from app.services.splitter import split_media
from app.services.llm.factory import RANK_OWNER
from app import byo_prompt, library, limits, plans, render, texts
from app.services.summarizer import deep_dive as llm_deep_dive
from app.services.summarizer import load_summary, summarize
from app.services.transcript.base import TranscriptError
from app.services.youtube import VideoMeta, fetch_meta, pick_thumbnail
from app.telegram_format import nice_name, safe_filename
from app.telegram_send import send_article

log = logging.getLogger(__name__)


async def _status(bot: Bot, chat_id: int, msg_id: int, text: str, reply_markup=None):
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=reply_markup)
    except TelegramBadRequest:
        pass


async def _download_kb(ctx, user_id: int, video_id: str, summary: bool = False):
    s = ctx["settings"]
    async with ctx["sessionmaker"]() as db:
        us = await repo.get_user_settings(db, user_id, s.default_quality, s.default_audio)
        plan = await plans.plan_for(db, s, user_id)
        quality = plans.cap_quality(plan, us.quality)  # на кнопке — то качество, которое реально скачается
        if summary:
            it = await library.by_video(db, user_id, video_id)
            return kb.summary_actions(video_id, quality, us.audio, read=bool(it and it.read_at))
    return kb.video_actions(video_id, quality, us.audio)


async def _plan_key(ctx, user_id: int) -> str:
    """Ключ модели для конспекта: тариф пользователя, а для владельца и его тестовых аккаунтов — «owner»."""
    async with ctx["sessionmaker"]() as db:
        return await plans.llm_key_for(db, ctx["settings"], user_id)


async def _first_summary_tip(ctx, user_id: int, chat_id: int, video_id: str):
    """После самого первого конспекта — одна подсказка: что дальше и сколько бесплатного осталось."""
    try:
        settings = ctx["settings"]
        async with ctx["sessionmaker"]() as db:
            prof = await db.get(UserProfile, user_id)
            if prof is None:
                prof = UserProfile(user_id=user_id, tips=[])
                db.add(prof)
            if prof.first_summary_at:
                return
            prof.first_summary_at = utcnow()
            prof.tips = [*(prof.tips or []), "first_summary"]
            u = await limits.usage(db, settings, user_id)
            await db.commit()
        await ctx["bot"].send_message(
            chat_id, texts.first_summary_tip(u, settings.default_tz),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="➕ Следить за этим каналом", callback_data=f"fv:{video_id}")]]))
    except TelegramAPIError:
        pass
    except Exception:  # noqa: BLE001 — подсказка не должна ломать выдачу конспекта
        log.exception("first summary tip failed")


async def _cancelled(ctx, job_id: int, chat_id: int, status_message_id: int):
    """Воркер останавливают посреди задачи (обновление бота, таймаут): задача не должна ни висеть
    «в очереди», ни тратить лимит, а человек должен понять, что делать."""
    try:
        async with ctx["sessionmaker"]() as db:
            await repo.finish_job(db, job_id, False, None, "прервано перезапуском")
            await db.commit()
        await _status(ctx["bot"], chat_id, status_message_id,
                      "⚠️ Бот обновлялся и не успел закончить. Пришлите ссылку ещё раз — лимит не потрачен.")
    except Exception:  # noqa: BLE001
        log.exception("could not mark cancelled job %s", job_id)


async def _send_transcript(bot: Bot, chat_id: int, title: str, data: bytes, filename: str, reply_to: int | None):
    """Файл расшифровки + инструкция и промпт для своей нейросети (свёрнутая цитата, копируется нажатием)."""
    caption = byo_prompt.caption_html(title)
    doc = BufferedInputFile(data, filename=filename)
    # если человек удалил своё сообщение со ссылкой — отправляем без «ответа на»
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    if byo_prompt.fits_caption(caption):
        try:
            await bot.send_document(chat_id, doc, caption=caption, reply_parameters=reply)
            return
        except TelegramBadRequest as e:
            log.warning("transcript caption rejected (%s)", e)
            doc = BufferedInputFile(data, filename=filename)
    await bot.send_document(chat_id, doc, caption="📄 Расшифровка", reply_parameters=reply)
    try:
        await bot.send_message(chat_id, caption, disable_web_page_preview=True)
    except TelegramBadRequest:
        await bot.send_message(chat_id, byo_prompt.INTRO + "\n\n<pre>" + html.escape(byo_prompt.prompt_for(title)) + "</pre>")


async def process_youtube(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str,
                          status_message_id: int, reply_to: int | None = None):
    bot: Bot = ctx["bot"]
    sm = ctx["sessionmaker"]
    s = ctx["settings"]
    llm_name = None

    async def fail(text: str, err: str):
        await _status(bot, chat_id, status_message_id, f"❌ {text}",
                      reply_markup=await _download_kb(ctx, user_id, video_id))
        async with sm() as db:
            await repo.finish_job(db, job_id, False, llm_name, err)
            await db.commit()

    try:
        # 1. Расшифровка (из кэша или с YouTube)
        await _status(bot, chat_id, status_message_id, "⏳ Получаю расшифровку…")
        async with sm() as db:
            video = await db.get(Video, video_id)
            transcript = repo.video_transcript(video)
            meta = VideoMeta(video_id, video.title, video.author) if video else None
        if transcript is None:
            meta = await fetch_meta(video_id, s.generic_proxy_url or None)
            transcript = await ctx["transcripts"].get(video_id)
            async with sm() as db:
                await repo.save_transcript(db, meta, transcript)
                await db.commit()

        kind = "авто-субтитры" if transcript.is_generated else "субтитры автора"
        header = f"{meta.title}\n{meta.url}\nЯзык: {transcript.language} ({kind})\n\n"
        await _send_transcript(bot, chat_id, meta.title, (header + transcript.as_timestamped()).encode(),
                               safe_filename(meta.title, "расшифровка.txt"), reply_to)

        # 2. Конспект (из кэша или от модели)
        await _status(bot, chat_id, status_message_id, texts.WRITING_SUMMARY)
        plan_key = await _plan_key(ctx, user_id)
        need_rank = ctx["llm"].rank_for(plan_key)
        async with sm() as db:
            video = await db.get(Video, video_id)
            summary = load_summary(video.summary if video else None)
        # готовый конспект отдаём всем; пересоздаём, только если его делала модель слабее, чем положена тарифу
        if summary is None or summary.get("rank", RANK_OWNER) < need_rank:
            try:
                llm = ctx["llm"].for_plan(plan_key)
                llm_name = llm.name
                fresh = await summarize(llm, meta, transcript)
            except LLMError:
                if summary is None:
                    raise
                log.warning("summary upgrade for %s failed, serving the cached one", video_id)
            else:
                summary = {**fresh, "rank": need_rank, "model": llm.name}
                async with sm() as db:
                    video = await db.get(Video, video_id)
                    video.summary = json.dumps(summary, ensure_ascii=False)
                    # разборы частей относились к старому оглавлению — сбрасываем
                    await db.execute(delete(SectionDeepDive).where(SectionDeepDive.video_id == video_id))
                    await db.commit()

        await bot.send_document(
            chat_id,
            BufferedInputFile(render.summary_markdown(meta, summary).encode(),
                              filename=safe_filename(meta.title, "конспект.md")),
        )
        async with sm() as db:
            await library.add(db, user_id, video_id)
            await db.commit()
        note = " (авто-субтитры)" if transcript.is_generated else ""
        cover = await pick_thumbnail(video_id)
        await send_article(bot, chat_id, render.summary_blocks(meta, summary, note, cover),
                           render.summary_html(meta, summary),
                           reply_markup=await _download_kb(ctx, user_id, video_id, summary=True),
                           reply_to=reply_to)
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass
        async with sm() as db:
            await repo.finish_job(db, job_id, True, llm_name)
            await db.commit()
        await _first_summary_tip(ctx, user_id, chat_id, video_id)
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, job_id, chat_id, status_message_id))
        raise
    except TranscriptError as e:
        await fail(f"{e}\nВ лимит эта попытка не засчитана — пришлите другую ссылку.", repr(e))
    except LLMError as e:
        await fail(f"Расшифровку отправил, а конспект не получился: {e}", repr(e))
    except Exception as e:  # noqa: BLE001
        log.exception("job %s failed", job_id)
        await fail("Что-то пошло не так. Попробуйте ещё раз позже.", repr(e))


async def _log_download(ctx, **kw):
    try:
        async with ctx["sessionmaker"]() as db:
            db.add(DownloadLog(**kw))
            await db.commit()
    except Exception:  # noqa: BLE001 — статистика не должна ломать отправку
        log.exception("download log failed")


async def probe_video(ctx, *, chat_id: int, video_id: str, status_message_id: int,
                      max_quality: str | None = None):
    bot: Bot = ctx["bot"]
    try:
        p = await ctx["downloader"].probe(video_id)
    except DownloadError as e:
        await _status(bot, chat_id, status_message_id, f"❌ {e}")
        return
    except Exception:  # noqa: BLE001
        log.exception("probe %s failed", video_id)
        await _status(bot, chat_id, status_message_id, "❌ Не удалось получить список качеств.")
        return
    await ctx["redis"].set(f"probe:{video_id}", json.dumps(dataclasses.asdict(p)), ex=3600)
    st = ctx["settings"]
    part = None if st.telegram_api_url else st.max_upload_bytes  # сколько помещается в один файл
    text = f"🎚 <b>{_esc(p.title)}</b>\nВыберите качество:"
    if part and any(part < size <= st.max_download_bytes for size in p.sizes.values()):
        text += "\n✂️ — больше 50 МБ: пришлю несколькими частями подряд, качество то же."
    if any(size > st.max_download_bytes for size in p.sizes.values()):
        text += f"\nВарианты больше {human_size(st.max_download_bytes)} не показаны — Telegram их не принимает."
    if not any(size <= st.max_download_bytes for size in p.sizes.values()):
        await _status(bot, chat_id, status_message_id, f"🎚 <b>{_esc(p.title)}</b>\n"
                      "Это видео слишком большое для Telegram даже в самом низком качестве.")
        return
    await _status(bot, chat_id, status_message_id, text,
                  reply_markup=kb.quality_picker(video_id, p.sizes, st.max_download_bytes, max_quality, part))


async def _send_media(bot: Bot, chat_id: int, media, *, is_audio: bool, caption: str | None = None,
                      title: str | None = None, duration: int | None = None, width: int | None = None,
                      height: int | None = None, silent: bool = False) -> str:
    """Отправить видео или аудио и вернуть его file_id. Если Telegram просит подождать — ждём и повторяем."""
    for attempt in range(3):
        try:
            if is_audio:
                msg = await bot.send_audio(chat_id, media, caption=caption, title=title, duration=duration or None,
                                           request_timeout=3600, disable_notification=silent)
                return (msg.audio or msg.document).file_id
            msg = await bot.send_video(chat_id, media, caption=caption, supports_streaming=True,
                                       width=width, height=height, duration=duration or None,
                                       request_timeout=3600, disable_notification=silent)
            return (msg.video or msg.document).file_id
        except TelegramRetryAfter as e:
            if attempt == 2:
                raise
            await asyncio.sleep(e.retry_after + 1)


async def download_video(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str,
                         quality: str, audio: str, status_message_id: int):
    bot: Bot = ctx["bot"]
    sm = ctx["sessionmaker"]
    settings = ctx["settings"]
    label = QUALITY_LABELS.get(quality, quality)

    async def finish(ok: bool, err: str | None = None):
        async with sm() as db:
            await repo.finish_job(db, job_id, ok, None, err)
            await db.commit()

    async def drop_status():
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass

    # 1. Уже отправляли такой файл — пересылаем мгновенно по file_id (несколько id — видео было разрезано на части)
    async with sm() as db:
        cached = await repo.find_video_file(db, video_id, quality, audio)
    if cached:
        ids = json.loads(cached.file_id) if cached.file_id.startswith("[") else [cached.file_id]
        try:
            for i, fid in enumerate(ids, 1):
                await _send_media(bot, chat_id, fid, is_audio=cached.is_audio, silent=i > 1,
                                  caption=f"Часть {i} из {len(ids)}" if len(ids) > 1 else None)
        except TelegramBadRequest:
            log.warning("cached file_id for %s is invalid, downloading again", video_id)
        else:
            await drop_status()
            await finish(True)
            await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality,
                                bytes=cached.size or 0, cached=True)
            return

    # 2. Скачиваем с прогрессом
    loop = asyncio.get_running_loop()
    last = {"t": 0.0}

    def on_progress(done: int, total: int):
        now = time.monotonic()
        if now - last["t"] < 4 or not total:
            return
        last["t"] = now
        pct = min(99, int(done * 100 / total))
        text = f"⬇️ Скачиваю ({label})… {pct}% из ~{human_size(total)}"
        asyncio.run_coroutine_threadsafe(_status(bot, chat_id, status_message_id, text), loop)

    await _status(bot, chat_id, status_message_id, f"⬇️ Скачиваю ({label})…")
    path = None
    try:
        f = await ctx["downloader"].download(video_id, quality, audio, on_progress)
        # человеческое имя файла: «Название видео.mp4»
        ext = f.path.rsplit(".", 1)[-1]
        job_dir = os.path.join(os.path.dirname(f.path), f"job{job_id}")
        os.makedirs(job_dir, exist_ok=True)
        path = os.path.join(job_dir, f"{nice_name(f.title)}.{ext}")
        os.replace(f.path, path)
        caption = f"🎬 <a href=\"https://www.youtube.com/watch?v={video_id}\">{_esc(f.title)}</a>"
        if f.size <= settings.max_upload_bytes:
            await _status(bot, chat_id, status_message_id, f"⬆️ Отправляю в Telegram ({human_size(f.size)})…")
            media = f"file://{path}" if settings.telegram_api_url else FSInputFile(path)
            file_ids = [await _send_media(bot, chat_id, media, is_audio=f.is_audio, caption=caption, title=f.title,
                                          duration=f.duration, width=f.width, height=f.height)]
        else:
            # Telegram принимает от бота файл до 50 МБ — большое видео режем на части без потери качества
            await _status(bot, chat_id, status_message_id,
                          f"✂️ Файл {human_size(f.size)} — больше, чем Telegram принимает одним куском. Делю на части…")
            parts = await split_media(path, os.path.join(job_dir, "parts"), settings.part_bytes, f.duration, f.is_audio)
            file_ids, n = [], len(parts)
            for i, part in enumerate(parts, 1):
                await _status(bot, chat_id, status_message_id, f"⬆️ Отправляю часть {i} из {n}…")
                named = os.path.join(job_dir, f"{nice_name(f.title)} — часть {i} из {n}.{ext}")
                os.replace(part.path, named)
                file_ids.append(await _send_media(
                    bot, chat_id, FSInputFile(named), is_audio=f.is_audio, caption=f"{caption}\nЧасть {i} из {n}",
                    title=f"{f.title} — часть {i} из {n}", duration=part.duration, width=f.width, height=f.height,
                    silent=i > 1))
                os.remove(named)  # освобождаем диск по ходу отправки
        async with sm() as db:
            db.add(VideoFile(video_id=video_id, quality=quality, audio=audio, is_audio=f.is_audio, size=f.size,
                             file_id=file_ids[0] if len(file_ids) == 1 else json.dumps(file_ids)))
            await db.commit()
        await drop_status()
        await finish(True)
        await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality, bytes=f.size,
                            via_proxy=f.via_proxy, direct_blocked=f.direct_blocked)
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, job_id, chat_id, status_message_id))
        raise
    except DownloadError as e:
        await _status(bot, chat_id, status_message_id, f"❌ {e}")
        await finish(False, repr(e))
        await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality, ok=False,
                            direct_blocked=getattr(e, "direct_blocked", False))
    except Exception as e:  # noqa: BLE001
        log.exception("download %s failed", video_id)
        await _status(bot, chat_id, status_message_id, "❌ Не удалось скачать или отправить видео.")
        await finish(False, repr(e))
    finally:
        if path:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)


async def deep_dive(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str, idx: int,
                    status_message_id: int):
    bot, sm = ctx["bot"], ctx["sessionmaker"]

    async def finish(ok: bool, err: str | None = None, provider: str | None = None):
        async with sm() as db:
            await repo.finish_job(db, job_id, ok, provider, err)
            await db.commit()

    async with sm() as db:
        video = await db.get(Video, video_id)
        summary = load_summary(video.summary if video else None)
        transcript = repo.video_transcript(video)
        cached = await db.get(SectionDeepDive, (video_id, idx))
    if not summary or not transcript or idx >= len(summary["sections"]):
        await _status(bot, chat_id, status_message_id, "❌ Конспект устарел — пришлите ссылку на видео ещё раз.")
        await finish(False, "no summary")
        return
    meta = VideoMeta(video_id, video.title, video.author)
    sec = summary["sections"][idx]
    provider = None
    try:
        plan_key = await _plan_key(ctx, user_id)
        need_rank = ctx["llm"].rank_for(plan_key)
        if cached and cached.data.get("rank", RANK_OWNER) >= need_rank:
            deep = cached.data
        else:
            await _status(bot, chat_id, status_message_id, f"🔍 Разбираю подробно: «{_esc(sec['title'])}»…")
            try:
                llm = ctx["llm"].for_plan(plan_key)
                provider = llm.name
                deep = {**await llm_deep_dive(llm, meta, summary, idx, transcript), "rank": need_rank}
            except LLMError:
                if not cached:
                    raise
                deep = cached.data  # не вышло сделать лучше — отдаём то, что есть
            else:
                async with sm() as db:
                    row = await db.get(SectionDeepDive, (video_id, idx))
                    if row:
                        row.data = deep
                    else:
                        db.add(SectionDeepDive(video_id=video_id, idx=idx, data=deep))
                    await db.commit()
        await send_article(bot, chat_id, render.deep_blocks(meta, summary, sec, idx, deep),
                           render.deep_html(meta, sec, idx, deep),
                           reply_markup=kb.sections_picker(video_id, summary["sections"]))
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass
        await finish(True, provider=provider)
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, job_id, chat_id, status_message_id))
        raise
    except LLMError as e:
        await _status(bot, chat_id, status_message_id, f"❌ Не получилось разобрать часть: {e}")
        await finish(False, repr(e), provider)
    except Exception as e:  # noqa: BLE001
        log.exception("deep dive %s/%s failed", video_id, idx)
        await _status(bot, chat_id, status_message_id, "❌ Не получилось разобрать часть.")
        await finish(False, repr(e), provider)


SELF_TEST_SCHEMA = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}, "word": {"type": "string"}},
    "required": ["ok", "word"],
    "additionalProperties": False,
}


async def self_test(ctx, *, chat_id: int, status_message_id: int):
    """Проверка моделей по кнопке в /admin: тот же способ запроса, каким делаются конспекты."""
    router = ctx["llm"]
    lines = ["🧪 <b>Проверка моделей</b>", ""]
    seen = {}
    for key, title in (("owner", "Ваши конспекты"), ("free", "Бесплатный тариф"), ("premium", "Премиум")):
        started = time.monotonic()
        try:
            llm = router.for_plan(key)
            if llm.name in seen:
                lines.append(f"{seen[llm.name]} {title}: <code>{_esc(llm.name)}</code> — та же модель")
                continue
            out = await asyncio.wait_for(
                llm.complete_json("Отвечай строго по схеме.", "Верни ok=true и word=\"работает\".", SELF_TEST_SCHEMA), 120)
            mark = "✅" if out.get("ok") is True else "⚠️"
            seen[llm.name] = mark
            lines.append(f"{mark} {title}: <code>{_esc(llm.name)}</code> — {time.monotonic() - started:.1f} с")
        except asyncio.TimeoutError:
            lines.append(f"❌ {title}: не ответила за 2 минуты")
        except LLMError as e:
            lines.append(f"❌ {title}: {_esc(str(e))}")
        except Exception as e:  # noqa: BLE001
            log.exception("self test %s failed", key)
            lines.append(f"❌ {title}: {_esc(repr(e)[:200])}")
    lines += ["", "Если всё ✅ — конспекты для пользователей будут работать."]
    await _status(ctx["bot"], chat_id, status_message_id, "\n".join(lines))


def _esc(t: str) -> str:
    import html
    return html.escape(t, quote=True)

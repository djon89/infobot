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
from sqlalchemy import delete, func, select

from app.bot import keyboards as kb
from app.db import repo
from app.db.models import DownloadLog, Job, SectionDeepDive, UserProfile, Video, VideoExtra, VideoFile, utcnow
from app.services.downloader import QUALITY_LABELS, DownloadError, human_size
from app.services.llm.base import LLMError
from app.services.splitter import split_media
from app.services.llm.factory import RANK_OWNER
from app import byo_prompt, captions, library, limits, plans, referrals, render, runtime, texts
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
        video = await db.get(Video, video_id) if summary else None
    if summary:
        username, _ = await referrals.bot_identity(ctx["bot"])
        share = referrals.summary_share_url(username, video_id, user_id, video.title if video else "")
        return kb.summary_actions(video_id, quality, us.audio, share=share)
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


async def _referral_activated(ctx, user_id: int):
    """Приглашённый сделал первый конспект или скачивание — бонус тому, кто его пригласил."""
    try:
        settings = ctx["settings"]
        async with ctx["sessionmaker"]() as db:
            rt = await runtime.load(db, settings)
            res = await referrals.activate(db, settings, rt, user_id)
            await db.commit()
        if res and res[1]:
            inviter, _, total = res
            await ctx["bot"].send_message(inviter, referrals.reward_message(rt, total), reply_markup=kb.invite_button())
    except TelegramAPIError:
        pass  # пригласивший мог заблокировать бота — бонус всё равно начислен
    except Exception:  # noqa: BLE001 — бонус не должен ломать выдачу результата
        log.exception("referral activation failed")


SHARE_FIRST_AT = 3                 # первое напоминание «поделитесь» — после третьего конспекта
SHARE_PAUSE = 3 * 24 * 3600        # и не чаще раза в 3 дня


async def _share_nudge(ctx, user_id: int, chat_id: int, video_id: str, title: str):
    """Иногда после конспекта — предложение отправить его другу (кнопкой, с личной ссылкой) и получить бонусы."""
    try:
        settings = ctx["settings"]
        if user_id in settings.owner_ids:
            return
        async with ctx["sessionmaker"]() as db:
            rt = await runtime.load(db, settings)
            if rt.share_every <= 0:
                return
            done = (await db.execute(select(func.count()).select_from(Job).where(
                Job.user_id == user_id, Job.kind == "youtube_summary", Job.status == "done"))).scalar_one()
            if done < SHARE_FIRST_AT or (done - SHARE_FIRST_AT) % rt.share_every:
                return
            prof = await referrals.profile_tips(db, user_id)
            tips = list(prof.tips or [])
            last = max((int(t[6:]) for t in tips if t.startswith("share:") and t[6:].isdigit()), default=0)
            now = int(time.time())
            if now - last < SHARE_PAUSE:
                return
            prof.tips = [t for t in tips if not t.startswith("share:")] + [f"share:{now}"]
            await db.commit()
        username, _ = await referrals.bot_identity(ctx["bot"])
        if not username:
            return
        await ctx["bot"].send_message(
            chat_id, referrals.share_nudge_text(rt),
            reply_markup=kb.share_nudge(referrals.summary_share_url(username, video_id, user_id, title),
                                        referrals.enabled(rt)))
    except TelegramAPIError:
        pass
    except Exception:  # noqa: BLE001
        log.exception("share nudge failed")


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


async def _send_transcript(bot: Bot, chat_id: int, title: str, data: bytes, filename: str, reply_to: int | None,
                           tag: str | None = None, reply_markup=None):
    """Файл расшифровки + инструкция и промпт для своей нейросети (свёрнутая цитата, копируется нажатием)."""
    caption = byo_prompt.caption_html(title, tag)
    doc = BufferedInputFile(data, filename=filename)
    # если человек удалил своё сообщение со ссылкой — отправляем без «ответа на»
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    if byo_prompt.fits_caption(caption):
        try:
            await bot.send_document(chat_id, doc, caption=caption, reply_parameters=reply, reply_markup=reply_markup)
            return
        except TelegramBadRequest as e:
            log.warning("transcript caption rejected (%s)", e)
            doc = BufferedInputFile(data, filename=filename)
    await bot.send_document(chat_id, doc, caption="📄 Расшифровка" + (f" · 🔖 {tag}" if tag else ""),
                            reply_parameters=reply)
    try:
        await bot.send_message(chat_id, caption, disable_web_page_preview=True, reply_markup=reply_markup)
    except TelegramBadRequest:
        await bot.send_message(chat_id, byo_prompt.INTRO + "\n\n<pre>" + html.escape(byo_prompt.prompt_for(title)) + "</pre>",
                               reply_markup=reply_markup)


async def _get_transcript(ctx, video_id: str):
    """Расшифровка из кэша или с YouTube → (VideoMeta, Transcript)."""
    sm = ctx["sessionmaker"]
    async with sm() as db:
        video = await db.get(Video, video_id)
        transcript = repo.video_transcript(video)
        meta = VideoMeta(video_id, video.title, video.author) if video else None
    if transcript is None:
        if meta is None or meta.title == video_id:
            meta = await fetch_meta(video_id, ctx["settings"].generic_proxy_url or None)
        transcript = await ctx["transcripts"].get(video_id)
        async with sm() as db:
            await repo.save_transcript(db, meta, transcript)
            await db.commit()
    return meta, transcript


def _transcript_file(meta: VideoMeta, transcript) -> tuple[bytes, str]:
    kind = "авто-субтитры" if transcript.is_generated else "субтитры автора"
    header = f"{meta.title}\n{meta.url}\nЯзык: {transcript.language} ({kind})\n\n"
    return (header + transcript.as_timestamped()).encode(), safe_filename(meta.title, "расшифровка.txt")


async def _library_tag(ctx, user_id: int, video_id: str, kind: str, detail: str | None = None) -> str:
    """Отметить в библиотеке, что сделано с видео, и вернуть его номер-хештег (#v012)."""
    async with ctx["sessionmaker"]() as db:
        await library.mark(db, user_id, video_id, kind, detail)
        tag = await library.tag_for(db, user_id, video_id)
        await db.commit()
    return tag


async def make_transcript(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str,
                          status_message_id: int, reply_to: int | None = None):
    """Только расшифровка: файл с текстом видео и таймкодами + промпт для своей нейросети."""
    bot: Bot = ctx["bot"]
    sm = ctx["sessionmaker"]

    async def finish(ok: bool, err: str | None = None):
        async with sm() as db:
            await repo.finish_job(db, job_id, ok, None, err)
            await db.commit()

    try:
        await _status(bot, chat_id, status_message_id, "⏳ Получаю расшифровку…")
        meta, transcript = await _get_transcript(ctx, video_id)
        tag = await _library_tag(ctx, user_id, video_id, "transcript")
        data, name = _transcript_file(meta, transcript)
        st = ctx["settings"]
        async with sm() as db:
            us = await repo.get_user_settings(db, user_id, st.default_quality, st.default_audio)
            quality = plans.cap_quality(await plans.plan_for(db, st, user_id), us.quality)
            has_summary = await library.has(db, user_id, video_id, "summary")
        await _send_transcript(bot, chat_id, meta.title, data, name, reply_to, tag=tag,
                               reply_markup=kb.after_transcript(video_id, quality, us.audio, has_summary))
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass
        await finish(True)
        await _referral_activated(ctx, user_id)
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, job_id, chat_id, status_message_id))
        raise
    except TranscriptError as e:
        await _status(bot, chat_id, status_message_id, f"❌ {e}\nЛимит не потрачен.")
        await finish(False, repr(e))
    except Exception as e:  # noqa: BLE001
        log.exception("transcript job %s failed", job_id)
        await _status(bot, chat_id, status_message_id, "❌ Не получилось получить расшифровку. Попробуйте позже.")
        await finish(False, repr(e))


async def process_youtube(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str,
                          status_message_id: int, reply_to: int | None = None):
    bot: Bot = ctx["bot"]
    sm = ctx["sessionmaker"]
    llm_name = None
    meta = transcript = None

    async def fail(text: str, err: str):
        await _status(bot, chat_id, status_message_id, f"❌ {text}",
                      reply_markup=await _download_kb(ctx, user_id, video_id))
        async with sm() as db:
            await repo.finish_job(db, job_id, False, llm_name, err)
            await db.commit()

    try:
        # 1. Расшифровка (из кэша или с YouTube) — конспект пишется по ней; сам файл присылается отдельной кнопкой
        await _status(bot, chat_id, status_message_id, "⏳ Получаю расшифровку…")
        meta, transcript = await _get_transcript(ctx, video_id)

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

        tag = await _library_tag(ctx, user_id, video_id, "summary")
        await bot.send_document(
            chat_id,
            BufferedInputFile(render.summary_markdown(meta, summary).encode(),
                              filename=safe_filename(meta.title, "конспект.md")),
            caption=f"📝 Конспект файлом · 🔖 {tag}",
        )
        note = " (авто-субтитры)" if transcript.is_generated else ""
        cover = await pick_thumbnail(video_id)
        await send_article(bot, chat_id, render.summary_blocks(meta, summary, note, cover, tag),
                           render.summary_html(meta, summary, tag),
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
        await _referral_activated(ctx, user_id)
        await _share_nudge(ctx, user_id, chat_id, video_id, meta.title)
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, job_id, chat_id, status_message_id))
        raise
    except TranscriptError as e:
        await fail(f"{e}\nВ лимит эта попытка не засчитана — пришлите другую ссылку.", repr(e))
    except LLMError as e:
        # конспект не получился — отдаём хотя бы расшифровку: её можно разобрать в своей нейросети
        sent = False
        if transcript is not None:
            try:
                data, name = _transcript_file(meta, transcript)
                await _send_transcript(bot, chat_id, meta.title, data, name, reply_to)
                sent = True
            except Exception:  # noqa: BLE001
                log.exception("fallback transcript for %s failed", video_id)
        await fail(f"Конспект не получился: {e}" + ("\nПрислал расшифровку — её можно разобрать в своей нейросети "
                                                    "по промпту из подписи." if sent else "")
                   + "\nЛимит не потрачен.", repr(e))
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
                      height: int | None = None, silent: bool = False, fallback_caption: str | None = None) -> str:
    """Отправить видео или аудио и вернуть его file_id. Если Telegram просит подождать — ждём и повторяем.
    Если не принял подпись (слишком длинная, ошибка разметки) — отправляем с запасной, короткой."""
    for attempt in range(4):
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
            if attempt >= 2:
                raise
            await asyncio.sleep(e.retry_after + 1)
        except TelegramBadRequest as e:
            err = str(e).lower()
            if fallback_caption is None or caption == fallback_caption or not any(
                    w in err for w in ("caption", "entit", "parse", "tag")):
                raise
            log.warning("caption rejected (%s), sending a short one", e)
            caption = fallback_caption


async def _mark_download(ctx, user_id: int, video_id: str, quality: str, title: str | None = None,
                         author: str | None = None) -> str | None:
    """Скачанное видео — в библиотеку с отметкой ⬇️ и качеством; вернуть номер-хештег."""
    try:
        async with ctx["sessionmaker"]() as db:
            if title is None and (extra := await db.get(VideoExtra, video_id)):
                title, author = extra.title, extra.author
            await repo.ensure_video(db, video_id, title, author)
            await library.mark(db, user_id, video_id, "download", "звук" if quality == "audio" else
                               QUALITY_LABELS.get(quality, quality))
            tag = await library.tag_for(db, user_id, video_id)
            await db.commit()
        return tag
    except Exception:  # noqa: BLE001 — библиотека не должна мешать отправке видео
        log.exception("library mark for %s failed", video_id)
        return None


async def _captioner(ctx, user_id: int, video_id: str, f=None, tag: str | None = None):
    """Готовит подписи к видео: название, описание, таймкоды, ссылки на конспект и на бота.
    f — только что скачанный файл (его описание и главы сохраняем для повторных отправок из кэша)."""
    settings = ctx["settings"]
    async with ctx["sessionmaker"]() as db:
        extra = await db.get(VideoExtra, video_id)
        if f is not None:
            if extra is None:
                extra = VideoExtra(video_id=video_id)
                db.add(extra)
            extra.title, extra.author = (f.title or "")[:500], (f.author or "")[:200] or None
            extra.description, extra.chapters = (f.description or "")[:5000] or None, f.chapters or []
        video = await db.get(Video, video_id)
        rt = await runtime.load(db, settings)
        await db.commit()
    summary = load_summary(video.summary if video else None)
    title = (extra and extra.title) or (video and video.title) or video_id
    author = (extra and extra.author) or (video and video.author) or None
    # описание: суть из конспекта, если он уже есть, иначе начало описания автора
    desc = captions.short_description(summary.get("tldr") if summary else None, 320) or \
        captions.short_description(extra.description if extra else None)
    # таймкоды: главы автора, иначе разделы конспекта
    chapters = list(extra.chapters or []) if extra else []
    if not chapters and summary:
        chapters = [[int(sec.get("start") or 0), sec.get("title") or ""] for sec in summary.get("sections") or []]
    username, name = await referrals.bot_identity(ctx["bot"])
    url = f"https://www.youtube.com/watch?v={video_id}"

    def make(part: int | None = None, parts: int | None = None, offset: int | None = 0,
             duration: int | None = None) -> str:
        chaps = chapters
        if parts:  # у части свои таймкоды — от её начала; без данных о частях (старый кэш) — без таймкодов
            chaps = captions.chapters_for_part(chapters, offset, duration) if offset is not None else []
        return captions.video_caption(
            title=title, url=url + (f"&t={offset}s" if parts and offset else ""), author=author, description=desc,
            chapters=chaps, summary_link=referrals.summary_link(username, video_id, user_id) if username else None,
            bot_link=referrals.ref_link(username, user_id) if username else None, bot_name=name,
            promo=rt.promo_text, part=part, parts=parts, tag=tag)

    return make, captions.simple_caption(title, url)


async def _captions_or_plain(ctx, user_id: int, video_id: str, f=None, tag: str | None = None):
    """Подпись не должна мешать отправке видео: при любой ошибке — простая подпись с названием."""
    try:
        return await _captioner(ctx, user_id, video_id, f, tag)
    except Exception:  # noqa: BLE001
        log.exception("caption for %s failed", video_id)
        plain = captions.simple_caption(f.title if f else video_id, f"https://www.youtube.com/watch?v={video_id}")
        return (lambda *a, **k: plain), plain


def _cached_parts(file_id: str) -> list[tuple[str, int | None, int | None]]:
    """file_id из кэша → [(file_id, начало части, длительность)]. Старые записи — без начала и длительности."""
    if not file_id.startswith("["):
        return [(file_id, None, None)]
    out = []
    for x in json.loads(file_id):
        out.append((x, None, None) if isinstance(x, str) else (x[0], x[1], x[2]))
    return out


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
        items = _cached_parts(cached.file_id)
        tag = await _mark_download(ctx, user_id, video_id, quality)
        make, short = await _captions_or_plain(ctx, user_id, video_id, tag=tag)
        n = len(items)
        try:
            for i, (fid, start, dur) in enumerate(items, 1):
                caption = make(i, n, start, dur) if n > 1 else make()
                await _send_media(bot, chat_id, fid, is_audio=cached.is_audio, silent=i > 1, caption=caption,
                                  fallback_caption=short + (f"\nЧасть {i} из {n}" if n > 1 else ""))
        except TelegramBadRequest:
            log.warning("cached file_id for %s is invalid, downloading again", video_id)
        else:
            await drop_status()
            await finish(True)
            await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality,
                                bytes=cached.size or 0, cached=True)
            await _referral_activated(ctx, user_id)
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
        tag = await _mark_download(ctx, user_id, video_id, quality, f.title, f.author)
        make, short = await _captions_or_plain(ctx, user_id, video_id, f, tag)
        if f.size <= settings.max_upload_bytes:
            await _status(bot, chat_id, status_message_id, f"⬆️ Отправляю в Telegram ({human_size(f.size)})…")
            media = f"file://{path}" if settings.telegram_api_url else FSInputFile(path)
            stored = await _send_media(bot, chat_id, media, is_audio=f.is_audio, caption=make(), title=f.title,
                                       duration=f.duration, width=f.width, height=f.height, fallback_caption=short)
        else:
            # Telegram принимает от бота файл до 50 МБ — большое видео режем на части без потери качества
            await _status(bot, chat_id, status_message_id,
                          f"✂️ Файл {human_size(f.size)} — больше, чем Telegram принимает одним куском. Делю на части…")
            parts = await split_media(path, os.path.join(job_dir, "parts"), settings.part_bytes, f.duration, f.is_audio)
            sent, n, start = [], len(parts), 0
            for i, part in enumerate(parts, 1):
                await _status(bot, chat_id, status_message_id, f"⬆️ Отправляю часть {i} из {n}…")
                named = os.path.join(job_dir, f"{nice_name(f.title)} — часть {i} из {n}.{ext}")
                os.replace(part.path, named)
                fid = await _send_media(
                    bot, chat_id, FSInputFile(named), is_audio=f.is_audio, caption=make(i, n, start, part.duration),
                    title=f"{f.title} — часть {i} из {n}", duration=part.duration, width=f.width, height=f.height,
                    silent=i > 1, fallback_caption=f"{short}\nЧасть {i} из {n}")
                sent.append([fid, start, part.duration])  # начало части — чтобы из кэша подписать её так же
                start += part.duration
                os.remove(named)  # освобождаем диск по ходу отправки
            stored = json.dumps(sent)
        async with sm() as db:
            db.add(VideoFile(video_id=video_id, quality=quality, audio=audio, is_audio=f.is_audio, size=f.size,
                             file_id=stored))
            await db.commit()
        await drop_status()
        await finish(True)
        await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality, bytes=f.size,
                            via_proxy=f.via_proxy, direct_blocked=f.direct_blocked)
        await _referral_activated(ctx, user_id)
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

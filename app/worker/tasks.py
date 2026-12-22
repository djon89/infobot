import asyncio
import dataclasses
import html
import json
import logging
import os
import shutil
import time
from types import SimpleNamespace

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (BufferedInputFile, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions,
                           ReplyParameters)
from sqlalchemy import delete, func, select

from app.bot import keyboards as kb
from app.db import repo
from app.db.models import (CompareRun, DownloadLog, ExtVideo, Job, SectionDeepDive, User, UserProfile, Video,
                            VideoExtra, VideoFile, utcnow)
from app.services import platforms
from app.services.downloader import (QUALITY_LABELS, DownloadError, check_space, human_size, release_space,
                                     site_name)
from app.services.llm.base import LLMError
from app.services.splitter import split_media
from app.services.llm import catalog
from app.services.llm.factory import RANK_OWNER, use_tiers
from app import byo_prompt, captions, downloads, library, limits, llm_usage, plans, referrals, render, runtime, texts
from app import reading, repair, speech, tips
from app.services.summarizer import deep_dive as llm_deep_dive
from app.services import judge
from app.services.summarizer import is_text as is_text_source
from app.services.summarizer import load_summary, summarize, summarize_text
from app.services.transcript.base import NoTranscript, TranscriptError
from app.services.youtube import VideoMeta, fetch_meta, pick_thumbnail
from app.telegram_format import nice_name, safe_filename, split_message
from app.telegram_send import send_article

log = logging.getLogger(__name__)


async def _status(bot: Bot, chat_id: int, msg_id: int, text: str, reply_markup=None):
    try:
        await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=reply_markup)
    except TelegramBadRequest:
        pass


async def _dl_options(ctx, user_id: int, video_id: str):
    """Вариант скачивания по умолчанию (качество — то, что реально скачается по тарифу; размер; ⚡ если готов)
    и готовые файлы в другом качестве."""
    sizes = await downloads.cached_sizes(ctx.get("redis"), video_id)
    async with ctx["sessionmaker"]() as db:
        return await downloads.options(db, ctx["settings"], user_id, video_id, sizes)


async def _download_kb(ctx, user_id: int, video_id: str, summary: bool = False):
    dl, extras = await _dl_options(ctx, user_id, video_id)
    if summary:
        async with ctx["sessionmaker"]() as db:
            video = await db.get(Video, video_id)
        username, _ = await referrals.bot_identity(ctx["bot"])
        share = referrals.summary_share_url(username, video_id, user_id, video.title if video else "")
        text = str(getattr(video, "transcript_source", "") or "").startswith("text")
        return kb.summary_actions(video_id, dl, extras, share=share, compare=user_id in ctx["settings"].owner_ids,
                                  text=text)
    return kb.video_actions(video_id, dl, extras)


async def _plan_key(ctx, user_id: int) -> str:
    """Ключ модели для конспекта: тариф пользователя, а для владельца и его тестовых аккаунтов — «owner»."""
    async with ctx["sessionmaker"]() as db:
        use_tiers(ctx["llm"], await runtime.load(db, ctx["settings"]))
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
    """Приглашённый обработал первое видео — бонус тому, кто его пригласил."""
    await referrals.notify_first_use(ctx["bot"], ctx["sessionmaker"], ctx["settings"], user_id)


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


async def _cancelled(ctx, task: str, again: dict):
    """Воркер останавливают посреди задачи (обновление бота, таймаут): закончим сами после обновления (app/repair.py),
    а если и повторы не помогли — задача не должна ни висеть «в очереди», ни тратить лимит."""
    if await repair.postpone(ctx, task, RuntimeError("прервано перезапуском"), policy=repair.RESTART, **again):
        return
    job_id, chat_id, status_message_id = again["job_id"], again["chat_id"], again["status_message_id"]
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
    await bot.send_document(chat_id, doc, caption="📄 Текст видео" + (f" · 🔖 {tag}" if tag else ""),
                            reply_parameters=reply)
    try:
        await bot.send_message(chat_id, caption, disable_web_page_preview=True, reply_markup=reply_markup)
    except TelegramBadRequest:
        await bot.send_message(chat_id, byo_prompt.INTRO + "\n\n<pre>" + html.escape(byo_prompt.prompt_for(title)) + "</pre>",
                               reply_markup=reply_markup)


SHORT_TEXT = 3500   # короткую расшифровку (голосовое, рилс) присылаем сообщением, а не файлом


def _say(bot: Bot, chat_id: int, message_id: int):
    """status(text) для долгих шагов: пишет в сообщение о ходе работы."""
    async def say(text: str):
        await _status(bot, chat_id, message_id, text)
    return say


async def _send_short_text(bot: Bot, chat_id: int, meta: VideoMeta, transcript, tag: str | None,
                           reply_to: int | None, markup) -> bool:
    """Короткий текст (голосовое, кружок, рилс) — сразу сообщением: так удобнее, чем открывать файл."""
    body = transcript.plain_text.strip()
    if not body or len(body) > SHORT_TEXT:
        return False
    head = f"📄 <b>{html.escape(meta.title)}</b>" + (f" · 🔖 {tag}" if tag else "")
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    try:
        await bot.send_message(chat_id, f"{head}\n\n{html.escape(body)}", reply_parameters=reply,
                               reply_markup=markup, disable_web_page_preview=True)
        return True
    except TelegramBadRequest:
        return False


async def _get_transcript(ctx, video_id: str, user_id: int | None = None, status=None):
    """Расшифровка → (VideoMeta, Transcript): из кэша, субтитры YouTube или распознавание речи (app/speech.py) —
    если субтитров нет, YouTube их не отдаёт, видео с другой площадки или файл. user_id — для кого: без него
    речь не распознаём (это платно и с потолком длительности по тарифу). status(text) — сообщать о ходе работы."""
    sm = ctx["sessionmaker"]
    async with sm() as db:
        video = await db.get(Video, video_id)
        transcript = repo.video_transcript(video)
        meta = await repo.video_meta(db, video_id, video) if video or platforms.is_ext(video_id) else None
    if transcript is None:
        no_text = None          # пост X: текст временно не прочитать — пробуем как видео, а не вышло — скажем об этом
        if platforms.is_ext(video_id) and reading.is_text_kind(video_id):
            try:
                transcript = await reading.transcript(ctx, video_id, status)   # None — пост X с видео: дальше речь
            except TranscriptError as e:
                if platforms.is_text(video_id) or not e.retry:
                    raise
                no_text = e
        if transcript is not None:
            async with sm() as db:
                meta = await repo.video_meta(db, video_id)      # название — из текста
        elif platforms.is_ext(video_id):
            if user_id is None:
                raise NoTranscript("Текст этого видео можно получить в личке с ботом.")
            if not speech.available(ctx["settings"]):
                raise no_text or NoTranscript("Конспект и текст таких видео пока не делаются: на сервере не включено "
                                              "распознавание речи.")
            try:
                transcript = await speech.transcribe(ctx, video_id, user_id, status)
            except TranscriptError as e:
                if no_text is not None and e.retry is None:
                    raise no_text from e
                raise
            async with sm() as db:
                meta = await repo.video_meta(db, video_id)   # название могло появиться при скачивании звука
        else:
            if meta is None or meta.title == video_id:
                meta = await fetch_meta(video_id, ctx["settings"].generic_proxy_url or None)
            try:
                transcript = await ctx["transcripts"].get(video_id)
            except TranscriptError as e:
                # субтитров нет или их сейчас не отдают (ограничение запросов, сбой) — распознаём речь сами;
                # «видео приватное», «удалено» и т.п. (retry=None) — сразу говорим человеку
                if not (isinstance(e, NoTranscript) or e.retry) or user_id is None \
                        or not speech.available(ctx["settings"]):
                    raise
                log.info("no subtitles for %s (%s) — speech recognition", video_id, e)
                try:
                    transcript = await speech.transcribe(ctx, video_id, user_id, status)
                except speech.TooLong as long:
                    if e.retry:          # субтитры есть, просто сейчас не отдали: дождёмся их, речь распознавать нельзя
                        raise e from long
                    raise
        async with sm() as db:
            await repo.save_transcript(db, meta, transcript)
            await db.commit()
    return meta, transcript


def _source_note(transcript) -> str:
    return repo.source_note(transcript.source, transcript.is_generated)


def _transcript_file(meta: VideoMeta, transcript) -> tuple[bytes, str]:
    header = f"{meta.title}\n" + (f"{meta.url}\n" if meta.url else "") + \
        f"Язык: {transcript.language} ({_source_note(transcript)})\n\n"
    if is_text_source(transcript):
        return (header + "\n\n".join(s.text for s in transcript.segments)).encode(), \
            safe_filename(meta.title, "текст.txt")
    return (header + transcript.as_timestamped()).encode(), safe_filename(meta.title, "текст видео.txt")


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
    again = dict(job_id=job_id, user_id=user_id, chat_id=chat_id, video_id=video_id,
                 status_message_id=status_message_id, reply_to=reply_to)

    async def finish(ok: bool, err: str | None = None):
        async with sm() as db:
            await repo.finish_job(db, job_id, ok, None, err)
            await db.commit()

    try:
        await _status(bot, chat_id, status_message_id, "⏳ Получаю текст видео…")
        meta, transcript = await _get_transcript(ctx, video_id, user_id, _say(bot, chat_id, status_message_id))
        tag = await _library_tag(ctx, user_id, video_id, "transcript")
        data, name = _transcript_file(meta, transcript)
        dl, _ = await _dl_options(ctx, user_id, video_id)
        async with sm() as db:
            has_summary = await library.has(db, user_id, video_id, "summary")
        markup = kb.after_transcript(video_id, dl, has_summary, media=not is_text_source(transcript))
        if not await _send_short_text(bot, chat_id, meta, transcript, tag, reply_to, markup):
            await _send_transcript(bot, chat_id, meta.title, data, name, reply_to, tag=tag, reply_markup=markup)
        await finish(True)      # сразу после отправки: сорвётся что-то дальше — второй раз не присылаем (repair.py)
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass
        await _referral_activated(ctx, user_id)
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, "make_transcript", again))
        raise
    except TranscriptError as e:
        if await repair.postpone(ctx, "make_transcript", e, **again):
            return
        await _status(bot, chat_id, status_message_id, f"❌ {e}\nЛимит не потрачен.")
        await finish(False, repr(e))
    except Exception as e:  # noqa: BLE001
        if await repair.postpone(ctx, "make_transcript", e, **again):
            return
        log.exception("transcript job %s failed", job_id)
        await _status(bot, chat_id, status_message_id, "❌ Не получилось получить текст видео. Попробуйте позже.")
        await finish(False, repr(e))


async def _ensure_summary(ctx, user_id: int, video_id: str, meta: VideoMeta, transcript, used: dict | None = None) -> dict:
    """Конспект из кэша или от модели. Готовый конспект отдаём всем; пересоздаём, только если его делала
    модель слабее, чем положена тарифу. used["llm"] — какой моделью делали (для учёта)."""
    sm = ctx["sessionmaker"]
    plan_key = await _plan_key(ctx, user_id)
    need_rank = ctx["llm"].rank_for(plan_key)
    async with sm() as db:
        video = await db.get(Video, video_id)
        summary = load_summary(video.summary if video else None)
    if summary is None or summary.get("rank", RANK_OWNER) < need_rank:
        try:
            llm = ctx["llm"].for_plan(plan_key)
            if used is not None:
                used["llm"] = llm.name
            with llm_usage.collect() as spent:
                try:
                    fresh = await (summarize_text if is_text_source(transcript) else summarize)(llm, meta, transcript)
                finally:  # токены тратятся и на неудачный ответ — учитываем всё
                    await llm_usage.save_now(sm, spent, "summary", user_id, video_id)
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
    return summary


def _spent(bucket: list[dict]) -> tuple[int, int, float]:
    """(вход, выход, цена по API $) по записям llm_usage одного запроса."""
    return (sum(u["input_tokens"] + u["cache_read"] + u["cache_write"] for u in bucket),
            sum(u["output_tokens"] for u in bucket), sum(u["cost_usd"] for u in bucket))


def _compare_line(title: str, r: dict, model: str = "", rate: float = 0) -> str:
    if r.get("error"):
        return f"❌ <b>{title}</b> — {html.escape(r['error'])[:200]}"
    d = r["summary"]
    def k(n: int) -> str:
        return f"{n / 1000:.1f}".replace(".", ",")
    tokens = f"{k(r['in'])} тыс. → {k(r['out'])} тыс. токенов" if r["in"] else "токены не сообщены"
    usd = f"${r['cost']:.3f}" if r["cost"] >= 0.01 else f"${r['cost']:.4f}"
    rub = f" ≈ {catalog.rub(r['cost'], rate)}" if rate else ""
    cost = (f" · {'OpenRouter' if catalog.is_openrouter(model) else 'по API'} {usd}{rub}" if r["cost"] else "")
    size = f"{len(json.dumps(d, ensure_ascii=False)):,}".replace(",", " ")
    return (f"✅ <b>{title}</b> — {r['sec']:.0f} с · {tokens}{cost} · идей {len(d.get('ideas') or [])}, "
            f"разделов {len(d.get('sections') or [])}, {size} знаков")


async def _summary_by(ctx, model: str, meta, transcript, user_id: int, video_id: str) -> dict:
    """Конспект одной модели для сравнения: {summary | error, sec, in, out, cost}. Общий кэш конспектов не трогает."""
    started = time.monotonic()
    with llm_usage.collect() as spent:
        try:
            r = {"summary": await summarize(ctx["llm"].for_compare(model), meta, transcript)}
        except LLMError as e:
            r = {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            log.exception("compare %s on %s failed", model, video_id)
            r = {"error": type(e).__name__}
        finally:
            await llm_usage.save_now(ctx["sessionmaker"], spent, "compare", user_id, video_id)
    r["sec"] = time.monotonic() - started
    r["in"], r["out"], r["cost"] = _spent(spent)
    return r


async def compare_summaries(ctx, *, user_id: int, chat_id: int, video_id: str, status_message_id: int):
    """«🧪 Сравнить модели» у владельца: один и тот же конспект от каждой модели из /models (Claude и OpenRouter),
    каждый отдельным сообщением с временем, токенами и ценой, и в конце — сводка для сравнения.
    Общий кэш конспектов не трогаем."""
    from aiogram.types import InputRichBlockParagraph, RichTextBold, RichTextItalic
    bot, sm, settings = ctx["bot"], ctx["sessionmaker"], ctx["settings"]
    async with sm() as db:
        rt = await runtime.load(db, settings)
    models = [(m, catalog.title(m)) for m in catalog.models_of(rt)]
    rate = getattr(settings, "usd_rub", 0) or 0
    try:
        meta, transcript = await _get_transcript(ctx, video_id)
    except TranscriptError as e:
        await _status(bot, chat_id, status_message_id, f"❌ {e}")
        return
    except Exception:  # noqa: BLE001
        log.exception("compare: transcript %s failed", video_id)
        await _status(bot, chat_id, status_message_id, "❌ Не получилось получить текст видео.")
        return
    results: dict[str, dict] = {}
    head = f"🧪 <b>Сравнение моделей</b> · «{html.escape(meta.title)}»"

    async def progress():
        lines = [head, ""]
        for model, title in models:
            r = results.get(model)
            lines.append(f"⏳ {title} — пишет…" if r is None else _compare_line(title, r, model, rate))
        await _status(bot, chat_id, status_message_id, "\n".join(lines))

    async def one(model: str, title: str):
        r = await _summary_by(ctx, model, meta, transcript, user_id, video_id)
        results[model] = r
        await progress()
        if r.get("summary"):
            label = _compare_line(title, r, model, rate).replace("<b>", "").replace("</b>", "")
            badge = InputRichBlockParagraph(type="paragraph", text=[
                RichTextBold(type="bold", text=f"🧪 {title}"), " ",
                RichTextItalic(type="italic", text=label.split(" — ", 1)[1])])
            note = " (авто-субтитры)" if transcript.is_generated else ""
            try:
                await send_article(bot, chat_id, [badge, *render.summary_blocks(meta, r["summary"], note, None)],
                                   f"🧪 <b>{title}</b>\n\n" + render.summary_html(meta, r["summary"]))
            except Exception:  # noqa: BLE001
                log.exception("compare: sending %s summary failed", model)

    await progress()
    await asyncio.gather(*(one(m, t) for m, t in models))
    markup = None
    if sum(1 for r in results.values() if r.get("summary")) >= 2:  # есть что сравнивать — сохраняем для судьи
        async with sm() as db:
            run = CompareRun(user_id=user_id, video_id=video_id, results=results)
            db.add(run)
            await db.commit()
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=f"⚖️ Сравнить их — оценит {JUDGE_TITLE}", callback_data=f"cj:{run.id}")]])
    price_note = "Цена Claude — сколько этот конспект стоил бы через API; у вас он идёт по подписке Claude."
    if any(catalog.is_openrouter(m) for m, _ in models):
        price_note += " Цена OpenRouter — настоящая, списана с вашего счёта OpenRouter."
    await bot.send_message(chat_id, "\n".join([
        head, "", *(_compare_line(t, results[m], m, rate) for m, t in models), "",
        "<i>Что сравнить: все ли главные мысли на месте, точны ли таймкоды, нет ли выдуманного, как читается текст. "
        f"{price_note} Какие модели сравнивать — /models</i>"]), reply_markup=markup)


JUDGE_MODEL, JUDGE_TITLE = catalog.JUDGE, catalog.title(catalog.JUDGE)   # судья — сильнейшая модель Claude
MEDALS = ("🥇", "🥈", "🥉")


def _fmt_score(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def _judge_text(meta, ranked: list[dict], verdict: str, history: dict[str, list[float]]) -> str:
    lines = [f"⚖️ <b>Оценка конспектов</b> · «{html.escape(meta.title)}»",
             f"<i>Оценивал {JUDGE_TITLE}. Модели были скрыты под буквами в случайном порядке — он не знал, "
             "где чей текст.</i>", ""]
    for i, r in enumerate(ranked):
        medal = MEDALS[i] if i < len(MEDALS) else "•"
        lines.append(f"{medal} <b>{catalog.title(r['model'])}</b> — {_fmt_score(r['score'])} из 10 · "
                     + ("✅ хватит читателю" if r.get("enough") else "⚠️ читателю не хватит"))
        lines.append(" · ".join(f"{name} {max(1, min(10, int(r.get(k) or 0)))}"
                                for k, (name, _) in judge.CRITERIA.items()))
        for s_ in (r.get("strengths") or [])[:2]:
            lines.append(f"👍 {html.escape(s_)}")
        fabs = r.get("fabrications") or []
        if fabs:
            for f in fabs[:3]:
                at = f" ({render.ts(f['t'])})" if isinstance(f.get("t"), int) else ""
                lines.append(f"❗ Выдумка{at}: {html.escape(f.get('claim', ''))} — {html.escape(f.get('why', ''))}")
            if len(fabs) > 3:
                lines.append(f"❗ …и ещё {len(fabs) - 3}")
        else:
            lines.append("✔️ Выдумок не найдено")
        for o in (r.get("omissions") or [])[:3]:
            lines.append(f"➖ Упустил: {html.escape(o)}")
        lines.append("")
    if verdict:
        lines += [f"<b>Итог:</b> {html.escape(verdict)}", ""]
    if history:
        avg = sorted(((sum(v) / len(v), m, len(v)) for m, v in history.items()), reverse=True)
        n = max(c for _, _, c in avg)
        lines.append(f"📊 За все сравнения ({n} видео): " + " · ".join(
            f"{catalog.title(m)} {_fmt_score(a)}" for a, m, _ in avg))
    lines.append("<i>Баллы: точность 30%, полнота 25%, польза 20%, язык 15%, таймкоды 10%.</i>")
    return "\n".join(lines)


async def _judge_run(ctx, run: CompareRun, meta, transcript) -> tuple[list[dict], dict]:
    """Судья вслепую оценивает конспекты сравнения и сохраняет оценку. → (от лучшего к худшему, ответ судьи).
    ValueError — ответил не по форме; LLMError — модель недоступна."""
    sm = ctx["sessionmaker"]
    done = {m: r["summary"] for m, r in run.results.items() if r.get("summary")}
    mapping = judge.blind(list(done))
    with llm_usage.collect() as spent:
        try:
            result = await ctx["llm"].for_compare(JUDGE_MODEL).complete_json(
                judge.SYSTEM, judge.build_prompt(meta, transcript, {k: done[m] for k, m in mapping.items()}),
                judge.SCHEMA)
        finally:
            await llm_usage.save_now(sm, spent, "judge", run.user_id, run.video_id)
    ranked = judge.reveal(result, mapping)
    if not ranked:
        raise ValueError("judge answered off-schema")
    async with sm() as db:
        row = await db.get(CompareRun, run.id)
        row.judge, row.judge_model = {**result, "mapping": mapping}, JUDGE_MODEL
        await db.commit()
    return ranked, result


async def judge_summaries(ctx, *, run_id: int, chat_id: int, status_message_id: int):
    """«⚖️ Сравнить их»: сильная модель сверяет конспекты с текстом видео и оценивает по критериям."""
    bot, sm = ctx["bot"], ctx["sessionmaker"]
    async with sm() as db:
        run = await db.get(CompareRun, run_id)
        video = await db.get(Video, run.video_id) if run else None
    transcript = repo.video_transcript(video)
    if not run or transcript is None:
        await _status(bot, chat_id, status_message_id, "❌ Сравнение устарело — нажмите «🧪 Сравнить модели» ещё раз.")
        return
    meta = VideoMeta(video.id, video.title, video.author)
    try:
        ranked, result = await _judge_run(ctx, run, meta, transcript)
    except LLMError as e:
        await _status(bot, chat_id, status_message_id, f"❌ Оценка не получилась: {html.escape(str(e))}")
        return
    except ValueError:
        await _status(bot, chat_id, status_message_id, "❌ Оценщик ответил не по форме. Попробуйте ещё раз.")
        return
    except Exception:  # noqa: BLE001
        log.exception("judge %s failed", run_id)
        await _status(bot, chat_id, status_message_id, "❌ Оценка не получилась. Попробуйте ещё раз.")
        return
    async with sm() as db:
        history: dict[str, list[float]] = {}
        for r in (await db.execute(select(CompareRun).where(CompareRun.user_id == run.user_id,
                                                            CompareRun.judge.is_not(None)))).scalars():
            for item in judge.reveal(r.judge, r.judge.get("mapping") or {}):
                history.setdefault(item["model"], []).append(item["score"])
    try:
        await bot.delete_message(chat_id, status_message_id)
    except TelegramBadRequest:
        pass
    for part in split_message(_judge_text(meta, ranked, result.get("verdict", ""), history)):
        await bot.send_message(chat_id, part, disable_web_page_preview=True)


async def bench_models(ctx, *, user_id: int, chat_id: int, video_ids: list[str], status_message_id: int):
    """/bench: каждая модель из /models пишет конспект каждого видео, Opus вслепую оценивает, в конце — сводка
    по моделям и подробный файл (app/bench.py). Видео идут по очереди, модели на одном видео — одновременно."""
    from app import bench
    bot, sm, settings = ctx["bot"], ctx["sessionmaker"], ctx["settings"]
    async with sm() as db:
        rt = await runtime.load(db, settings)
    models = catalog.models_of(rt)
    rate = getattr(settings, "usd_rub", 0) or 0
    videos: list[dict] = []
    n = len(video_ids)
    for i, vid in enumerate(video_ids, 1):
        entry = {"id": vid, "title": vid, "duration": 0}
        videos.append(entry)
        step = f"🧪 <b>Проверка моделей</b> · видео {i} из {n}"
        await _status(bot, chat_id, status_message_id, f"{step}\n📄 Получаю текст видео…")
        try:
            meta, transcript = await _get_transcript(ctx, vid)
        except Exception as e:  # noqa: BLE001
            log.warning("bench: transcript %s failed: %s", vid, e)
            entry["error"] = "не получилось получить текст видео"
            continue
        entry["title"] = meta.title
        entry["duration"] = int(transcript.segments[-1].start) if transcript.segments else 0
        await _status(bot, chat_id, status_message_id,
                      f"{step}: «{_esc(meta.title[:60])}»\n✍️ {len(models)} моделей пишут конспекты…")
        outs = await asyncio.gather(*(_summary_by(ctx, m, meta, transcript, user_id, vid) for m in models))
        entry["results"] = dict(zip(models, outs))
        if sum(1 for r in outs if r.get("summary")) < 2:
            entry["error"] = "меньше двух конспектов — сравнивать нечего"
            continue
        async with sm() as db:
            run = CompareRun(user_id=user_id, video_id=vid, results=entry["results"])
            db.add(run)
            await db.commit()
        await _status(bot, chat_id, status_message_id,
                      f"{step}: «{_esc(meta.title[:60])}»\n⚖️ Оценивает {JUDGE_TITLE}…")
        try:
            entry["ranked"], result = await _judge_run(ctx, run, meta, transcript)
            entry["verdict"] = result.get("verdict", "")
        except Exception as e:  # noqa: BLE001
            log.warning("bench: judge on %s failed: %s", vid, e)
            entry["error"] = "оценка не получилась"
    stats = bench.aggregate(videos, models)
    claude_free = getattr(settings, "llm_provider_owner", "") == "claude_cli"
    try:
        await bot.delete_message(chat_id, status_message_id)
    except TelegramBadRequest:
        pass
    for part in split_message(bench.report_text(videos, stats, rate, claude_free)):
        await bot.send_message(chat_id, part, disable_web_page_preview=True)
    await bot.send_document(chat_id, BufferedInputFile(bench.report_markdown(videos, stats, rate).encode(),
                                                       filename=f"Проверка моделей {utcnow():%Y-%m-%d}.md"),
                            caption="📎 Подробный отчёт: по каждому видео — оценки, выдумки и упущения каждой модели.")


async def process_youtube(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str,
                          status_message_id: int, reply_to: int | None = None):
    bot: Bot = ctx["bot"]
    sm = ctx["sessionmaker"]
    llm_name = None
    meta = transcript = None
    again = dict(job_id=job_id, user_id=user_id, chat_id=chat_id, video_id=video_id,
                 status_message_id=status_message_id, reply_to=reply_to)

    async def fail(text: str, err: str):
        await _status(bot, chat_id, status_message_id, f"❌ {text}",
                      reply_markup=await _download_kb(ctx, user_id, video_id))
        async with sm() as db:
            await repo.finish_job(db, job_id, False, llm_name, err)
            await db.commit()

    try:
        # 1. Расшифровка (из кэша или с YouTube) — конспект пишется по ней; сам файл присылается отдельной кнопкой
        await _status(bot, chat_id, status_message_id, "⏳ Получаю текст видео…")
        meta, transcript = await _get_transcript(ctx, video_id, user_id, _say(bot, chat_id, status_message_id))

        # 2. Конспект (из кэша или от модели)
        await _status(bot, chat_id, status_message_id, texts.WRITING_SUMMARY)
        used = {}
        try:
            summary = await _ensure_summary(ctx, user_id, video_id, meta, transcript, used)
        finally:
            llm_name = used.get("llm")

        tag = await _library_tag(ctx, user_id, video_id, "summary")
        await bot.send_document(
            chat_id,
            BufferedInputFile(render.summary_markdown(meta, summary).encode(),
                              filename=safe_filename(meta.title, "конспект.md")),
            caption=f"📝 Конспект файлом · 🔖 {tag}",
        )
        note = f" ({_source_note(transcript)})" if transcript.is_generated else ""
        cover = None if platforms.is_ext(video_id) else await pick_thumbnail(video_id)
        await send_article(bot, chat_id, render.summary_blocks(meta, summary, note, cover, tag),
                           render.summary_html(meta, summary, tag),
                           reply_markup=await _download_kb(ctx, user_id, video_id, summary=True),
                           reply_to=reply_to)
        async with sm() as db:  # сразу после отправки: сорвётся что-то дальше — второй раз не присылаем (repair.py)
            await repo.finish_job(db, job_id, True, llm_name)
            await db.commit()
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass
        await _first_summary_tip(ctx, user_id, chat_id, video_id)
        await _referral_activated(ctx, user_id)
        await _share_nudge(ctx, user_id, chat_id, video_id, meta.title)
        await tips.maybe_tip(ctx, user_id, chat_id, video_id, "summary")
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, "process_youtube", again))
        raise
    except TranscriptError as e:
        if await repair.postpone(ctx, "process_youtube", e, **again):
            return
        await fail(f"{e}\nВ лимит эта попытка не засчитана — пришлите другую ссылку.", repr(e))
    except LLMError as e:
        if await repair.postpone(ctx, "process_youtube", e, **again):
            return
        # конспект не получился — отдаём хотя бы расшифровку: её можно разобрать в своей нейросети
        sent = False
        if transcript is not None:
            try:
                data, name = _transcript_file(meta, transcript)
                await _send_transcript(bot, chat_id, meta.title, data, name, reply_to)
                sent = True
            except Exception:  # noqa: BLE001
                log.exception("fallback transcript for %s failed", video_id)
        await fail(f"Конспект не получился: {e}" + ("\nПрислал текст видео — его можно разобрать в своей нейросети "
                                                    "по промпту из подписи." if sent else "")
                   + "\nЛимит не потрачен.", repr(e))
    except Exception as e:  # noqa: BLE001
        if await repair.postpone(ctx, "process_youtube", e, **again):
            return
        log.exception("job %s failed", job_id)
        await fail("Что-то пошло не так. Попробуйте ещё раз позже.", repr(e))


async def _log_download(ctx, **kw):
    try:
        async with ctx["sessionmaker"]() as db:
            db.add(DownloadLog(**kw))
            await db.commit()
    except Exception:  # noqa: BLE001 — статистика не должна ломать отправку
        log.exception("download log failed")


async def _source_url(ctx, video_id: str) -> str | None:
    """Ссылка на видео с RuTube, VK или Instagram; у YouTube — None (качаем по номеру)."""
    if not platforms.is_ext(video_id):
        return None
    async with ctx["sessionmaker"]() as db:
        return await platforms.url_of(db, video_id)


class StaleLink(DownloadError):
    def __init__(self):
        super().__init__("Ссылка устарела — пришлите её ещё раз.")


async def _use_size_ratios(ctx) -> None:
    """Поправки к примерным размерам (выучены на прошлых скачиваниях) — загрузчику перед проверкой или скачиванием."""
    try:
        ctx["downloader"].size_ratios = await downloads.size_ratios(ctx.get("redis"))
    except Exception:  # noqa: BLE001 — у подставного загрузчика в тестах может не быть такого поля
        pass


async def _short_is_free(ctx, job_id: int, user_id: int, duration: int | None) -> None:
    """Скачалось короткое видео (до 5 минут), а человек в Премиуме — лимит оно не тратит (если ещё не отмечено)."""
    if not duration or duration > limits.SHORT_SEC:
        return
    try:
        async with ctx["sessionmaker"]() as db:
            plan = await plans.plan_for(db, ctx["settings"], user_id)
            if limits.short_free(plan, duration):
                await limits.mark_uncounted(db, job_id, "short")
                await db.commit()
    except Exception:  # noqa: BLE001 — учёт не должен мешать отправке
        log.exception("short video mark for job %s failed", job_id)


async def _probe(ctx, video_id: str):
    await _use_size_ratios(ctx)
    if not platforms.is_ext(video_id):
        return await ctx["downloader"].probe(video_id)
    url = await _source_url(ctx, video_id)
    if not url:
        raise StaleLink()
    return await ctx["downloader"].probe(video_id, url=url)


async def probe_video(ctx, *, chat_id: int, video_id: str, status_message_id: int,
                      max_quality: str | None = None, hd: bool = False):
    bot: Bot = ctx["bot"]
    try:
        p = await _probe(ctx, video_id)
    except DownloadError as e:
        await _status(bot, chat_id, status_message_id, f"❌ {e}")
        return
    except Exception:  # noqa: BLE001
        log.exception("probe %s failed", video_id)
        await _status(bot, chat_id, status_message_id, "❌ Не удалось получить список качеств.")
        return
    await ctx["redis"].set(downloads.probe_key(video_id), json.dumps(dataclasses.asdict(p)), ex=downloads.PROBE_TTL)
    st = ctx["settings"]
    part = st.max_upload_bytes  # сколько Telegram принимает от бота одним файлом
    text = f"🎚 <b>{_esc(p.title)}</b>\nВыберите качество:"
    if any(part < size <= st.max_download_bytes for size in p.sizes.values()):
        text += (f"\n✂️ — больше {st.file_limit_label}: Telegram не принимает от ботов файлы больше "
                 f"{st.file_limit_label}, поэтому пришлю видео несколькими частями подряд. Качество то же.")
    if any(size > st.max_download_bytes for size in p.sizes.values()):
        text += (f"\nВарианты больше {human_size(st.max_download_bytes)} не показаны — такие большие видео "
                 "бот не скачивает даже частями.")
    if not any(size <= st.max_download_bytes for size in p.sizes.values()):
        await _status(bot, chat_id, status_message_id, f"🎚 <b>{_esc(p.title)}</b>\n"
                      f"Это видео больше {human_size(st.max_download_bytes)} даже в самом низком качестве — "
                      "такое бот не скачивает даже частями.")
        return
    await _status(bot, chat_id, status_message_id, text,
                  reply_markup=kb.quality_picker(video_id, p.sizes, st.max_download_bytes, max_quality, part, hd))


async def _auto_summary(ctx, user_id: int, chat_id: int, video_id: str) -> bool:
    """Пост X без видео (текст или «статья X») — сразу конспект текста. Лимит — как у кнопки «Конспект»;
    если конспектов не осталось — молча оставляем кнопку."""
    settings, sm = ctx["settings"], ctx["sessionmaker"]
    async with sm() as db:
        user = await db.get(User, user_id)
        if user is None:
            return False
        if not await limits.known(db, user_id, "summary", video_id):
            left = await limits.available(db, settings, user_id, "summary")
            if left is not None and left <= 0:
                return False
    from app.bot.handlers import Origin, _enqueue_summary
    bot = ctx["bot"]

    async def reply(text, **kw):
        return await bot.send_message(chat_id, text, **kw)

    async def ack(_text=None):
        return None
    who = SimpleNamespace(id=user.id, username=user.username, first_name=user.first_name,
                          language_code=user.language_code)
    await _enqueue_summary(Origin(who, chat_id, reply, reply, ack, bot), settings, sm, ctx["redis"], video_id)
    return True


async def _x_text_card(ctx, chat_id: int, message_id: int, user_id: int, video_id: str, auto: bool) -> None:
    """В посте X нет видео: карточка «конспект текста» вместо ошибки, а если ссылку только что прислали —
    сразу конспект."""
    async with ctx["sessionmaker"]() as db:
        row = await db.get(ExtVideo, video_id)
    url = row.url if row else ""
    try:
        await ctx["bot"].edit_message_text(
            f"🐦 <b>Пост в X</b>\n{_esc(url)}\n\nВидео в посте нет — 📝 сделаю конспект текста.",
            chat_id=chat_id, message_id=message_id, reply_markup=kb.file_card(video_id),
            link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramAPIError:
        pass
    if auto:
        try:
            await _auto_summary(ctx, user_id, chat_id, video_id)
        except Exception:  # noqa: BLE001 — останется кнопка «Конспект»
            log.exception("auto summary %s failed", video_id)


async def _auto_download(ctx, user_id: int, chat_id: int, video_id: str, dl) -> bool:
    """Короткий ролик по ссылке (рилс, TikTok, мем из X, Shorts) — сразу скачиваем, без выбора качества, чтобы его
    можно было переслать: если файл не больше auto_download_mb МБ. Лимиты — как у кнопки «Скачать»; если скачиваний
    не осталось — молча оставляем карточку (сообщение о лимите на присланную ссылку было бы навязчивым)."""
    settings, sm = ctx["settings"], ctx["sessionmaker"]
    async with sm() as db:
        rt = await runtime.load(db, settings)
        cap = rt.auto_download_mb * 1024 * 1024
        if not cap or not dl.size or dl.size > cap:
            return False
        user = await db.get(User, user_id)
        if user is None:
            return False
        plan = await plans.plan_for(db, settings, user_id, rt)
        free = limits.short_free(plan, await downloads.cached_duration(ctx.get("redis"), video_id))
        reason, note = None, ""
        if not free and not await limits.known(db, user_id, "download", video_id):
            used = await limits.reserve_used(db, user_id, rt.limit_days) if plan.key == "free" else rt.short_free
            per = texts.period(rt.limit_days)
            if used < rt.short_free:       # бесплатный резерв коротких роликов — сверх лимита скачиваний
                reason = limits.RESERVE
                note = (f" · ⚡ короткий ролик — бесплатно, осталось {rt.short_free - used - 1} из "
                        f"{rt.short_free} за {per}")
            else:
                left = await limits.available(db, settings, user_id, "download")
                if left is not None and left <= 0:
                    return False
                if plan.key == "free" and rt.short_free:
                    note = f" · ⚡ короткий ролик — из лимита скачиваний: бесплатные {rt.short_free} за {per} уже скачаны"
    from app.bot.handlers import Origin, _enqueue_download
    bot = ctx["bot"]

    async def reply(text, **kw):
        return await bot.send_message(chat_id, text, **kw)

    async def ack(_text=None):
        return None
    who = SimpleNamespace(id=user.id, username=user.username, first_name=user.first_name,
                          language_code=user.language_code)
    await _enqueue_download(Origin(who, chat_id, reply, reply, ack, bot), settings, sm, ctx["redis"],
                            video_id, "d", "d", free_reason=reason, note=note)
    return True


async def card_sizes(ctx, *, chat_id: int, message_id: int, user_id: int, video_id: str, from_library: bool = False,
                     auto: bool = False):
    """Карточка видео пришла сразу, а размер скачивания узнаём в фоне (yt-dlp, несколько секунд) и дописываем
    на кнопку: «⬇️ Скачать (720p · ~85 МБ)». Не вышло — кнопка остаётся без размера.
    auto — ссылка на ролик (другая площадка или Shorts): если он небольшой, сразу и скачиваем (_auto_download)."""
    sizes = await downloads.cached_sizes(ctx.get("redis"), video_id)
    ext = platforms.is_ext(video_id)
    if sizes is None:
        try:
            p = await _probe(ctx, video_id)
        except Exception as e:  # noqa: BLE001 — видео недоступно, YouTube не ответил и т.п.
            log.info("card sizes for %s: %s", video_id, e)
            if video_id.startswith(".x") and isinstance(e, DownloadError):   # пост X без видео — конспект текста
                await _x_text_card(ctx, chat_id, message_id, user_id, video_id, auto)
                return
            if ext and isinstance(e, DownloadError):   # у других площадок сразу честно говорим, что не скачать
                try:
                    await ctx["bot"].edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
                    await ctx["bot"].send_message(chat_id, f"❌ {_esc(str(e))}", reply_to_message_id=message_id)
                except TelegramAPIError:
                    pass
            return
        sizes = p.sizes
        if ext:
            await _remember_title(ctx, video_id, p.title, p.author)
        try:
            await ctx["redis"].set(downloads.probe_key(video_id), json.dumps(dataclasses.asdict(p)),
                                   ex=downloads.PROBE_TTL)
        except Exception:  # noqa: BLE001
            pass
    async with ctx["sessionmaker"]() as db:
        markup, dl = await downloads.card_markup(db, ctx["settings"], user_id, video_id, sizes, from_library)
        row = await db.get(ExtVideo, video_id) if ext else None
    if ext and row is not None:   # у других площадок дописываем и название видео
        try:
            await ctx["bot"].edit_message_text(
                texts.ext_card(platforms.name_of(video_id), row.url, row.title, row.author), chat_id=chat_id,
                message_id=message_id, reply_markup=markup,
                link_preview_options=LinkPreviewOptions(prefer_small_media=True))
        except TelegramAPIError:
            pass
    elif dl.size:
        try:
            await ctx["bot"].edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=markup)
        except TelegramAPIError:
            pass  # карточку удалили или кнопки уже те же
    if auto:
        try:
            await _auto_download(ctx, user_id, chat_id, video_id, dl)
        except Exception:  # noqa: BLE001 — не вышло сразу — остаётся кнопка «Скачать»
            log.exception("auto download %s failed", video_id)


async def probe_sizes(ctx, *, video_id: str):
    """Размеры качеств для приложения: проверка форматов в фоне, результат — в Redis (как у карточки в чате).
    Не вышло — отметка probe_fail, чтобы приложение не ждало зря."""
    redis = ctx.get("redis")
    if await downloads.cached_sizes(redis, video_id) is not None:
        return
    try:
        p = await _probe(ctx, video_id)
    except Exception as e:  # noqa: BLE001 — видео недоступно, площадка не ответила и т.п.
        log.info("app sizes for %s: %s", video_id, e)
        await redis.set(downloads.probe_fail_key(video_id), "1", ex=600)
        return
    if platforms.is_ext(video_id):
        await _remember_title(ctx, video_id, p.title, p.author)
    await redis.set(downloads.probe_key(video_id), json.dumps(dataclasses.asdict(p)), ex=downloads.PROBE_TTL)


async def resend_ready(ctx, *, user_id: int, chat_id: int, video_id: str, quality: str) -> bool:
    """Прислать заново уже скачанное видео — по file_id: мгновенно, без очереди и без лимита. Это кнопка
    «Видео в чат» в приложении: на старое сообщение в личке с ботом Telegram ссылку дать не позволяет.
    False — готового файла в Telegram нет (или он больше не принимается) — тогда нужно обычное скачивание."""
    other_site = platforms.is_ext(video_id)
    async with ctx["sessionmaker"]() as db:
        f = (await downloads.ready_files(db, video_id)).get(quality)
        tag = None if other_site else await library.tag_for(db, user_id, video_id, create=False)
    if f is None:
        return False
    make, short = await _captions_or_plain(ctx, user_id, video_id, tag=tag)
    items = _cached_parts(f.file_id)
    after = None if platforms.is_file(video_id) else kb.after_video(video_id)   # у других площадок — без «канала»
    n = len(items)
    try:
        for i, (fid, start, dur) in enumerate(items, 1):
            await _send_media(ctx["bot"], chat_id, fid, is_audio=f.is_audio, silent=i > 1,
                              caption=make(i, n, start, dur) if n > 1 else make(),
                              fallback_caption=short + (f"\nЧасть {i} из {n}" if n > 1 else ""),
                              reply_markup=after if i == n else None)
    except TelegramBadRequest:
        log.warning("resend %s: cached file_id is invalid", video_id)
        return False
    return True


async def _remember_title(ctx, video_id: str, title: str | None, author: str | None) -> None:
    try:
        async with ctx["sessionmaker"]() as db:
            row = await db.get(ExtVideo, video_id)
            if row is not None:
                row.title = (title or "")[:500] or row.title
                row.author = (author or "")[:200] or row.author
                await db.commit()
    except Exception:  # noqa: BLE001 — название не должно мешать скачиванию
        log.exception("ext title for %s failed", video_id)


# ---------- прогресс ----------

PROGRESS_EVERY = 4.0                      # как часто обновлять сообщение о прогрессе, секунд
UPLOAD_SPEED_KEY = "stat:upload_bps"      # средняя скорость отправки в Telegram — для оценки прогресса
DEFAULT_UPLOAD_BPS = 10 * 2**20


def progress_bar(frac: float, width: int = 10) -> str:
    n = max(0, min(width, round(frac * width)))
    return "▰" * n + "▱" * (width - n)


def _eta(sec: float) -> str:
    sec = max(1, int(sec))
    return f"{sec} с" if sec < 60 else f"{sec // 60} мин" + (f" {sec % 60} с" if sec < 600 and sec % 60 else "")


class CountingFile(FSInputFile):
    """Файл, который считает отправленные байты: так виден настоящий прогресс отправки."""

    def __init__(self, path: str, on_start, on_chunk, **kw):
        super().__init__(path, **kw)
        self._on_start, self._on_chunk = on_start, on_chunk

    async def read(self, bot):
        self._on_start()  # при повторной попытке счёт этого файла начинается заново
        async for chunk in super().read(bot):
            self._on_chunk(len(chunk))
            yield chunk


class UploadProgress:
    """Сообщение «⬆️ Отправляю в Telegram» с полосой прогресса, обновляется раз в несколько секунд.

    Через обычный Bot API файл уходит от нас частями — прогресс точный. Через свой сервер Bot API (видео до 2 ГБ)
    файл передаётся по пути на диске, и сколько уже ушло, сервер не сообщает: тогда прогресс оценивается
    по средней скорости прошлых отправок и помечается «~»."""

    def __init__(self, ctx, chat_id: int | None, message_id: int | None, total: int, estimate: bool, show=None):
        self.ctx, self.chat_id, self.message_id, self.total, self.estimate = ctx, chat_id, message_id, total, estimate
        # show(text) — как показать прогресс; по умолчанию правим сообщение о статусе в чате
        self.show = show or (lambda text: _status(ctx["bot"], chat_id, message_id, text))
        self.base = 0          # байты уже отправленных частей
        self.current = 0       # байты текущего файла
        self.part = ""         # «часть 2 из 4»
        self.speed = DEFAULT_UPLOAD_BPS
        self.started = time.monotonic()
        self._task = None

    def file(self, path: str):
        def start():
            self.current = 0

        def chunk(n: int):
            self.current += n
        return CountingFile(path, start, chunk)

    def part_done(self, size: int):
        self.base += size
        self.current = 0

    def text(self) -> str:
        head = f"⬆️ Отправляю в Telegram · {human_size(self.total)}" + (f" · {self.part}" if self.part else "")
        elapsed = time.monotonic() - self.started
        if self.estimate:
            frac = elapsed * self.speed / max(1, self.total)
            if frac >= 0.95:
                return f"{head}\n{progress_bar(0.95)} почти готово…"
            left = (self.total - elapsed * self.speed) / self.speed
            return f"{head}\n{progress_bar(frac)} ~{int(frac * 100)}% · осталось ~{_eta(left)}"
        done = min(self.total, self.base + self.current)
        frac = done / max(1, self.total)
        line = f"{progress_bar(frac)} {int(frac * 100)}% · {human_size(done)} из {human_size(self.total)}"
        if done and elapsed > 2 and frac < 1:
            line += f" · осталось ~{_eta((self.total - done) / (done / elapsed))}"
        return f"{head}\n{line}"

    async def _loop(self):
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            await self.show(self.text())

    async def __aenter__(self):
        if self.estimate:
            try:
                raw = await self.ctx["redis"].get(UPLOAD_SPEED_KEY)
                self.speed = float(raw) if isinstance(raw, (bytes, str)) and float(raw) > 0 else self.speed
            except Exception:  # noqa: BLE001
                pass
        await self.show(self.text())
        self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        elapsed = time.monotonic() - self.started
        if exc_type is None and self.estimate and self.total >= 20 * 2**20 and elapsed > 1:
            try:  # запоминаем скорость, чтобы следующая оценка была точнее
                speed = self.total / elapsed
                if self.speed != DEFAULT_UPLOAD_BPS:
                    speed = (speed + self.speed) / 2
                await self.ctx["redis"].set(UPLOAD_SPEED_KEY, str(int(speed)))
            except Exception:  # noqa: BLE001
                pass
        return False


async def _send_media(bot: Bot, chat_id: int, media, **kw) -> str:
    """Отправить видео или аудио и вернуть его file_id."""
    return (await _send_media_msg(bot, chat_id, media, **kw))[0]


async def _send_media_msg(bot: Bot, chat_id: int, media, *, is_audio: bool, caption: str | None = None,
                          title: str | None = None, duration: int | None = None, width: int | None = None,
                          height: int | None = None, silent: bool = False,
                          fallback_caption: str | None = None, reply_markup=None) -> tuple[str, object]:
    """Отправить видео или аудио и вернуть его file_id. Если Telegram просит подождать — ждём и повторяем.
    Если не принял подпись (слишком длинная, ошибка разметки) — отправляем с запасной, короткой."""
    for attempt in range(4):
        try:
            if is_audio:
                msg = await bot.send_audio(chat_id, media, caption=caption, title=title, duration=duration or None,
                                           request_timeout=3600, disable_notification=silent, reply_markup=reply_markup)
                return (msg.audio or msg.document).file_id, msg
            msg = await bot.send_video(chat_id, media, caption=caption, supports_streaming=True,
                                       width=width, height=height, duration=duration or None,
                                       request_timeout=3600, disable_notification=silent, reply_markup=reply_markup)
            return (msg.video or msg.document).file_id, msg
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
    username, name = await referrals.bot_identity(ctx["bot"])
    return captions.maker(video_id, extra, video, rt.promo_text, username, name, user_id, tag)


async def _ext_captioner(ctx, user_id: int, video_id: str, f=None):
    """Подпись к видео с RuTube, VK или Instagram: название (ссылка на оригинал), автор, описание и строка о боте."""
    if f is not None:
        await _remember_title(ctx, video_id, f.title, f.author)
    async with ctx["sessionmaker"]() as db:
        row = await db.get(ExtVideo, video_id)
        rt = await runtime.load(db, ctx["settings"])
    username, name = await referrals.bot_identity(ctx["bot"])
    title = (row and row.title) or (f and f.title) or f"Видео · {platforms.name_of(video_id)}"
    url = row.url if row else ""
    author = (row and row.author) or (f and f.author) or None
    desc = captions.short_description(f.description if f else None)
    bot_link = referrals.ref_link(username, user_id) if username else None

    def make(part: int | None = None, parts: int | None = None, offset: int | None = 0,
             duration: int | None = None) -> str:
        return captions.video_caption(title=title, url=url, author=author, description=desc, bot_link=bot_link,
                                      bot_name=name, promo=rt.promo_text, part=part, parts=parts)
    return make, captions.simple_caption(title, url)


async def _captions_or_plain(ctx, user_id: int, video_id: str, f=None, tag: str | None = None):
    """Подпись не должна мешать отправке видео: при любой ошибке — простая подпись с названием."""
    try:
        if platforms.is_ext(video_id):
            return await _ext_captioner(ctx, user_id, video_id, f)
        return await _captioner(ctx, user_id, video_id, f, tag)
    except Exception:  # noqa: BLE001
        log.exception("caption for %s failed", video_id)
        plain = (html.escape((f.title if f else "") or "Видео") if platforms.is_ext(video_id) else
                 captions.simple_caption(f.title if f else video_id, f"https://www.youtube.com/watch?v={video_id}"))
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
    other_site = platforms.is_ext(video_id)   # RuTube, VK, Instagram: без библиотеки и кнопки «Конспект»
    again = dict(job_id=job_id, user_id=user_id, chat_id=chat_id, video_id=video_id, quality=quality, audio=audio,
                 status_message_id=status_message_id)
    site = platforms.name_of(video_id)
    after = None if platforms.is_file(video_id) else kb.after_video(video_id)   # у других площадок — без «канала»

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
        tag = None if other_site else await _mark_download(ctx, user_id, video_id, quality)
        make, short = await _captions_or_plain(ctx, user_id, video_id, tag=tag)
        n = len(items)
        try:
            for i, (fid, start, dur) in enumerate(items, 1):
                caption = make(i, n, start, dur) if n > 1 else make()
                await _send_media(bot, chat_id, fid, is_audio=cached.is_audio, silent=i > 1, caption=caption,
                                  fallback_caption=short + (f"\nЧасть {i} из {n}" if n > 1 else ""),
                                  reply_markup=after if i == n else None)
        except TelegramBadRequest:
            log.warning("cached file_id for %s is invalid, downloading again", video_id)
        else:
            await finish(True)
            await drop_status()
            await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality,
                                bytes=cached.size or 0, cached=True)
            await _referral_activated(ctx, user_id)
            await tips.maybe_tip(ctx, user_id, chat_id, video_id, "download")
            return

    # 2. Скачиваем с прогрессом
    loop = asyncio.get_running_loop()
    last = {"t": 0.0}

    def on_progress(done: int, total: int):
        now = time.monotonic()
        if now - last["t"] < 4 or not total:
            return
        last["t"] = now
        frac = min(0.99, done / total)
        text = (f"⬇️ Скачиваю с {site} · {label}\n"
                f"{progress_bar(frac)} {int(frac * 100)}% · {human_size(done)} из ~{human_size(total)}")
        asyncio.run_coroutine_threadsafe(_status(bot, chat_id, status_message_id, text), loop)

    await _status(bot, chat_id, status_message_id, f"⬇️ Скачиваю ({label})…")
    path = None
    url = None
    f = None
    try:
        await _use_size_ratios(ctx)
        if other_site:
            url = await _source_url(ctx, video_id)
            if not url:
                raise StaleLink()
            f = await ctx["downloader"].download(video_id, quality, audio, on_progress, url=url)
        else:
            f = await ctx["downloader"].download(video_id, quality, audio, on_progress)
        await _short_is_free(ctx, job_id, user_id, f.duration)
        learned = await downloads.learn_size(ctx.get("redis"), site_name(url), f)   # уточняем поправку к оценкам
        log.info("size of %s %s: estimate exact=%s approx=%s, real=%s, ratio now %s",
                 video_id, quality, getattr(f, "est_exact", 0), getattr(f, "est_approx", {}), f.size, learned)
        # человеческое имя файла: «Название видео.mp4»
        ext = f.path.rsplit(".", 1)[-1]
        job_dir = os.path.join(os.path.dirname(f.path), f"job{job_id}")
        os.makedirs(job_dir, exist_ok=True)
        path = os.path.join(job_dir, f"{nice_name(f.title)}.{ext}")
        os.replace(f.path, path)
        tag = None if other_site else await _mark_download(ctx, user_id, video_id, quality, f.title, f.author)
        make, short = await _captions_or_plain(ctx, user_id, video_id, f, tag)
        if f.size <= settings.max_upload_bytes:
            local = bool(settings.telegram_api_url)
            async with UploadProgress(ctx, chat_id, status_message_id, f.size, estimate=local) as up:
                media = f"file://{path}" if local else up.file(path)
                stored = await _send_media(bot, chat_id, media, is_audio=f.is_audio, caption=make(), title=f.title,
                                           duration=f.duration, width=f.width, height=f.height, fallback_caption=short,
                                           reply_markup=after)
        else:
            # Telegram принимает от бота файл до 50 МБ (со своим сервером Bot API — до 2 ГБ):
            # большое видео режем на части без перекодирования и без потери качества
            await _status(bot, chat_id, status_message_id,
                          f"✂️ Видео весит {human_size(f.size)}, а Telegram принимает от ботов файлы до "
                          f"{settings.file_limit_label} — это его ограничение. Делю видео на части, качество то же…")
            check_space(job_dir, f.size * 1.1, own=getattr(f, "reserved", 0))
            parts = await split_media(path, os.path.join(job_dir, "parts"), settings.part_bytes, f.duration, f.is_audio)
            sent, n, start = [], len(parts), 0
            local = bool(settings.telegram_api_url)
            async with UploadProgress(ctx, chat_id, status_message_id, sum(p.size for p in parts), estimate=local) as up:
                for i, part in enumerate(parts, 1):
                    up.part = f"часть {i} из {n}"
                    named = os.path.join(job_dir, f"{nice_name(f.title)} — часть {i} из {n}.{ext}")
                    os.replace(part.path, named)
                    fid = await _send_media(
                        bot, chat_id, f"file://{named}" if local else up.file(named), is_audio=f.is_audio,
                        caption=make(i, n, start, part.duration),
                        title=f"{f.title} — часть {i} из {n}", duration=part.duration, width=f.width, height=f.height,
                        silent=i > 1, fallback_caption=f"{short}\nЧасть {i} из {n}",
                        reply_markup=after if i == n else None)
                    up.part_done(part.size)
                    sent.append([fid, start, part.duration])  # начало части — чтобы из кэша подписать её так же
                    start += part.duration
                    os.remove(named)  # освобождаем диск по ходу отправки
            stored = json.dumps(sent)
        await finish(True)      # сразу после отправки: сорвётся что-то дальше — второй раз не присылаем (repair.py)
        async with sm() as db:
            db.add(VideoFile(video_id=video_id, quality=quality, audio=audio, is_audio=f.is_audio, size=f.size,
                             file_id=stored))
            await db.commit()
        await drop_status()
        await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality, bytes=f.size,
                            via_proxy=f.via_proxy, direct_blocked=f.direct_blocked)
        await _referral_activated(ctx, user_id)
        await tips.maybe_tip(ctx, user_id, chat_id, video_id, "download")
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, "download_video", again))
        raise
    except DownloadError as e:
        await _log_download(ctx, user_id=user_id, video_id=video_id, quality=quality, ok=False,
                            direct_blocked=getattr(e, "direct_blocked", False))
        if await repair.postpone(ctx, "download_video", e, **again):
            return
        await _status(bot, chat_id, status_message_id, f"❌ {e}")
        await finish(False, repr(e))
    except Exception as e:  # noqa: BLE001
        if await repair.postpone(ctx, "download_video", e, **again):
            return
        log.exception("download %s failed", video_id)
        await _status(bot, chat_id, status_message_id, "❌ Не удалось скачать или отправить видео.")
        await finish(False, repr(e))
    finally:
        if path:
            shutil.rmtree(os.path.dirname(path), ignore_errors=True)
        release_space(getattr(f, "reserved", 0) or 0)   # место на диске больше не нужно этому скачиванию


async def deep_dive(ctx, *, job_id: int, user_id: int, chat_id: int, video_id: str, idx: int,
                    status_message_id: int):
    bot, sm = ctx["bot"], ctx["sessionmaker"]
    again = dict(job_id=job_id, user_id=user_id, chat_id=chat_id, video_id=video_id, idx=idx,
                 status_message_id=status_message_id)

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
    async with sm() as db:
        meta = await repo.video_meta(db, video_id, video)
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
                with llm_usage.collect() as spent:
                    try:
                        deep = {**await llm_deep_dive(llm, meta, summary, idx, transcript), "rank": need_rank}
                    finally:
                        await llm_usage.save_now(sm, spent, "deep", user_id, video_id)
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
        await finish(True, provider=provider)
        try:
            await bot.delete_message(chat_id, status_message_id)
        except TelegramBadRequest:
            pass
    except asyncio.CancelledError:
        await asyncio.shield(_cancelled(ctx, "deep_dive", again))
        raise
    except LLMError as e:
        if await repair.postpone(ctx, "deep_dive", e, **again):
            return
        await _status(bot, chat_id, status_message_id, f"❌ Не получилось разобрать часть: {e}")
        await finish(False, repr(e), provider)
    except Exception as e:  # noqa: BLE001
        if await repair.postpone(ctx, "deep_dive", e, **again):
            return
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
    router, settings = ctx["llm"], ctx.get("settings")
    lines = ["🧪 <b>Проверка моделей</b>", ""]
    seen = {}

    async def probe(get_llm, title: str):
        started = time.monotonic()
        try:
            llm = get_llm()
            if llm.name in seen:
                lines.append(f"{seen[llm.name]} {title}: <code>{_esc(llm.name)}</code> — та же модель")
                return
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
            log.exception("self test %s failed", title)
            lines.append(f"❌ {title}: {_esc(repr(e)[:200])}")

    if settings is not None:
        async with ctx["sessionmaker"]() as db:
            use_tiers(ctx["llm"], await runtime.load(db, settings))
    for key, title in (("owner", "Ваши конспекты"), ("free", "Бесплатный тариф"), ("premium", "Премиум")):
        await probe(lambda key=key: router.for_plan(key), title)
    if settings is not None and not getattr(settings, "openrouter_api_key", None):
        lines.append("ℹ️ Ключ OpenRouter: бот его не видит. Если вы его добавляли — повторите "
                     "<code>bash deploy/setenv.sh OPENROUTER_API_KEY</code>: скрипт покажет, что сохранил")
    if settings is not None and getattr(settings, "openrouter_api_key", None):
        async with ctx["sessionmaker"]() as db:
            rt = await runtime.load(db, settings)
        picked = [m for m in catalog.models_of(rt) if catalog.is_openrouter(m)]
        if picked:   # ключ OpenRouter проверяем на первой выбранной модели — запрос стоит доли копейки
            await probe(lambda: router.for_compare(picked[0]), f"OpenRouter ({catalog.title(picked[0])})")
        else:
            lines.append("ℹ️ OpenRouter: ключ есть, модели для сравнения не выбраны — /models")
    lines += ["", "Если всё ✅ — конспекты для пользователей будут работать."]
    await _status(ctx["bot"], chat_id, status_message_id, "\n".join(lines))


def _esc(t: str) -> str:
    import html
    return html.escape(t, quote=True)

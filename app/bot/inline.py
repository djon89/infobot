"""Бот в чужих чатах — там, где люди переписываются между собой.

1. Inline-режим: в любом чате пишут «@бот ссылка» — во всплывающем списке «📝 Конспект» и «⬇️ Видео».
   Просто «@бот» — последние конспекты из своей библиотеки, чтобы поделиться ими в разговоре.
2. Гостевой режим (Bot API 10.5): бота зовут через @ в чате, где его нет, — в сообщении со ссылкой или ответом
   на сообщение со ссылкой. «@бот конспект» или «@бот скачай» — сразу делает; просто «@бот» — карточка с кнопками.

Ответ — сообщение «через бота». Если результата ещё нет, в нём «⏳ готовлю…», а задача в воркере потом подменяет
его конспектом или видео (app/worker/inline_tasks.py). Лимит считается у того, кто позвал бота или нажал кнопку.
"""
import asyncio
import html
import logging
import re
from dataclasses import dataclass

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (CallbackQuery, ChosenInlineResult, InlineQuery, InlineQueryResultArticle,
                           InlineQueryResultCachedAudio, InlineQueryResultCachedVideo, InlineQueryResultsButton,
                           InputRichMessageContent, InputTextMessageContent, LinkPreviewOptions, Message)
from arq.connections import ArqRedis
from sqlalchemy import select

from app import captions, downloads, inline_msgs, library, limits, referrals, runtime
from app import queue as jobq
from app.bot import keyboards as kb
from app.config import DOWNLOAD_QUEUE, Settings
from app.db import repo
from app.db.models import LibraryItem, LibraryMark, Video, VideoExtra, VideoFile
from app.services.summarizer import load_summary
from app.services.youtube import VideoMeta, extract_video_ids, fetch_meta

log = logging.getLogger(__name__)
router = Router()

SUMMARY_WORDS = ("конспект", "кратко", "коротко", "суть", "пересказ", "о чём", "о чем", "summary", "tldr", "tl;dr")
DOWNLOAD_WORDS = ("скач", "загруз", "видео", "download", "mp4", "сохрани")
HELP_BUTTON = InlineQueryResultsButton(text="Как это работает — открыть бота", start_parameter="inline")
GUEST_HELP = ("Пришлите ссылку на YouTube-видео вместе с упоминанием бота — или ответьте упоминанием на сообщение "
              "со ссылкой. Можно сразу сказать, что нужно: «конспект» или «скачай».")


# ---------- что в сообщении ----------

def _texts(m: Message | None) -> list[str]:
    if m is None:
        return []
    out = [m.text or m.caption or ""]
    out += [e.url for e in (m.entities or m.caption_entities or []) if getattr(e, "url", None)]
    return out


def links_in(m: Message) -> list[str]:
    """id YouTube-видео: в самом сообщении, в сообщении, на которое отвечают, и в цитате."""
    quote = getattr(m, "quote", None)
    external = getattr(m, "external_reply", None)
    texts = _texts(m) + _texts(m.reply_to_message) + ([quote.text] if quote and quote.text else [])
    if external and getattr(external, "link_preview_options", None) and external.link_preview_options.url:
        texts.append(external.link_preview_options.url)
    ids: list[str] = []
    for t in texts:
        for vid in extract_video_ids(t or ""):
            if vid not in ids:
                ids.append(vid)
    return ids


def wanted(text: str | None) -> str | None:
    """Что просят словами: 's' — конспект, 'd' — скачать, None — не сказали (покажем карточку с кнопками).
    Ссылки и упоминания не учитываем: «видео» в адресе или в имени бота — не просьба скачать."""
    t = re.sub(r"(https?://|www\.)\S+|@\w+", " ", (text or "").lower())
    if any(w in t for w in SUMMARY_WORDS):
        return "s"
    if any(w in t for w in DOWNLOAD_WORDS):
        return "d"
    return None


# ---------- что можно предложить ----------

WHAT_BUCKET = {"s": "summary", "d": "download"}

@dataclass
class Offer:
    vid: str
    meta: VideoMeta
    summary: dict | None
    is_generated: bool
    allowed: dict[str, bool]       # {"s": конспект, "d": скачивание} — лимит позволяет или видео уже было
    dl: downloads.DlOption
    ready_file: VideoFile | None   # готовый файл в нужном качестве (один, не частями)
    caption: str


async def _offer(bot, settings: Settings, sessionmaker, user, vid: str, redis=None) -> Offer:
    sizes = await downloads.cached_sizes(redis, vid)
    username, name = await referrals.bot_identity(bot)
    async with sessionmaker() as s:
        await repo.upsert_user(s, user)
        v = await s.get(Video, vid)
        ex = await s.get(VideoExtra, vid)
        rt = await runtime.load(s, settings)
        u = await limits.usage(s, settings, user.id, rt)
        allowed = {what: (u.total_left(bucket) is None or u.total_left(bucket) > 0
                          or await limits.known(s, user.id, bucket, vid))
                   for what, bucket in WHAT_BUCKET.items()}
        dl, _ = await downloads.options(s, settings, user.id, vid, sizes)
        ready = await repo.find_video_file(s, vid, dl.quality, dl.audio) if dl.cached else None
        await s.commit()
    if ready and ready.file_id.startswith("["):
        ready = None  # частями — в одно сообщение не поместить
    title = (v and v.title != vid and v.title) or (ex and ex.title) or None
    author = (v and v.author) or (ex and ex.author) or None
    if not title:
        try:
            m = await asyncio.wait_for(fetch_meta(vid, settings.generic_proxy_url or None), 3)
            title, author = (m.title if m.title != vid else None), m.author
        except Exception:  # noqa: BLE001
            pass
    make, _ = captions.maker(vid, ex, v, rt.promo_text, username, name, user.id)
    return Offer(vid, VideoMeta(vid, title or "Видео на YouTube", author), load_summary(v.summary if v else None),
                 bool(v and v.is_generated), allowed, dl, ready, make())


def _who(user) -> str:
    return user.first_name or (f"@{user.username}" if user.username else "вас")


def _summary_result(o: Offer, url: str | None, rid: str, rich: bool = True) -> InlineQueryResultArticle:
    content = (InputRichMessageContent(rich_message=inline_msgs.summary_rich(o.meta, o.summary, o.is_generated))
               if rich else InputTextMessageContent(message_text=inline_msgs.summary_html(o.meta, o.summary),
                                                    link_preview_options=LinkPreviewOptions(is_disabled=True)))
    return InlineQueryResultArticle(id=rid, title=f"📝 Конспект: {o.meta.title}"[:120],
                                    description=(o.summary.get("tldr") or "")[:200], thumbnail_url=inline_msgs.thumb(o.vid),
                                    input_message_content=content, reply_markup=kb.inline_summary(o.vid, url))


def _ready_video_result(o: Offer, url: str | None):
    rid, title = f"cv:{o.vid}:{o.dl.quality}:{o.dl.audio[:12]}", f"⚡ Видео {o.dl.label()} — готово, придёт сразу"
    if o.ready_file.is_audio:
        return InlineQueryResultCachedAudio(id=rid, audio_file_id=o.ready_file.file_id, caption=o.caption,
                                            reply_markup=kb.inline_video(o.vid, url))
    return InlineQueryResultCachedVideo(id=rid, video_file_id=o.ready_file.file_id, title=title, caption=o.caption,
                                        description=o.meta.title, reply_markup=kb.inline_video(o.vid, url))


def _waiting_result(o: Offer, what: str, url: str | None) -> InlineQueryResultArticle:
    if what == "s":
        rid, title, desc = f"s:{o.vid}", "📝 Сделать конспект", "Главные идеи и таймкоды — за 1–3 минуты"
    else:
        rid = f"d:{o.vid}:{o.dl.quality}:{o.dl.audio[:12]}"
        title, desc = f"⬇️ Видео {o.dl.label()}", "Скачаю и пришлю в этот чат"
    return InlineQueryResultArticle(id=rid, title=title, description=desc, thumbnail_url=inline_msgs.thumb(o.vid),
                                    input_message_content=InputTextMessageContent(
                                        message_text=inline_msgs.waiting(what, o.meta.title)),
                                    reply_markup=kb.inline_wait(url))


def _limit_result(o: Offer, user, url: str | None, what: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=f"lim:{what}:{o.vid}", title=f"⏳ Лимит {inline_msgs.LIMIT_WHAT[what]} на этой неделе закончился",
        description="Уже сделанное по-прежнему доступно. Подробнее — в боте",
        input_message_content=InputTextMessageContent(message_text=inline_msgs.limit_text(_who(user), what)),
        reply_markup=kb.inline_video(o.vid, url))


# ---------- учёт и запуск ----------

async def _use(bot, settings: Settings, sessionmaker, user, vid: str, what: str, dl=None) -> limits.Denied | None:
    """Готовый конспект или файл ушёл в чат — учесть как обработку видео (лимит, библиотека, приглашения)."""
    async with sessionmaker() as s:
        await repo.upsert_user(s, user)
        if d := await limits.reserve(s, settings, user.id, WHAT_BUCKET[what], vid):
            await s.commit()
            return d
        target = vid if what == "s" else f"{vid}:{dl.quality}:{dl.audio}"
        job = await repo.create_job(s, user.id, target, kind="youtube_summary" if what == "s" else "youtube_video")
        await repo.finish_job(s, job.id, True)
        if what == "d":
            ex = await s.get(VideoExtra, vid)
            await repo.ensure_video(s, vid, ex.title if ex else None, ex.author if ex else None)
        await library.mark(s, user.id, vid, "summary" if what == "s" else "download",
                           None if what == "s" else ("звук" if dl.quality == "audio" else dl.label().split(" · ")[0]))
        await s.commit()
    await referrals.notify_first_use(bot, sessionmaker, settings, user.id)
    return None


async def _start_job(bot, settings: Settings, sessionmaker, arq, user, vid: str, what: str, inline_id: str,
                     dl=None) -> bool:
    """Конспекта или файла ещё нет — поставить задачу; воркер подменит сообщение «⏳ готовлю…» результатом."""
    username, _ = await referrals.bot_identity(bot)
    url = inline_msgs.open_url(username, vid, user.id)
    async with sessionmaker() as s:
        await repo.upsert_user(s, user)
        if await limits.reserve(s, settings, user.id, WHAT_BUCKET[what], vid):
            await s.commit()
            await inline_msgs.edit_text(bot, inline_id, inline_msgs.limit_text(_who(user), what),
                                        kb.inline_video(vid, url))
            return False
        target = vid if what == "s" else f"{vid}:{dl.quality}:{dl.audio}"
        job = await repo.create_job(s, user.id, target, kind="youtube_summary" if what == "s" else "youtube_video")
        first = jobq.priority_kw(await jobq.has_priority(s, settings, user.id))   # Премиум — без очереди
        await s.commit()
    try:
        if what == "s":
            await arq.enqueue_job("inline_summary", job_id=job.id, user_id=user.id, video_id=vid,
                                  inline_message_id=inline_id, **first)
        else:
            await arq.enqueue_job("inline_download", _queue_name=DOWNLOAD_QUEUE, job_id=job.id, user_id=user.id,
                                  video_id=vid, quality=dl.quality, audio=dl.audio, inline_message_id=inline_id,
                                  **first)
    except Exception:  # noqa: BLE001
        log.exception("cannot enqueue inline job")
        async with sessionmaker() as s:
            await repo.finish_job(s, job.id, False, None, "не удалось поставить в очередь")
            await s.commit()
        await inline_msgs.edit_text(bot, inline_id, "❌ Не получилось начать. Попробуйте ещё раз через минуту.", None)
        return False
    return True


# ---------- inline-режим: «@бот ссылка» ----------

async def _recent(bot, settings: Settings, sessionmaker, user, username: str, rich: bool = True, n: int = 5) -> list:
    """Пустой запрос «@бот» — последние свои конспекты, чтобы поделиться ими в разговоре."""
    async with sessionmaker() as s:
        rows = (await s.execute(
            select(Video).join(LibraryItem, LibraryItem.video_id == Video.id).join(
                LibraryMark, (LibraryMark.user_id == LibraryItem.user_id) & (LibraryMark.video_id == Video.id)
                & (LibraryMark.kind == "summary"))
            .where(LibraryItem.user_id == user.id, Video.summary.is_not(None))
            .order_by(LibraryItem.added_at.desc()).limit(n))).scalars().all()
    out = []
    for v in rows:
        d = load_summary(v.summary)
        if d:
            o = Offer(v.id, VideoMeta(v.id, v.title, v.author), d, bool(v.is_generated), True,
                      downloads.DlOption("360"), None, "")
            out.append(_summary_result(o, inline_msgs.open_url(username, v.id, user.id), f"cs:{v.id}", rich))
    return out


@router.inline_query()
async def inline_query(q: InlineQuery, settings: Settings, sessionmaker, arq: ArqRedis | None = None):
    username, _ = await referrals.bot_identity(q.bot)
    ids = extract_video_ids(q.query or "")

    async def answer(build):
        try:
            await q.answer(await build(True), cache_time=10, is_personal=True, button=HELP_BUTTON)
        except TelegramBadRequest as e:  # не принят rich-конспект — отдаём короткий обычным текстом
            log.warning("inline answer rejected (%s), retrying without rich messages", e)
            await q.answer(await build(False), cache_time=10, is_personal=True, button=HELP_BUTTON)

    if not ids:
        await answer(lambda rich: _recent(q.bot, settings, sessionmaker, q.from_user, username, rich))
        return
    o = await _offer(q.bot, settings, sessionmaker, q.from_user, ids[0], arq)
    url = inline_msgs.open_url(username, o.vid, q.from_user.id)

    async def build(rich: bool) -> list:
        out = [_limit_result(o, q.from_user, url, "s") if not o.allowed["s"]
               else _summary_result(o, url, f"cs:{o.vid}", rich) if o.summary else _waiting_result(o, "s", url)]
        out.append(_limit_result(o, q.from_user, url, "d") if not o.allowed["d"]
                   else _ready_video_result(o, url) if o.ready_file else _waiting_result(o, "d", url))
        return out
    await answer(build)


@router.chosen_inline_result()
async def chosen(r: ChosenInlineResult, settings: Settings, sessionmaker, arq: ArqRedis):
    """Человек выбрал результат: запускаем задачу или учитываем готовый конспект/видео."""
    kind, vid, *rest = r.result_id.split(":")
    dl = downloads.DlOption(rest[0], rest[1]) if len(rest) >= 2 else None
    if kind in ("s", "d") and r.inline_message_id:
        await _start_job(r.bot, settings, sessionmaker, arq, r.from_user, vid, kind, r.inline_message_id, dl)
    elif kind in ("cs", "cv"):
        await _use(r.bot, settings, sessionmaker, r.from_user, vid, "s" if kind == "cs" else "d", dl)


# ---------- кнопки на карточке в чужом чате ----------

@router.callback_query(F.data.startswith("ig:"))
async def inline_button(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    _, what, vid = c.data.split(":", 2)
    iid = c.inline_message_id
    if not iid or what not in ("s", "d"):
        await c.answer()
        return
    username, _ = await referrals.bot_identity(c.bot)
    url = inline_msgs.open_url(username, vid, c.from_user.id)
    o = await _offer(c.bot, settings, sessionmaker, c.from_user, vid, arq)
    if not o.allowed[what]:  # сообщение общее — не портим его, а говорим только нажавшему
        await c.answer(f"У вас закончился лимит {inline_msgs.LIMIT_WHAT[what]} на этой неделе. Подробнее — в боте.",
                       show_alert=True)
        return
    if what == "s" and o.summary:
        await _use(c.bot, settings, sessionmaker, c.from_user, vid, "s")
        await c.answer()
        await inline_msgs.show_summary(c.bot, iid, o.meta, o.summary, kb.inline_summary(vid, url), o.is_generated)
    elif what == "d" and o.ready_file:
        await _use(c.bot, settings, sessionmaker, c.from_user, vid, "d", o.dl)
        await c.answer()
        await inline_msgs.show_media(c.bot, iid, o.ready_file.file_id, o.ready_file.is_audio, o.caption,
                                     kb.inline_video(vid, url))
    else:
        await c.answer("Делаю конспект…" if what == "s" else "Скачиваю…")
        await inline_msgs.edit_text(c.bot, iid, inline_msgs.waiting(what, o.meta.title), kb.inline_wait(url))
        await _start_job(c.bot, settings, sessionmaker, arq, c.from_user, vid, what, iid, o.dl)


# ---------- гостевой режим: бота позвали через @ в чате, где его нет ----------

def _card_result(o: Offer, url: str | None) -> InlineQueryResultArticle:
    lines = [f"🎬 <b>{html.escape(o.meta.title)}</b>"] + ([f"<i>{html.escape(o.meta.author)}</i>"] if o.meta.author else [])
    lines += ["", "Что сделать с видео?"]
    return InlineQueryResultArticle(id=f"card:{o.vid}", title=o.meta.title[:120],
                                    input_message_content=InputTextMessageContent(message_text="\n".join(lines)),
                                    reply_markup=kb.inline_card(o.vid, o.dl.label(), url))


@router.guest_message()
async def guest_message(m: Message, settings: Settings, sessionmaker, arq: ArqRedis):
    bot = m.bot

    async def answer(result):
        return await bot.answer_guest_query(guest_query_id=m.guest_query_id, result=result)

    ids = links_in(m)
    if not ids:
        await answer(InlineQueryResultArticle(id="help", title="Нужна ссылка на видео",
                                              input_message_content=InputTextMessageContent(message_text=GUEST_HELP)))
        return
    user = m.from_user
    username, _ = await referrals.bot_identity(bot)
    o = await _offer(bot, settings, sessionmaker, user, ids[0], arq)
    url = inline_msgs.open_url(username, o.vid, user.id)
    own = (m.text or m.caption or "")
    what = wanted(own)
    if what is None:
        await answer(_card_result(o, url))
        return
    if not o.allowed[what]:
        await answer(_limit_result(o, user, url, what))
        return
    if what == "s" and o.summary:
        await _use(bot, settings, sessionmaker, user, o.vid, "s")
        try:
            await answer(_summary_result(o, url, f"cs:{o.vid}"))
        except TelegramBadRequest as e:
            log.warning("guest rich summary rejected (%s)", e)
            await answer(_summary_result(o, url, f"cs:{o.vid}", rich=False))
    elif what == "d" and o.ready_file:
        await _use(bot, settings, sessionmaker, user, o.vid, "d", o.dl)
        await answer(_ready_video_result(o, url))
    else:
        sent = await answer(_waiting_result(o, what, url))
        await _start_job(bot, settings, sessionmaker, arq, user, o.vid, what, sent.inline_message_id, o.dl)

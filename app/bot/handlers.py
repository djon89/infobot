import asyncio
import html
import json
import logging
import re

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from arq.connections import ArqRedis

from app.bot import keyboards as kb
from app.config import DOWNLOAD_QUEUE, Settings
from app import digest as dg
from app import yt_connect
from app.db import repo
from app.db import subs_repo as sr
from app import billing, downloads, library, limits, offers, plans, referrals, render, runtime, texts
from app import queue as jobq
from app import playlists as pl
from app import posts as pst
from app.db.models import Digest, ExtVideo, Post, Video, VideoExtra
from app.services import platforms
from app.services.summarizer import load_summary
from app.services.youtube import VideoMeta, fetch_meta, pick_thumbnail
from app.stats import build_stats
from app.telegram_send import send_article, send_or_edit_rich
from app.services.downloader import AUDIO_DEFAULTS, QUALITY_LABELS, human_size
from app.services.feeds import extract_channel_ref
from app.services.youtube import extract_video_ids

log = logging.getLogger(__name__)
router = Router()
MAX_LINKS = 10  # видео за одно сообщение

HELP = (
    "Пришлите ссылку на YouTube-видео и выберите, что нужно:\n"
    "• 📝 конспект с ключевыми мыслями и таймкодами;\n"
    "• 📄 текст видео — всё, что в нём говорят, файлом;\n"
    "• ⬇️ скачать само видео или звук.\n"
    "Другие площадки — " + platforms.SUPPORTED + ": скачаю видео, а конспект и текст сделаю, распознав речь.\n"
    "Голосовое, кружок, запись созвона, видео или аудиофайл — пришлите или перешлите сюда: распознаю речь, "
    "пришлю текст и конспект.\n"
    "Статья на сайте, пост в X или Telegram-канале, документ (PDF, Word, TXT), пересланный длинный пост — "
    "пришлите ссылку, файл или перешлите сообщение: сделаю конспект текста.\n"
    "Короткие ролики (рилсы, TikTok, YouTube Shorts, мемы из X — до 10 МБ) скачиваются сразу, без выбора качества: "
    "3 в неделю бесплатно сверх лимита, дальше — из лимита скачиваний; в Премиуме — без лимита.\n"
    "Лимиты — отдельно на конспекты и скачивания за неделю; повторно открыть свой конспект, разобрать его часть "
    "или скачать то же видео в другом качестве — бесплатно. "
    "Можно прислать сразу несколько ссылок — до 10 за раз.\n\n"
    "Пришлите ссылку на канал — буду следить за новыми видео (без Shorts) "
    "и раз в день присылать одну сводку.\n\n"
    "/digest — что нового на каналах прямо сейчас\n"
    "/library — история ваших видео; /library слово — поиск по названию\n"
    "/channels — за кем я слежу\n"
    "/playlists — плейлисты для автозагрузки: добавили видео в свой плейлист YouTube — пришлю его сюда\n"
    "/import — подключить свой YouTube: буду следить за всеми вашими подписками\n"
    "/settings — качество, аудиодорожка, время сводки\n"    "/menu — меню кнопок под полем ввода\n"
    "/premium — тариф, лимиты и Премиум\n"
    "/invite — пригласить друга и получить бонусы\n\n"
    "В любом чате с друзьями: напишите @{bot} и ссылку — и выберите конспект или видео. "
    "Или ответьте на сообщение со ссылкой: «@{bot} конспект» / «@{bot} скачай»."
)


# ---------- настройки ----------

async def _settings_view(s, settings: Settings, user_id: int):
    us = await repo.get_user_settings(s, user_id, settings.default_quality, settings.default_audio)
    ds = await sr.get_digest_settings(s, user_id, settings.default_tz, settings.default_digest_hour)
    u = await limits.usage(s, settings, user_id)
    sub = await plans.active_subscription(s, user_id)
    text = kb.settings_text(us.quality, us.audio, ds.hour, ds.tz) + "\n\n" + texts.plan_status(u, sub, settings.default_tz)
    if not plans.quality_allowed(u.plan, us.quality):
        text += f"\nНа вашем тарифе видео скачивается до {texts.quality_label(u.plan.max_quality)}."
    markup = kb.settings_kb(us.quality, us.audio, ds.hour)
    markup.inline_keyboard.append([InlineKeyboardButton(text="⭐ Тариф и лимиты", callback_data="prem")])
    return text, markup


@router.message(Command("settings"))
async def settings_cmd(m: Message, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        text, markup = await _settings_view(s, settings, m.from_user.id)
        await s.commit()
    await m.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("set:"))
async def settings_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    _, what, val = c.data.split(":", 2)
    valid = {"q": QUALITY_LABELS, "a": AUDIO_DEFAULTS,
             "h": {str(h) for h in kb.DIGEST_HOURS} | {"off"}}
    if what not in valid or val not in valid[what]:
        await c.answer()
        return
    async with sessionmaker() as s:
        await repo.upsert_user(s, c.from_user)
        if what in ("q", "a"):
            await repo.set_user_setting(s, c.from_user.id, settings.default_quality, settings.default_audio,
                                        quality=val if what == "q" else None, audio=val if what == "a" else None)
        else:
            ds = await sr.get_digest_settings(s, c.from_user.id, settings.default_tz, settings.default_digest_hour)
            ds.hour = None if val == "off" else int(val)
        await s.flush()
        text, markup = await _settings_view(s, settings, c.from_user.id)
        await s.commit()
    await c.message.edit_text(text, reply_markup=markup)
    await c.answer("Сохранено")


# ---------- скачивание ----------

class Origin:
    """Откуда пришло действие: кнопка или команда /sum_…, /dl_… — дальше обрабатываются одинаково."""

    def __init__(self, user, chat_id: int, reply, alert, ack, bot=None):
        self.user, self.chat_id, self.reply, self.alert, self.ack, self.bot = user, chat_id, reply, alert, ack, bot

    @classmethod
    def from_cb(cls, c: CallbackQuery):
        async def alert(t): await c.answer(t, show_alert=True)
        async def ack(t): await c.answer(t)
        return cls(c.from_user, c.message.chat.id, c.message.answer, alert, ack, c.bot)

    @classmethod
    def from_msg(cls, m: Message):
        async def ack(t): pass
        return cls(m.from_user, m.chat.id, m.answer, m.answer, ack, m.bot)


async def _drop_jobs(sessionmaker, jobs) -> None:
    """Задачи созданы, но запустить их не вышло (сбой Telegram или очереди) — помечаем неудачными,
    чтобы они не занимали лимит пользователя."""
    async with sessionmaker() as s:
        for j in jobs:
            await repo.finish_job(s, j.id, False, None, "не удалось поставить в очередь")
        await s.commit()


async def _deny(o: Origin, settings: Settings, rt, d: limits.Denied, sessionmaker=None):
    """Лимит исчерпан: понятное сообщение в чат (а не всплывающее окно) и, если тариф бесплатный, кнопка Премиума.
    Бесплатному, который упёрся впервые и ни разу не платил, — разовое предложение «неделя за 99 ₽» (app/offers.py)."""
    await o.ack(None)
    rows = kb.upsell(rt).inline_keyboard if d.plan.key == "free" else []
    text = texts.limit_denied(d, rt, settings.default_tz)
    if d.plan.key == "free" and d.limit and sessionmaker is not None and o.bot is not None:
        try:
            async with sessionmaker() as s:
                until = await offers.give_week(s, o.user.id)
                await s.commit()
            if until:
                link = await billing.create_link(o.bot, rt, "week")
                week = texts.week_offer(rt, until, settings.default_tz)
                invite = texts.invite_offer(rt)
                # предложение — сразу после рассказа о Премиуме, до «пригласите друга»
                text = text.replace(invite, f"{week}\n\n{invite}", 1) if invite and invite in text \
                    else f"{text}\n\n{week}"
                rows = [[InlineKeyboardButton(text=f"🔥 Неделя Премиума — {rt.week_rub} ₽", url=link)], *rows]
        except Exception:  # noqa: BLE001 — без предложения сообщение о лимите всё равно уходит
            log.exception("week offer failed")
    if d.limit and d.bucket != "transcript" and referrals.enabled(rt):
        rows = [*rows, [InlineKeyboardButton(text="🎁 Получить бесплатно — пригласить друга", callback_data="inv")]]
    await o.reply(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)


async def _deny_quality(o: Origin, plan, rt, video_id: str):
    """Качество выше тарифа: объясняем и сразу предлагаем то, что доступно."""
    q = plan.max_quality
    rows = [[InlineKeyboardButton(text=f"⬇️ Скачать в {QUALITY_LABELS.get(q, q)}", callback_data=f"dl:{video_id}:{q}:d")],
            *kb.upsell(rt).inline_keyboard]
    await o.ack(None)
    await o.reply(texts.quality_capped(plan, rt), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def _enqueue_download(o, settings: Settings, sessionmaker, arq: ArqRedis,
                            video_id: str, quality: str, audio: str, free_reason: str | None = None, note: str = ""):
    """free_reason — скачивание не тратит лимит (например, короткий ролик из бесплатного резерва);
    note — пояснение в сообщении «⏳ Скачивание в очереди (…)»."""
    if not isinstance(o, Origin):
        o = Origin.from_cb(o)
    capped = hd = False
    async with sessionmaker() as s:
        await repo.upsert_user(s, o.user)
        rt = await runtime.load(s, settings)
        plan = await plans.plan_for(s, settings, o.user.id, rt)
        chosen_explicitly = quality != "d"
        if quality == "d" or audio == "d":
            us = await repo.get_user_settings(s, o.user.id, settings.default_quality, settings.default_audio)
            quality = us.quality if quality == "d" else quality
            audio = us.audio if audio == "d" else audio
        if not plans.quality_allowed(plan, quality):
            if chosen_explicitly and limits.hd_allows(quality) and await limits.hd_left(s, o.user.id):
                hd = True      # бонус «скачивание в HD»: один раз выше потолка бесплатного тарифа
            elif chosen_explicitly:  # выбрал качество выше тарифа — объясняем, а не подменяем молча
                await _deny_quality(o, plan, rt, video_id)
                return
            else:
                quality, capped = plans.cap_quality(plan, quality), True
        short = plan.key == "premium" and limits.short_free(plan, await downloads.cached_duration(arq, video_id))
        if not short and not free_reason and (d := await limits.reserve(s, settings, o.user.id, "download", video_id)):
            await s.commit()
            await _deny(o, settings, rt, d, sessionmaker)
            return
        job = await repo.create_job(s, o.user.id, f"{video_id}:{quality}:{audio}", kind="youtube_video")
        if hd:
            await limits.use_hd(s, o.user.id, job.id)
        if short:              # короткое видео в Премиуме — лимит не тратит
            await limits.mark_uncounted(s, job.id, "short")
        elif free_reason:
            await limits.mark_uncounted(s, job.id, free_reason)
        priority = await jobq.has_priority(s, settings, o.user.id)
        await s.commit()
    try:
        await o.ack("Скачиваю…")
        label = QUALITY_LABELS.get(quality, quality) + (" — максимум бесплатного тарифа" if capped else "") + \
            (" — бонусное скачивание в HD 🎁" if hd else "") + note
        ahead = await jobq.waiting(arq, DOWNLOAD_QUEUE)
        status = await o.reply(f"⏳ Скачивание в очереди ({label})…" + jobq.note(ahead, priority),
                               reply_markup=None if priority or not ahead else kb.upsell(rt))
        await arq.enqueue_job(
            "download_video", _queue_name=DOWNLOAD_QUEUE, job_id=job.id, user_id=o.user.id, chat_id=o.chat_id,
            video_id=video_id, quality=quality, audio=audio, status_message_id=status.message_id,
            **jobq.priority_kw(priority),
        )
    except Exception:
        await _drop_jobs(sessionmaker, [job])
        raise


def _what(vid: str) -> str:
    """Что обрабатываем — для сообщения «⏳ Конспект: …»."""
    if platforms.is_text(vid) or vid.startswith(".x"):
        return {"a": "статья", "m": "пост", "e": "документ", "x": "пост в X"}[vid[1]]
    if platforms.is_file(vid):
        return "файл (распознаю речь)"
    if platforms.is_ext(vid):
        return f"видео с {platforms.name_of(vid)} (распознаю речь)"
    return f"https://youtu.be/{vid}"


async def _enqueue_summary(o: Origin, settings: Settings, sessionmaker, arq: ArqRedis, vid: str):
    async with sessionmaker() as s:
        await repo.upsert_user(s, o.user)
        v = await s.get(Video, vid)
        ready = bool(v and load_summary(v.summary)) and await library.has(s, o.user.id, vid, "summary")
        await s.commit()
    if ready:  # конспект у человека уже есть — просто открываем, без очереди
        await o.ack("Открываю конспект…")
        await _open_summary(o.bot, o.chat_id, o.user, settings, sessionmaker, vid, redis=arq)
        return
    async with sessionmaker() as s:
        if d := await limits.reserve(s, settings, o.user.id, "summary", vid):
            rt = await runtime.load(s, settings)
            await s.commit()
            await _deny(o, settings, rt, d, sessionmaker)
            return
        job = await repo.create_job(s, o.user.id, vid)
        priority = await jobq.has_priority(s, settings, o.user.id)
        rt = await runtime.load(s, settings)
        await s.commit()
    try:
        await o.ack("Делаю конспект…")
        ahead = await jobq.waiting(arq)
        status = await o.reply(f"⏳ Конспект: {_what(vid)}" + jobq.note(ahead, priority),
                               disable_web_page_preview=True,
                               reply_markup=None if priority or not ahead else kb.upsell(rt))
        await arq.enqueue_job("process_youtube", job_id=job.id, user_id=o.user.id, chat_id=o.chat_id,
                              video_id=vid, status_message_id=status.message_id, reply_to=status.message_id,
                              **jobq.priority_kw(priority))
    except Exception:
        await _drop_jobs(sessionmaker, [job])
        raise


async def _enqueue_transcript(o: Origin, settings: Settings, sessionmaker, arq: ArqRedis, vid: str):
    async with sessionmaker() as s:
        await repo.upsert_user(s, o.user)
        if d := await limits.reserve(s, settings, o.user.id, "transcript", vid):
            rt = await runtime.load(s, settings)
            await s.commit()
            await _deny(o, settings, rt, d, sessionmaker)
            return
        job = await repo.create_job(s, o.user.id, vid, kind="transcript")
        priority = await jobq.has_priority(s, settings, o.user.id)
        await s.commit()
    try:
        await o.ack("Готовлю текст видео…")
        status = await o.reply(f"⏳ Текст: {_what(vid)}", disable_web_page_preview=True)
        await arq.enqueue_job("make_transcript", job_id=job.id, user_id=o.user.id, chat_id=o.chat_id,
                              video_id=vid, status_message_id=status.message_id, reply_to=status.message_id,
                              **jobq.priority_kw(priority))
    except Exception:
        await _drop_jobs(sessionmaker, [job])
        raise


@router.callback_query(F.data.startswith("rx:"))
async def stop_waiting_cb(c: CallbackQuery, sessionmaker):
    """«✖️ Не ждать» под «🛠 уже чиню»: больше не повторять."""
    from app import repair
    async with sessionmaker() as s:
        ok = await repair.cancel(s, c.from_user.id, int(c.data.split(":", 1)[1]))
        await s.commit()
    await c.answer("Хорошо, больше не пробую." if ok else "Это уже закончилось.")
    if ok:
        await c.message.edit_text("✖️ Отменено — больше не пробую. Лимит не потрачен.")


@router.callback_query(F.data.startswith("s3:"))
async def compare_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    """«🧪 Сравнить модели» (только владельцу): один и тот же конспект от каждой модели из /models."""
    if c.from_user.id not in settings.owner_ids:
        await c.answer()
        return
    vid = c.data.split(":", 1)[1]
    await c.answer("Делаю конспекты разными моделями…")
    status = await c.message.answer("🧪 Сравнение моделей: получаю текст видео…")
    await arq.enqueue_job("compare_summaries", user_id=c.from_user.id, chat_id=c.message.chat.id, video_id=vid,
                          status_message_id=status.message_id)


@router.callback_query(F.data.startswith("cj:"))
async def judge_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    """«⚖️ Сравнить их» (только владельцу): Opus сверяет конспекты с текстом видео и оценивает по критериям."""
    if c.from_user.id not in settings.owner_ids:
        await c.answer()
        return
    await c.answer("Отдаю на оценку…")
    status = await c.message.answer("⚖️ Opus читает текст видео и конспекты — обычно 1–3 минуты…")
    await arq.enqueue_job("judge_summaries", run_id=int(c.data.split(":", 1)[1]), chat_id=c.message.chat.id,
                          status_message_id=status.message_id)


@router.callback_query(F.data.startswith("tr:"))
async def transcript_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    await _enqueue_transcript(Origin.from_cb(c), settings, sessionmaker, arq, c.data.split(":", 1)[1])


@router.callback_query(F.data.startswith("dl:"))
async def download_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    _, vid, quality, audio = c.data.split(":", 3)
    await _enqueue_download(c, settings, sessionmaker, arq, vid, quality, audio)


@router.callback_query(F.data.startswith("pick:"))
async def pick_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    vid = c.data.split(":", 1)[1]
    async with sessionmaker() as s:
        plan = await plans.plan_for(s, settings, c.from_user.id)
        hd = plan.max_quality is not None and bool(await limits.hd_left(s, c.from_user.id))
    await c.answer("Смотрю, какие есть варианты…")
    status = await c.message.answer("🔎 Смотрю доступные качества…")
    await arq.enqueue_job("probe_video", _queue_name=DOWNLOAD_QUEUE, chat_id=c.message.chat.id, video_id=vid,
                          status_message_id=status.message_id, max_quality=plan.max_quality, hd=hd)


@router.callback_query(F.data.startswith("q:"))
async def quality_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    _, vid, quality = c.data.split(":", 2)
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        plan = await plans.plan_for(s, settings, c.from_user.id, rt)
        hd = limits.hd_allows(quality) and bool(await limits.hd_left(s, c.from_user.id))
    if not plans.quality_allowed(plan, quality) and not hd:
        await _deny_quality(Origin.from_cb(c), plan, rt, vid)
        return
    raw = await arq.get(downloads.probe_key(vid))
    probe = json.loads(raw) if raw else {}
    size = probe.get("sizes", {}).get(quality, 0)
    if size > settings.max_download_bytes:
        await c.answer(f"Видео больше {human_size(settings.max_download_bytes)} бот не скачивает даже частями — "
                       "выберите качество пониже.", show_alert=True)
        return
    tracks = probe.get("audio_tracks", [])
    if len(tracks) > 1:
        from app.services.downloader import AudioTrack
        await c.message.edit_text(
            f"🎧 Выберите аудиодорожку ({QUALITY_LABELS.get(quality, quality)}):",
            reply_markup=kb.audio_picker(vid, quality, [AudioTrack(**t) for t in tracks]))
        await c.answer()
        return
    await _enqueue_download(c, settings, sessionmaker, arq, vid, quality, "orig")


# ---------- каналы и сводки ----------

@router.callback_query(F.data == "noop")
async def noop_cb(c: CallbackQuery):
    await c.answer()


async def _start_follow(m_or_c, arq: ArqRedis, sessionmaker, user, chat_id: int, **kw):
    async with sessionmaker() as s:
        await repo.upsert_user(s, user)
        await s.commit()
    target = m_or_c.message if isinstance(m_or_c, CallbackQuery) else m_or_c
    status = await target.answer("🔎 Ищу канал…")
    await arq.enqueue_job("follow_channel", user_id=user.id, chat_id=chat_id,
                          status_message_id=status.message_id, **kw)


@router.callback_query(F.data.startswith("fv:"))
async def follow_from_video_cb(c: CallbackQuery, sessionmaker, arq: ArqRedis):
    await c.answer()
    await _start_follow(c, arq, sessionmaker, c.from_user, c.message.chat.id, video_id=c.data.split(":", 1)[1])


@router.callback_query(F.data.startswith("chx:"))
async def channel_of_video_cb(c: CallbackQuery, sessionmaker, arq: ArqRedis):
    """«📺 Ещё видео канала» под видео, конспектом или текстом: показать последние видео этого канала."""
    await c.answer("Загружаю видео канала…")
    await _start_follow(c, arq, sessionmaker, c.from_user, c.message.chat.id, video_id=c.data.split(":", 1)[1],
                        follow=False)


@router.message(Command("follow"))
async def follow_cmd(m: Message, sessionmaker, arq: ArqRedis):
    ref = extract_channel_ref(m.text or "")
    if not ref:
        await m.answer("Пришлите ссылку на канал, например: <code>/follow https://www.youtube.com/@channel</code>")
        return
    await _start_follow(m, arq, sessionmaker, m.from_user, m.chat.id, channel_url=ref)


@router.message(Command("channels"))
async def channels_cmd(m: Message, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        chans = await sr.user_channels(s, m.from_user.id)
        offer = await yt_connect.can_offer(s, settings, m.from_user.id)
        await s.commit()
    text, markup = dg.render_channels(chans, 0, offer_youtube=offer)
    await m.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("chp:") | F.data.startswith("uf:"))
async def channels_page_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    parts = c.data.split(":")
    async with sessionmaker() as s:
        if parts[0] == "uf":
            await sr.unfollow(s, c.from_user.id, parts[1])
            await s.commit()
        chans = await sr.user_channels(s, c.from_user.id)
        offer = await yt_connect.can_offer(s, settings, c.from_user.id)
    page = int(parts[-1]) if parts[-1].lstrip("-").isdigit() else 0
    text, markup = dg.render_channels(chans, page, offer_youtube=offer)
    await c.message.edit_text(text, reply_markup=markup)
    await c.answer("Отписался" if parts[0] == "uf" else None)


@router.message(Command("digest"))
async def digest_cmd(m: Message, sessionmaker, arq: ArqRedis):
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        await s.commit()
    status = await m.answer("🔎 Проверяю каналы…")
    await arq.enqueue_job("make_digest", user_id=m.from_user.id, chat_id=m.chat.id, manual=True,
                          status_message_id=status.message_id)


@router.callback_query(F.data.startswith("rec:"))
async def recent_videos_cb(c: CallbackQuery, sessionmaker, arq: ArqRedis):
    """«📺 Ещё видео с ваших каналов» под сводкой и «Ещё 10 видео ▶️» под списком последних видео."""
    _, pid, offset = c.data.split(":")
    await c.answer("Загружаю видео…")
    await arq.enqueue_job("recent_videos", user_id=c.from_user.id, chat_id=c.message.chat.id,
                          exclude_post_id=int(pid), offset=int(offset))


@router.callback_query(F.data.startswith("dg:"))
async def digest_page_cb(c: CallbackQuery, sessionmaker):
    _, did, page = c.data.split(":")
    async with sessionmaker() as s:
        d = await s.get(Digest, int(did))
        if not d or d.user_id != c.from_user.id:
            await c.answer("Сводка устарела", show_alert=True)
            return
        items = await sr.digest_items(s, d)
        bl = await sr.blurbs_for(s, [v.video_id for v, _ in items])
    text, markup = dg.render(items, int(page), d.id, blurbs={k: b.blurb for k, b in bl.items() if b.blurb})
    await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    await c.answer()


@router.callback_query(F.data.startswith("s:"))
async def summary_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    await _enqueue_summary(Origin.from_cb(c), settings, sessionmaker, arq, c.data.split(":", 1)[1])


# ---------- посты со списком видео: команды, листание, каналы ----------

@router.message(F.text.regexp(r"^/(sum|dl|ch)_\d+_\d+"))
async def post_command(m: Message, settings: Settings, sessionmaker, arq: ArqRedis):
    action, pid, n = pst.parse_command(m.text)
    async with sessionmaker() as s:
        post = await s.get(Post, pid)
    if not post or post.user_id != m.from_user.id or not 1 <= n <= len(post.items):
        await m.answer("Не нашёл это видео — возможно, команда из чужого или старого списка.")
        return
    it = post.items[n - 1]
    vid = it["id"]
    o = Origin.from_msg(m)
    if action == "sum":
        await _enqueue_summary(o, settings, sessionmaker, arq, vid)
    elif action == "ch":  # другие видео канала этого видео
        if it.get("channel_id"):
            await arq.enqueue_job("browse_channel", user_id=m.from_user.id, chat_id=m.chat.id,
                                  channel_id=it["channel_id"], offset=0, message_id=None)
        else:  # старые сводки — канал узнаём по видео
            await _start_follow(m, arq, sessionmaker, m.from_user, m.chat.id, video_id=vid, follow=False)
    else:
        await _enqueue_download(o, settings, sessionmaker, arq, vid, "d", "d")


@router.callback_query(F.data.startswith("pg:"))
async def post_page_cb(c: CallbackQuery, sessionmaker):
    _, pid, page = c.data.split(":")
    async with sessionmaker() as s:
        post = await s.get(Post, int(pid))
    if not post or post.user_id != c.from_user.id:
        await c.answer("Список устарел", show_alert=True)
        return
    await c.answer()
    await send_or_edit_rich(c.bot, c.message.chat.id, pst.blocks(post, int(page)), pst.as_html(post, int(page)),
                            pst.keyboard(post, int(page)), edit_message_id=c.message.message_id)


@router.callback_query(F.data.startswith("chb:"))
async def channel_more_cb(c: CallbackQuery, arq: ArqRedis):
    _, cid, offset, _pid = c.data.split(":")
    await c.answer("Загружаю видео…")
    await arq.enqueue_job("browse_channel", user_id=c.from_user.id, chat_id=c.message.chat.id,
                          channel_id=cid, offset=int(offset), message_id=c.message.message_id)


@router.callback_query(F.data.startswith("chv:"))
async def channel_view_cb(c: CallbackQuery, arq: ArqRedis):
    await c.answer("Загружаю видео канала…")
    await arq.enqueue_job("browse_channel", user_id=c.from_user.id, chat_id=c.message.chat.id,
                          channel_id=c.data.split(":", 1)[1], offset=0, message_id=None)


@router.callback_query(F.data.startswith("fc:"))
async def follow_from_post_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    _, cid, pid = c.data.split(":")
    async with sessionmaker() as s:
        await repo.upsert_user(s, c.from_user)
        post = await s.get(Post, int(pid))
        title = (post.meta or {}).get("channel_title", cid) if post else cid
        rt = await runtime.load(s, settings)
        plan = await plans.plan_for(s, settings, c.from_user.id, rt)
        if await plans.channel_slots(s, plan, c.from_user.id) == 0 and not await sr.is_following(s, c.from_user.id, cid):
            await s.commit()
            await c.answer()
            await c.message.answer(texts.channels_full(plan, rt),
                                   reply_markup=kb.upsell(rt) if plan.key == "free" else None)
            return
        await sr.follow(s, c.from_user.id, cid, title)
        await sr.get_digest_settings(s, c.from_user.id, settings.default_tz, settings.default_digest_hour)
        if post and post.user_id == c.from_user.id:
            post.meta = {**(post.meta or {}), "followed": True}
        await s.commit()
    await c.answer(f"✅ Слежу за «{title}»")
    if post:
        try:
            await c.message.edit_reply_markup(reply_markup=pst.keyboard(post))
        except Exception:  # noqa: BLE001
            pass


async def _start_import(message: Message, user, settings: Settings, sessionmaker, arq: ArqRedis):
    if not yt_connect.ready(settings):   # ключей Google нет: человеку — понятный ответ, владельцу — инструкция
        await message.answer(yt_connect.OWNER_SETUP if user.id in settings.owner_ids else yt_connect.NOT_READY,
                             disable_web_page_preview=True)
        return
    async with sessionmaker() as s:
        await repo.upsert_user(s, user)
        await s.commit()
    status = await message.answer("⏳ Запрашиваю код у Google…")
    await arq.enqueue_job("import_youtube", user_id=user.id, chat_id=message.chat.id,
                          status_message_id=status.message_id)


@router.message(Command("import"))
async def import_cmd(m: Message, settings: Settings, sessionmaker, arq: ArqRedis):
    await _start_import(m, m.from_user, settings, sessionmaker, arq)


@router.callback_query(F.data == yt_connect.CALLBACK)
async def import_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    """«🔗 Подключить YouTube» в списке каналов и под сводкой."""
    await c.answer()
    await _start_import(c.message, c.from_user, settings, sessionmaker, arq)


# ---------- конспект: коротко / подробно о части ----------

async def _load_summary(sessionmaker, vid: str):
    async with sessionmaker() as s:
        v = await s.get(Video, vid)
        meta = await repo.video_meta(s, vid, v) if v else None
    d = load_summary(v.summary if v else None)
    return (meta, d) if d else (None, None)


@router.callback_query(F.data.startswith("sh:"))
async def short_cb(c: CallbackQuery, sessionmaker):
    vid = c.data.split(":", 1)[1]
    meta, d = await _load_summary(sessionmaker, vid)
    if not d:
        await c.answer("Конспект устарел — пришлите ссылку ещё раз.", show_alert=True)
        return
    await c.answer()
    cover = await pick_thumbnail(vid)
    await send_article(c.bot, c.message.chat.id, render.short_blocks(meta, d, cover), render.short_html(meta, d),
                       reply_to=c.message.message_id)


@router.callback_query(F.data.startswith("dp:"))
async def sections_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    vid = c.data.split(":", 1)[1]
    meta, d = await _load_summary(sessionmaker, vid)
    if not d:
        await c.answer("Конспект устарел — пришлите ссылку ещё раз.", show_alert=True)
        return
    await c.answer()
    await c.message.answer(f"🔍 Какую часть «{html.escape(meta.title)}» разобрать подробно?",
                           reply_markup=kb.sections_picker(vid, d["sections"]))


@router.callback_query(F.data.startswith("dd:"))
async def deep_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    _, vid, idx = c.data.split(":")
    async with sessionmaker() as s:
        await repo.upsert_user(s, c.from_user)
        rt = await runtime.load(s, settings)
        is_demo = bool(rt.demo_video_id) and vid == rt.demo_video_id
        # разборы в примере для новичков лимит не тратят: человек ещё не сделал ни одного своего конспекта
        if not is_demo and (d := await limits.reserve(s, settings, c.from_user.id, "summary", vid)):
            await s.commit()
            await _deny(Origin.from_cb(c), settings, rt, d, sessionmaker)
            return
        job = await repo.create_job(s, c.from_user.id, f"{vid}:{idx}", kind="demo_deep_dive" if is_demo else "deep_dive")
        priority = await jobq.has_priority(s, settings, c.from_user.id)
        await s.commit()
    try:
        await c.answer("Разбираю…")
        status = await c.message.answer("⏳ Подробный разбор в очереди…")
        await arq.enqueue_job("deep_dive", job_id=job.id, user_id=c.from_user.id, chat_id=c.message.chat.id,
                              video_id=vid, idx=int(idx), status_message_id=status.message_id,
                              **jobq.priority_kw(priority))
    except Exception:
        await _drop_jobs(sessionmaker, [job])
        raise


@router.message(Command("stats"))
async def stats_cmd(m: Message, settings: Settings, sessionmaker):
    if m.from_user.id not in settings.owner_ids:
        await m.answer("Статистика доступна только владельцу бота.")
        return
    async with sessionmaker() as s:
        await m.answer(await build_stats(s))


# ---------- библиотека конспектов ----------

async def _open_summary(bot, chat_id: int, user, settings: Settings, sessionmaker, video_id: str, redis=None):
    sizes = await downloads.cached_sizes(redis, video_id)
    async with sessionmaker() as s:
        v = await s.get(Video, video_id)
        d = load_summary(v.summary if v else None)
        tag = await library.tag_for(s, user.id, video_id, create=False)
        dl, extras = await downloads.options(s, settings, user.id, video_id, sizes)
    if not d:
        await bot.send_message(chat_id, f"Конспект «{html.escape(v.title if v else video_id)}» сделан в старом формате.",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                   InlineKeyboardButton(text="📝 Сделать заново", callback_data=f"s:{video_id}")]]))
        return
    async with sessionmaker() as s:
        meta = await repo.video_meta(s, video_id, v)
    note = f" ({repo.source_note(v.transcript_source, v.is_generated)})" if v.is_generated else ""
    username, _ = await referrals.bot_identity(bot)
    share = referrals.summary_share_url(username, video_id, user.id, v.title)
    await send_article(bot, chat_id, render.summary_blocks(meta, d, note, await pick_thumbnail(video_id), tag),
                       render.summary_html(meta, d, tag),
                       reply_markup=kb.summary_actions(video_id, dl, extras, share=share,
                                                       compare=user.id in settings.owner_ids,
                                                       text=str(v.transcript_source or "").startswith("text")))


async def _video_card(sessionmaker, settings: Settings, user_id: int, vid: str, meta: VideoMeta | None = None,
                      from_library: bool = False, redis=None):
    """Карточка видео: название, описание, что уже сделано, номер-хештег и кнопки действий.
    Третье значение — размер по умолчанию ещё не известен (его досчитает фоновая задача card_sizes)."""
    sizes = await downloads.cached_sizes(redis, vid)
    async with sessionmaker() as s:
        v = await s.get(Video, vid)
        ex = await s.get(VideoExtra, vid)
        mk = (await library.marks_for(s, user_id, [vid])).get(vid, {})
        tag = await library.tag_for(s, user_id, vid, create=False) if mk else None
        markup, dl = await downloads.card_markup(s, settings, user_id, vid, sizes, from_library)
    title = (meta and meta.title != vid and meta.title) or (v and v.title) or (ex and ex.title) or "Видео на YouTube"
    author = (meta and meta.author) or (v and v.author) or (ex and ex.author)
    text = library.card_text(vid, title, author, library.blurb(v, ex, 280), mk, tag)
    return text, markup, not dl.size


async def _send_card(send, chat_id: int, user_id: int, settings: Settings, sessionmaker, arq, vid: str,
                     meta: VideoMeta | None = None, from_library: bool = False, auto: bool = False):
    """Отправить карточку видео (send — m.answer или аналог); если размер скачивания ещё не известен —
    узнать его в фоне и дописать на кнопку. auto — это Shorts: небольшой ролик фоновая задача сразу и скачает."""
    text, markup, need_size = await _video_card(sessionmaker, settings, user_id, vid, meta, from_library, arq)
    card = await send(text, reply_markup=markup, link_preview_options=CARD_PREVIEW)
    if (need_size or auto) and arq is not None:
        try:
            await arq.enqueue_job("card_sizes", chat_id=chat_id, message_id=card.message_id, user_id=user_id,
                                  video_id=vid, from_library=from_library, **({"auto": True} if auto else {}))
        except Exception:  # noqa: BLE001 — без размера кнопка всё равно работает
            pass


CARD_PREVIEW = LinkPreviewOptions(prefer_small_media=True)  # обложка видео маленькой картинкой


async def _library_view(sessionmaker, user_id: int, flt: str = "a", page_no: int = 0, query: str | None = None):
    flt = flt if flt in library.VIEWS else "a"  # «u» (непрочитанные) из старых сообщений — теперь просто все
    async with sessionmaker() as s:
        rows, counts, page_no, pages = await library.page(s, user_id, flt, page_no, query)
    return library.render(rows, counts, flt, page_no, pages, query)


@router.message(Command("library"))
async def library_cmd(m: Message, sessionmaker, command: CommandObject | None = None):
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        await s.commit()
    query = ((command.args if command else None) or "").strip()[:60] or None
    text, markup = await _library_view(sessionmaker, m.from_user.id, query=query)
    await m.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("lib:"))
async def library_cb(c: CallbackQuery, sessionmaker):
    _, f, page_no = c.data.split(":")
    text, markup = await _library_view(sessionmaker, c.from_user.id, f, int(page_no))
    await c.answer()
    if c.message.text and c.message.text.startswith(("📚", "🔍")):
        try:
            await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
            return
        except Exception:  # noqa: BLE001 — «не изменилось» и т.п.
            return
    await c.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("lr:"))
async def library_read_cb(c: CallbackQuery, sessionmaker):
    """Кнопки «прочитано» из старых сообщений: отметок больше нет — просто показываем библиотеку."""
    text, markup = await _library_view(sessionmaker, c.from_user.id)
    await c.answer("Отметок «прочитано» больше нет — библиотека теперь история ваших видео")
    try:
        await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        pass


async def _open_card(bot, chat_id: int, user, settings: Settings, sessionmaker, video_id: str, arq=None):
    async def send(text, **kw):
        return await bot.send_message(chat_id, text, **kw)
    await _send_card(send, chat_id, user.id, settings, sessionmaker, arq, video_id, from_library=True)


@router.callback_query(F.data.startswith("lo:"))
async def library_open_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis | None = None):
    async with sessionmaker() as s:
        it = await library.get(s, c.from_user.id, int(c.data.split(":")[1]))
    if not it:
        await c.answer("Не нашёл в библиотеке", show_alert=True)
        return
    await c.answer()
    await _open_card(c.bot, c.message.chat.id, c.from_user, settings, sessionmaker, it.video_id, arq)


@router.message(F.text.regexp(r"^/o_\d+(@\w+)?$"))
async def library_open_cmd(m: Message, settings: Settings, sessionmaker, arq: ArqRedis | None = None):
    item_id = int(m.text.split("@")[0][3:])
    async with sessionmaker() as s:
        it = await library.get(s, m.from_user.id, item_id)
    if not it:
        await m.answer("Не нашёл это видео в вашей библиотеке.")
        return
    await _open_card(m.bot, m.chat.id, m.from_user, settings, sessionmaker, it.video_id, arq)


@router.callback_query(F.data.startswith("rd:"))
async def read_toggle_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis | None = None):
    """Кнопка «прочитано» под старыми конспектами: отметок больше нет — меняем кнопки на новые."""
    vid = c.data.split(":")[1]
    sizes = await downloads.cached_sizes(arq, vid)
    async with sessionmaker() as s:
        v = await s.get(Video, vid)
        dl, extras = await downloads.options(s, settings, c.from_user.id, vid, sizes)
    await c.answer("Отметок «прочитано» больше нет — все видео в /library")
    if not v:
        return
    username, _ = await referrals.bot_identity(c.bot)
    share = referrals.summary_share_url(username, vid, c.from_user.id, v.title)
    try:
        await c.message.edit_reply_markup(reply_markup=kb.summary_actions(
            vid, dl, extras, share=share, compare=c.from_user.id in settings.owner_ids))
    except Exception:  # noqa: BLE001
        pass


# ---------- меню под полем ввода ----------

@router.message(Command("menu"))
async def menu_cmd(m: Message, settings: Settings | None = None):
    await m.answer("👇 Меню — под полем ввода. Скрыть или открыть его можно кнопкой справа от строки ввода.",
                   reply_markup=kb.main_menu(settings.webapp_url if settings else None))


@router.message(F.text.in_(kb.MENU_TEXTS))
async def menu_button(m: Message, settings: Settings, sessionmaker, arq: ArqRedis):
    """Нажата кнопка меню — тот же экран, что и у команды."""
    section = kb.MENU[m.text]
    if section == "library":
        await library_cmd(m, sessionmaker)
    elif section == "digest":
        await digest_cmd(m, sessionmaker, arq)
    elif section == "channels":
        await channels_cmd(m, settings, sessionmaker)
    elif section == "playlists":
        await playlists_cmd(m, settings, sessionmaker)
    elif section == "premium":
        from app.bot.premium import premium_cmd
        await premium_cmd(m, settings, sessionmaker)
    elif section == "settings":
        await settings_cmd(m, settings, sessionmaker)
    else:
        from app.bot.onboarding import help_
        await help_(m, settings)


# ---------- плейлисты для автозагрузки (app/playlists.py) ----------

@router.message(Command("playlists"))
async def playlists_cmd(m: Message, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        text, markup = await pl.view(s, settings, m.from_user.id)
        await s.commit()
    await m.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "plv")
async def playlists_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    """Кнопка «📋 Как это работает» из подсказки — экран плейлистов."""
    async with sessionmaker() as s:
        text, markup = await pl.view(s, settings, c.from_user.id)
    await c.answer()
    await c.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("plw:"))
async def playlist_watch_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    """Выбрал режим для присланного плейлиста — начинаем следить; первую проверку сделает воркер."""
    _, code, pid = c.data.split(":", 2)
    if code not in pl.MODES or pl.problem(pid):
        await c.answer()
        return
    async with sessionmaker() as s:
        await repo.upsert_user(s, c.from_user)
        row, status = await pl.watch(s, settings, c.from_user.id, pid, pl.MODES[code])
        rt = await runtime.load(s, settings)
        key = await plans.plan_key_for(s, settings, c.from_user.id)
        await s.commit()
    if status == "limit":
        await c.answer()
        await c.message.answer(pl.limit_text(rt, key), reply_markup=kb.upsell(rt) if key == "free" else None)
        return
    await c.answer("Готово")
    try:
        await c.message.edit_text(f"📋 Режим: {pl.MODE_TITLES[row.mode]}. Проверяю плейлист — через минуту напишу, "
                                  "что в нём вижу.")
    except Exception:  # noqa: BLE001
        pass


@router.callback_query(F.data.startswith("plm:") | F.data.startswith("plx:"))
async def playlist_manage_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    """В /playlists: сменить режим или перестать следить."""
    from app.db.models import WatchedPlaylist
    parts = c.data.split(":")
    async with sessionmaker() as s:
        wp = await s.get(WatchedPlaylist, int(parts[1])) if parts[1].isdigit() else None
        if wp is None or wp.user_id != c.from_user.id or not wp.active:
            await c.answer("Плейлист не найден.", show_alert=True)
            return
        if parts[0] == "plx":
            wp.active = False
            note = "Больше не слежу"
        elif len(parts) > 2 and parts[2] in pl.MODES:
            wp.mode = pl.MODES[parts[2]]
            note = "Режим: " + pl.MODE_TITLES[wp.mode]
        else:
            await c.answer()
            return
        await s.flush()
        text, markup = await pl.view(s, settings, c.from_user.id)
        await s.commit()
    await c.answer(note)
    try:
        await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        pass


# ---------- статьи и тексты (app/reading.py) ----------

POST_MIN = 400      # пересланный пост или сообщение длиннее — делаем конспект текста
POST_LONG = 1500    # такой длинный текст — конспект самого текста, даже если в нём есть ссылки
ARTICLES_MAX = 3    # статей по ссылкам из одного сообщения


def _post_title(m: Message, body: str) -> tuple[str, str | None]:
    """Название и автор для пересланного поста: первая строка и канал или человек, от кого переслано."""
    o = m.forward_origin
    author = None
    if o is not None:
        for attr in ("chat", "sender_chat", "sender_user"):
            x = getattr(o, attr, None)
            if x is not None:
                author = getattr(x, "title", None) or getattr(x, "full_name", None)
                break
        author = author or getattr(o, "sender_user_name", None)
    first = body.strip().split("\n", 1)[0].strip()
    return ((first[:90] + "…") if len(first) > 90 else first) or "Текст", author


async def _text_summary(m: Message, settings: Settings, sessionmaker, arq: ArqRedis, text: str) -> bool:
    """Статья по ссылке или длинный текст (пересланный пост, сообщение) — сразу конспект. False — не наш случай."""
    import hashlib
    from app.services import articles
    body = articles.strip_urls(m.text or m.caption or "")
    urls = articles.find_urls(text)
    o = Origin.from_msg(m)
    if len(body) >= POST_LONG or (not urls and len(body) >= POST_MIN):
        vid = platforms.ext_id("message", hashlib.sha1(body.encode()).hexdigest())
        title, author = _post_title(m, body)
        async with sessionmaker() as s:
            await repo.upsert_user(s, m.from_user)
            if await s.get(ExtVideo, vid) is None:
                s.add(ExtVideo(id=vid, platform="message", url="", title=title[:500], author=author))
            if (await s.get(Video, vid)) is None or (await s.get(Video, vid)).segments is None:
                t = articles.to_transcript(vid, articles.Article(title, author, body), "text:post")
                await repo.save_transcript(s, VideoMeta(vid, title, author, link=""), t)
            await s.commit()
        await _enqueue_summary(o, settings, sessionmaker, arq, vid)
        return True
    if not urls:
        return False
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        vids = []
        for url in urls[:ARTICLES_MAX]:
            vid = platforms.ext_id("article", url)
            if await s.get(ExtVideo, vid) is None:
                s.add(ExtVideo(id=vid, platform="article", url=url))
            vids.append(vid)
        await s.commit()
    for vid in vids:
        await _enqueue_summary(o, settings, sessionmaker, arq, vid)
    return True


# ---------- ссылки (последним: ловит любой текст) ----------

async def _send_ext_card(send, chat_id: int, user_id: int, settings: Settings, sessionmaker, arq, vid: str,
                         auto: bool = True):
    """Карточка видео с RuTube, VK, Instagram…: конспект, текст, скачать. Название и размер дописываются в фоне;
    небольшой ролик (рилс, мем из X) фоновая задача сразу и скачает (auto)."""
    sizes = await downloads.cached_sizes(arq, vid)
    async with sessionmaker() as s:
        row = await s.get(ExtVideo, vid)
        markup, dl = await downloads.card_markup(s, settings, user_id, vid, sizes)
    card = await send(texts.ext_card(platforms.name_of(vid), row.url, row.title, row.author), reply_markup=markup,
                      link_preview_options=CARD_PREVIEW)
    if (auto or not dl.size or not row.title) and arq is not None:
        try:
            await arq.enqueue_job("card_sizes", chat_id=chat_id, message_id=card.message_id, user_id=user_id,
                                  video_id=vid, **({"auto": True} if auto else {}))
        except Exception:  # noqa: BLE001 — без названия и размера кнопки всё равно работают
            pass


def message_text(m: Message) -> str:
    """Текст сообщения вместе со ссылками, спрятанными в слова («смотрите на YouTube» — кликабельная ссылка),
    и ссылкой из превью. Так находятся ссылки и в пересланных постах из каналов и блогов."""
    parts = [m.text or m.caption or ""]
    for e in (m.entities or []) + (m.caption_entities or []):
        if getattr(e, "url", None):
            parts.append(e.url)
    preview = getattr(m, "link_preview_options", None)
    if preview is not None and isinstance(getattr(preview, "url", None), str):
        parts.append(preview.url)
    return "\n".join(p for p in parts if p)


_SHORTS = re.compile(r"youtube\.com/shorts/([\w-]{11})", re.I)
_ANY_URL = re.compile(r"https?://\S+|\b(?:www\.)?[a-z0-9-]+\.(?:com|ru|be|tv|me|net|org|io|video)/\S*", re.I)


@router.message(F.text | F.caption)
async def on_text(m: Message, settings: Settings, sessionmaker, arq: ArqRedis):
    text = message_text(m)
    ids = extract_video_ids(text)
    links = platforms.extract_links(text)       # RuTube, VK, Instagram…: скачивание, конспект и текст по речи
    if not ids and not links and (pid := pl.extract_playlist(text)):
        await m.answer(pl.problem(pid) or pl.OFFER, reply_markup=None if pl.problem(pid) else pl.offer_markup(pid))
        return
    if not ids and not links:
        ref = extract_channel_ref(text)
        if ref:
            await _start_follow(m, arq, sessionmaker, m.from_user, m.chat.id, channel_url=ref)
            return
        if await _text_summary(m, settings, sessionmaker, arq, text):   # статья по ссылке, пост, длинный текст
            return
        async with sessionmaker() as s:
            rt = await runtime.load(s, settings)
            v = await s.get(Video, rt.demo_video_id) if rt.demo_video_id else None
        demo = bool(v and load_summary(v.summary))
        username, _ = await referrals.bot_identity(m.bot)
        await m.answer(texts.need_link(bool(_ANY_URL.search(text)), username), disable_web_page_preview=True,
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                           InlineKeyboardButton(text="👀 Показать пример", callback_data="demo")]]) if demo
                       else kb.main_menu(settings.webapp_url))
        return
    skipped_over_max = max(0, len(ids) + len(links) - MAX_LINKS)
    ids = ids[:MAX_LINKS]
    links = links[:MAX_LINKS - len(ids)]
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        known = {v.id: v for v in (await s.execute(Video.__table__.select().where(Video.id.in_(ids)))).all()}
        for link in links:
            await platforms.remember(s, link)
        await s.commit()

    async def meta_for(vid: str) -> VideoMeta | None:
        v = known.get(vid)
        if v and v.title and v.title != vid:
            return VideoMeta(vid, v.title, v.author)
        try:  # название и канал — чтобы человек видел, что это за видео (oEmbed, без ключей)
            return await asyncio.wait_for(fetch_meta(vid, settings.generic_proxy_url or None), 6)
        except Exception:  # noqa: BLE001
            return None

    metas = await asyncio.gather(*(meta_for(v) for v in ids))
    if skipped_over_max:
        await m.answer(f"⚠️ За раз — не больше {MAX_LINKS} ссылок, остальные {skipped_over_max} пришлите отдельно.")
    shorts = set(_SHORTS.findall(text))   # ролики YouTube Shorts: небольшие — сразу и скачаем
    for vid, meta in zip(ids, metas):  # на каждое видео — карточка с выбором: конспект, расшифровка, скачать
        await _send_card(m.answer, m.chat.id, m.from_user.id, settings, sessionmaker, arq, vid, meta,
                         auto=vid in shorts)
    for link in links:
        await _send_ext_card(m.answer, m.chat.id, m.from_user.id, settings, sessionmaker, arq, link.id)

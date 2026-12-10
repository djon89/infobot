"""Плейлисты для автозагрузки: человек присылает ссылку на свой открытый (или «по ссылке») плейлист YouTube,
и всё, что он туда добавляет, бот сам присылает в личку — файлом, конспектом или и тем и другим.

- Режим на плейлист: download (скачать), summary (конспект), both (и то и другое) — выбирается кнопками
  при добавлении и меняется в /playlists. Можно завести разные плейлисты для разных режимов.
- Проверка: раз в playlist_minutes_free минут (по умолчанию 15), в Премиуме — playlist_minutes_premium (5).
  Сколько плейлистов: playlists_free (1) и playlists_premium (10). Всё — настройки в /set.
- Видео, которые уже лежали в плейлисте на момент подключения, не трогаем (state=seen) — только новые.
- Обычные лимиты тарифа действуют: если лимит кончился, новые видео ждут (pending) и обработаются, когда он
  обновится; человеку — одно сообщение об этом в сутки, а не на каждое видео. Ждут не дольше PENDING_DAYS.
- Обработка — теми же путями, что и кнопки «📝 Конспект» / «⬇️ Скачать» (лимиты, очередь, Премиум без очереди).
"""
import html
import logging
import re
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import func, select

from app import limits, plans, runtime
from app.config import Settings
from app.db.models import PlaylistItem, User, WatchedPlaylist, utcnow

log = logging.getLogger(__name__)

MODES = {"d": "download", "s": "summary", "b": "both"}
MODE_TITLES = {"download": "⬇️ скачивать", "summary": "📝 конспекты", "both": "📝 конспекты и ⬇️ скачивание"}
PER_RUN = 5               # сколько новых видео одного плейлиста запускать за одну проверку (не заваливать чат)
PENDING_DAYS = 14         # дольше ждать лимита не будем
GONE_AFTER = 3            # столько проверок подряд «плейлиста нет» — перестаём следить
NOTICE_EVERY = timedelta(hours=24)

_ID = r"([0-9A-Za-z_-]{10,64})"
_PLAYLIST = re.compile(r"(?:https?://)?(?:www\.|m\.|music\.)?youtube\.com/playlist\?(?:[^\s#]*&)?list=" + _ID)
_PRIVATE = {"WL": "«Смотреть позже»", "LL": "«Понравившиеся»", "LM": "«Понравившаяся музыка»"}


def extract_playlist(text: str) -> str | None:
    """Номер плейлиста из ссылки youtube.com/playlist?list=… (ссылки на видео с list= сюда не относятся)."""
    m = _PLAYLIST.search(text or "")
    if m:
        return m.group(1)
    if re.search(r"youtube\.com/playlist\?(?:[^\s#]*&)?list=(WL|LL|LM)\b", text or ""):
        return re.search(r"list=(WL|LL|LM)\b", text).group(1)
    return None


def problem(playlist_id: str) -> str | None:
    """Почему за этим списком следить нельзя (None — можно)."""
    if playlist_id in _PRIVATE:
        return (f"Список {_PRIVATE[playlist_id]} — личный, его видите только вы. Создайте обычный плейлист, "
                "откройте доступ «Открытый» или «Доступ по ссылке» и пришлите ссылку на него.")
    if playlist_id.startswith("RD"):
        return "Это «Микс» — YouTube собирает его сам и всё время меняет. Пришлите ссылку на свой плейлист."
    return None


def _minutes(rt, premium: bool) -> int:
    return int(rt.playlist_minutes_premium if premium else rt.playlist_minutes_free)


def slots(rt, plan_key: str) -> int | None:
    if plan_key == "owner":
        return None
    return int(rt.playlists_premium if plan_key == "premium" else rt.playlists_free)


async def user_playlists(s, user_id: int) -> list[WatchedPlaylist]:
    return (await s.execute(select(WatchedPlaylist).where(WatchedPlaylist.user_id == user_id, WatchedPlaylist.active)
                            .order_by(WatchedPlaylist.id))).scalars().all()


async def watch(s, settings: Settings, user_id: int, playlist_id: str, mode: str) -> tuple[WatchedPlaylist | None, str]:
    """Начать следить (или поменять режим). → (плейлист, «ok» | «limit»)."""
    rt = await runtime.load(s, settings)
    row = (await s.execute(select(WatchedPlaylist).where(WatchedPlaylist.user_id == user_id,
                                                         WatchedPlaylist.playlist_id == playlist_id))).scalar_one_or_none()
    if row is None or not row.active:
        cap = slots(rt, await plans.plan_key_for(s, settings, user_id))
        if cap is not None and len(await user_playlists(s, user_id)) >= cap:
            return None, "limit"
    if row is None:
        row = WatchedPlaylist(user_id=user_id, playlist_id=playlist_id, mode=mode, active=True, next_check_at=utcnow())
        s.add(row)
    else:
        if not row.active:
            row.scanned_at = None          # снова следим: что накопилось за перерыв, не трогаем
        row.mode, row.active, row.next_check_at, row.fail_count = mode, True, utcnow(), 0
    await s.flush()
    return row, "ok"


async def interval(s, settings: Settings, rt, user_id: int) -> timedelta:
    key = await plans.plan_key_for(s, settings, user_id)
    return timedelta(minutes=_minutes(rt, key in ("premium", "owner")))


async def sync(s, wp: WatchedPlaylist, title: str, ids: list[str]) -> tuple[bool, list[str]]:
    """Сверить плейлист с тем, что уже видели. → (это первая проверка, новые видео по порядку плейлиста)."""
    known = set((await s.execute(select(PlaylistItem.video_id).where(PlaylistItem.watched_id == wp.id))).scalars())
    first = wp.scanned_at is None
    new = [v for v in ids if v not in known]
    for vid in new:
        s.add(PlaylistItem(watched_id=wp.id, video_id=vid, state="seen" if first else "pending",
                           need_summary=wp.mode in ("summary", "both"), need_download=wp.mode in ("download", "both")))
    wp.title, wp.video_count, wp.scanned_at, wp.fail_count = (title or wp.title)[:300], len(ids), utcnow(), 0
    await s.flush()
    return first, ([] if first else new)


async def _allowed(s, settings: Settings, user_id: int, bucket: str, video_id: str) -> bool:
    if await limits.known(s, user_id, bucket, video_id):
        return True
    left = await limits.available(s, settings, user_id, bucket)
    return left is None or left > 0


def _origin(bot, user: User):
    """Как будто человек сам нажал кнопку: те же лимиты, очередь и сообщения, только в его личку."""
    from app.bot.handlers import Origin
    tg_user = SimpleNamespace(id=user.id, username=user.username, first_name=user.first_name,
                              language_code=user.language_code)

    async def reply(text, **kw):
        return await bot.send_message(user.id, text, **kw)

    async def ack(_text=None):
        return None
    return Origin(tg_user, user.id, reply, reply, ack, bot)


async def process(ctx, wp_id: int) -> dict:
    """Запустить обработку ждущих видео плейлиста. → {"started": n, "waiting": n}."""
    from app.bot import handlers
    from app.bot import keyboards as kb
    from app import texts
    bot, sm, settings, arq = ctx["bot"], ctx["sessionmaker"], ctx["settings"], ctx.get("redis")
    async with sm() as s:
        wp = await s.get(WatchedPlaylist, wp_id)
        user = await s.get(User, wp.user_id) if wp else None
        if wp is None or user is None or not wp.active or user.is_blocked:
            return {"started": 0, "waiting": 0}
        old = utcnow() - timedelta(days=PENDING_DAYS)
        for it in (await s.execute(select(PlaylistItem).where(PlaylistItem.watched_id == wp.id,
                                                              PlaylistItem.state == "pending",
                                                              PlaylistItem.created_at < old))).scalars():
            it.state = "skipped"
        items = (await s.execute(select(PlaylistItem).where(PlaylistItem.watched_id == wp.id,
                                                            PlaylistItem.state == "pending")
                                 .order_by(PlaylistItem.id))).scalars().all()
        await s.commit()
    o = _origin(bot, user)
    started, blocked, announced = 0, set(), False
    for it in items:
        if started >= PER_RUN:
            break
        todo = []
        async with sm() as s:
            if it.need_summary and await _allowed(s, settings, user.id, "summary", it.video_id):
                todo.append("summary")
            elif it.need_summary:
                blocked.add("summary")
            if it.need_download and await _allowed(s, settings, user.id, "download", it.video_id):
                todo.append("download")
            elif it.need_download:
                blocked.add("download")
        if not todo:
            continue
        if not announced:
            n = sum(1 for x in items if x.need_summary or x.need_download)
            await bot.send_message(user.id, f"📋 Новое в плейлисте «{html.escape(wp.title or wp.playlist_id)}»"
                                             + (f": {n} видео" if n > 1 else ""), disable_web_page_preview=True)
            announced = True
        try:
            if "summary" in todo:
                await handlers._enqueue_summary(o, settings, sm, arq, it.video_id)
            if "download" in todo:
                await handlers._enqueue_download(o, settings, sm, arq, it.video_id, "d", "d")
        except Exception:  # noqa: BLE001 — одно видео не должно останавливать весь плейлист
            log.exception("playlist %s: video %s failed to start", wp_id, it.video_id)
            continue
        started += 1
        async with sm() as s:
            row = await s.get(PlaylistItem, it.id)
            row.need_summary = row.need_summary and "summary" not in todo
            row.need_download = row.need_download and "download" not in todo
            if not row.need_summary and not row.need_download:
                row.state, row.done_at = "done", utcnow()
            await s.commit()
    async with sm() as s:
        waiting = (await s.execute(select(func.count()).select_from(PlaylistItem).where(
            PlaylistItem.watched_id == wp_id, PlaylistItem.state == "pending"))).scalar_one()
        wp = await s.get(WatchedPlaylist, wp_id)
        now = utcnow()
        notice = blocked and waiting and (wp.limit_notice_at is None or
                                          limits._aware(wp.limit_notice_at) < now - NOTICE_EVERY)
        if notice:
            wp.limit_notice_at = now
            rt = await runtime.load(s, settings)
            u = await limits.usage(s, settings, user.id, rt)
        await s.commit()
    if notice:
        what = " и ".join({"summary": "конспектов", "download": "скачиваний"}[b] for b in sorted(blocked, reverse=True))
        text = (f"⏳ В плейлисте «{html.escape(wp.title or wp.playlist_id)}» ждут {waiting} новых видео, но лимит "
                f"{what} на {texts.period(rt.limit_days)} закончился.")
        if u.reset_at:
            text += f" Обработаю их, когда лимит обновится — {texts.when(u.reset_at, settings.default_tz)}."
        if u.plan.key == "free":
            text += "\n\n" + texts.premium_offer(rt, texts.period(rt.limit_days))
        try:
            await bot.send_message(user.id, text, reply_markup=kb.upsell(rt) if u.plan.key == "free" else None)
        except Exception:  # noqa: BLE001
            log.warning("playlist %s: limit notice failed", wp_id)
    return {"started": started, "waiting": waiting}


async def check(ctx, wp_id: int) -> None:
    """Одна проверка плейлиста: что нового → обработать; ошибки — с отсрочкой; пропал — перестать следить."""
    from app.services.downloader import DownloadError, PlaylistGone
    bot, sm, settings = ctx["bot"], ctx["sessionmaker"], ctx["settings"]
    async with sm() as s:
        wp = await s.get(WatchedPlaylist, wp_id)
        if wp is None or not wp.active:
            return
        rt = await runtime.load(s, settings)
        step = await interval(s, settings, rt, wp.user_id)
        wp.next_check_at = utcnow() + step          # сразу — чтобы соседняя проверка не взяла его повторно
        playlist_id, user_id = wp.playlist_id, wp.user_id
        await s.commit()
    try:
        title, ids = await ctx["downloader"].playlist(playlist_id)
    except PlaylistGone:
        async with sm() as s:
            wp = await s.get(WatchedPlaylist, wp_id)
            wp.fail_count += 1
            gone = wp.fail_count >= GONE_AFTER or wp.scanned_at is None
            if gone:
                wp.active = False
            await s.commit()
        if gone:
            await _say(bot, user_id, "❌ Не могу открыть плейлист — его удалили или закрыли. Сделайте его «Открытым» "
                                     "или «Доступ по ссылке» и пришлите ссылку ещё раз.")
        return
    except DownloadError as e:
        log.warning("playlist %s check failed: %s", playlist_id, e)
        async with sm() as s:
            wp = await s.get(WatchedPlaylist, wp_id)
            wp.fail_count += 1
            wp.next_check_at = utcnow() + step * min(6, 1 + wp.fail_count)   # YouTube не отвечает — реже
            await s.commit()
        return
    async with sm() as s:
        wp = await s.get(WatchedPlaylist, wp_id)
        first, new = await sync(s, wp, title, ids)
        mode, minutes = wp.mode, int(step.total_seconds() // 60)
        await s.commit()
    if first:
        await _say(bot, user_id,
                   f"✅ Слежу за плейлистом «{html.escape(title)}» — {MODE_TITLES[mode]}.\n\n"
                   f"Сейчас в нём {len(ids)} видео — их не трогаю. Всё, что вы добавите дальше, пришлю сюда сам: "
                   f"проверяю раз в {minutes} мин. Настройки — /playlists")
        return
    await process(ctx, wp_id)          # новые видео и те, что ждали, пока обновится лимит


async def _say(bot, user_id: int, text: str) -> None:
    try:
        await bot.send_message(user_id, text, disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        log.warning("playlist message to %s failed", user_id)


async def due(s, now=None, limit: int = 40) -> list[int]:
    now = now or utcnow()
    return list((await s.execute(select(WatchedPlaylist.id).where(WatchedPlaylist.active,
                                                                  WatchedPlaylist.next_check_at <= now)
                                 .order_by(WatchedPlaylist.next_check_at).limit(limit))).scalars())


_running = False


async def tick(ctx) -> int:
    """Воркер, раз в минуту: проверить плейлисты, которым пора. Если прошлый проход ещё идёт — пропускаем."""
    import asyncio
    global _running
    if _running:
        return 0
    _running = True
    try:
        async with ctx["sessionmaker"]() as s:
            ids = await due(s)
        sem = asyncio.Semaphore(4)              # к YouTube — не больше 4 запросов одновременно

        async def one(wp_id: int):
            async with sem:
                try:
                    await check(ctx, wp_id)
                except Exception:  # noqa: BLE001
                    log.exception("playlist %s check crashed", wp_id)
        await asyncio.gather(*(one(i) for i in ids))
        return len(ids)
    finally:
        _running = False


# ---------- экраны бота ----------

OFFER = ("📋 <b>Плейлист для автозагрузки</b>\n\n"
         "Добавляйте в этот плейлист видео на YouTube — я сам пришлю их сюда. Что делать с новыми видео?\n\n"
         "<i>Плейлист должен быть «Открытый» или «Доступ по ссылке». Видео, которые уже в нём есть, не трогаю.</i>")


def offer_markup(playlist_id: str):
    from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[
        [B(text="📝 Конспекты", callback_data=f"plw:s:{playlist_id}"),
         B(text="⬇️ Скачивать", callback_data=f"plw:d:{playlist_id}")],
        [B(text="📝 + ⬇️ И то и другое", callback_data=f"plw:b:{playlist_id}")]])


def limit_text(rt, plan_key: str) -> str:
    cap = slots(rt, plan_key)
    if plan_key == "free":
        return (f"На бесплатном тарифе можно следить за {cap} плейлистом. Уберите старый в /playlists "
                f"или подключите Премиум — до {rt.playlists_premium} плейлистов и проверка раз в "
                f"{rt.playlist_minutes_premium} мин.")
    return f"Можно следить не больше чем за {cap} плейлистами — уберите один в /playlists."


async def view(s, settings: Settings, user_id: int):
    """Экран /playlists: за чем слежу, режим, сколько обработано и ждёт; кнопки режима и «не следить»."""
    from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup
    rt = await runtime.load(s, settings)
    key = await plans.plan_key_for(s, settings, user_id)
    rows_ = await user_playlists(s, user_id)
    minutes = _minutes(rt, key in ("premium", "owner"))
    if not rows_:
        cap = slots(rt, key)
        return ("📋 <b>Плейлисты для автозагрузки</b>\n\n"
                "Создайте на YouTube плейлист, откройте доступ («Открытый» или «Доступ по ссылке») и пришлите мне "
                "ссылку на него. Всё, что вы туда добавите, я сам пришлю сюда: файлом, конспектом или и тем и другим.\n\n"
                f"Проверяю раз в {minutes} мин. Можно {'сколько угодно плейлистов' if cap is None else f'плейлистов: {cap}'}."
                + (f" В Премиуме — до {rt.playlists_premium} и раз в {rt.playlist_minutes_premium} мин."
                   if key == "free" else "")), None
    lines = ["📋 <b>Плейлисты для автозагрузки</b>", f"Проверяю раз в {minutes} мин.", ""]
    kb = []
    for i, wp in enumerate(rows_, 1):
        counts = dict((await s.execute(select(PlaylistItem.state, func.count()).where(
            PlaylistItem.watched_id == wp.id).group_by(PlaylistItem.state))).all())
        title = html.escape((wp.title or "проверяю…")[:60])
        line = f"{i}. «{title}» — {MODE_TITLES[wp.mode]}"
        if counts.get("done"):
            line += f" · прислал: {counts['done']}"
        if counts.get("pending"):
            line += f" · ждут лимита: {counts['pending']}"
        lines.append(line)
        mark = {m: ("✅ " if wp.mode == full else "") for m, full in MODES.items()}
        kb.append([B(text=f"{i}. {mark['s']}📝", callback_data=f"plm:{wp.id}:s"),
                   B(text=f"{mark['d']}⬇️", callback_data=f"plm:{wp.id}:d"),
                   B(text=f"{mark['b']}📝+⬇️", callback_data=f"plm:{wp.id}:b"),
                   B(text="✖️ Не следить", callback_data=f"plx:{wp.id}")])
    lines += ["", "Кнопки: 📝 — конспекты, ⬇️ — скачивать, 📝+⬇️ — и то и другое. Новый плейлист — просто пришлите ссылку."]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)

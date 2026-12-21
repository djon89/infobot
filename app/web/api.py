"""API приложения внутри Telegram. Каждый запрос подписан Telegram (заголовок X-Init-Data) — из подписи берём,
кто это; чужие данные не видны. Ответы — JSON."""
import html
import json
import logging
import re
import time
from types import SimpleNamespace

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web
from sqlalchemy import func, select

from app import billing, downloads, library, limits, offers, plans, referrals, render, runtime, texts, yt_connect
from app import playlists as pl
from app.config import Settings
from app.db import repo
from app.db import subs_repo as sr
from app.db.models import Channel, ExtVideo, FeedVideo, PlaylistItem, Video, VideoExtra, WatchedPlaylist
from app.services import platforms
from app.services.downloader import QUALITY_LABELS
from app.services.feeds import extract_channel_ref
from app.services.summarizer import load_summary
from app.services.youtube import extract_video_ids

log = logging.getLogger(__name__)

MAX_AGE = 7 * 24 * 3600          # подпись Telegram старше недели не принимаем
LIBRARY_PAGE = 24
QUALITIES = ("360", "480", "720", "1080", "best", "audio")


class Unauthorized(web.HTTPUnauthorized):
    pass


def check_init_data(init_data: str, token: str, now: float | None = None) -> dict:
    """Проверить подпись Telegram и вернуть пользователя {id, first_name, username, language_code}."""
    try:
        data = safe_parse_webapp_init_data(token, init_data)
    except ValueError as e:
        raise Unauthorized(text="bad signature") from e
    if data.user is None:
        raise Unauthorized(text="no user")
    auth = data.auth_date.timestamp() if data.auth_date else 0
    if (now or time.time()) - auth > MAX_AGE:
        raise Unauthorized(text="expired")
    u = data.user
    return {"id": u.id, "first_name": u.first_name, "username": u.username, "language_code": u.language_code}


def thumb(video_id: str) -> str | None:
    return None if platforms.is_ext(video_id) else f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


def _title(v, ex) -> str:
    """Название видео; у скачанного без конспекта в videos могло остаться только его номер — берём из описания."""
    if v is not None and v.title and v.title != v.id:
        return v.title
    return (ex and ex.title) or "Видео"


def _read_minutes(d: dict) -> int:
    """Сколько минут читать конспект целиком (≈180 слов в минуту)."""
    words = len(json.dumps(d, ensure_ascii=False).split())
    return max(1, round(words / 180))


def _marks(m: dict) -> dict:
    return {k: (v or "") for k, v in (m or {}).items()}


class Api:
    def __init__(self, settings: Settings, sessionmaker, arq, bot):
        self.s, self.sm, self.arq, self.bot = settings, sessionmaker, arq, bot

    # ---------- общее ----------

    async def user(self, request) -> SimpleNamespace:
        u = check_init_data(request.headers.get("X-Init-Data", ""), self.s.bot_token)
        tg = SimpleNamespace(**u)
        async with self.sm() as s:
            await repo.upsert_user(s, tg)
            allowed = await self._allowed(s, u["id"])
            await s.commit()
        if not allowed:
            raise web.HTTPForbidden(text="closed")
        return tg

    async def _allowed(self, s, user_id: int) -> bool:
        rt = await runtime.load(s, self.s)
        if rt.access_mode != "allowlist" or user_id in self.s.owner_ids:
            return True
        return await runtime.is_allowed(s, self.s, user_id) or bool(await plans.active_subscription(s, user_id))

    def _origin(self, tg):
        from app.bot.handlers import Origin

        async def reply(text, **kw):
            return await self.bot.send_message(tg.id, text, **kw)

        async def ack(_text=None):
            return None
        return Origin(tg, tg.id, reply, reply, ack, self.bot)

    # ---------- профиль ----------

    async def me(self, request):
        tg = await self.user(request)
        async with self.sm() as s:
            rt = await runtime.load(s, self.s)
            u = await limits.usage(s, self.s, tg.id, rt)
            sub = await plans.active_subscription(s, tg.id)
            active = await offers.active(s, tg.id)
        username, name = await referrals.bot_identity(self.bot)

        def bucket(b):
            return {"used": u.used[b], "limit": u.limit(b), "bonus": u.bonus_left(b)}
        prices = [{"key": "month", "rub": rt.price_rub, "stars": rt.price_stars, "title": "Месяц"},
                  {"key": "year", "rub": rt.year_rub, "stars": rt.year_stars, "title": "Год",
                   "saving": texts.year_saving(rt)}]
        if "sale" in active:
            prices[0] = {"key": "sale", "rub": rt.sale_rub, "stars": rt.sale_stars, "title": "Месяц со скидкой",
                         "old_rub": rt.price_rub, "until": active["sale"].isoformat()}
        if "week" in active and not sub:
            prices.insert(0, {"key": "week", "rub": rt.week_rub, "stars": rt.week_stars, "title": "Неделя",
                              "until": active["week"].isoformat()})
        return web.json_response({
            "user": {"id": tg.id, "first_name": tg.first_name},
            "plan": {"key": u.plan.key, "title": u.plan.title, "max_quality": u.plan.max_quality,
                     "until": sub.expires_at.isoformat() if sub else None, "auto_renew": bool(sub and sub.auto_renew)},
            "limits": {"summary": bucket("summary"), "download": bucket("download"), "days": u.window_days,
                       "short": {"used": u.short[0], "limit": u.short[1]} if u.short else None,
                       "short_unlimited": u.plan.key == "premium",
                       "reset_at": u.reset_at.isoformat() if u.reset_at else None},
            "bot": {"username": username, "name": name},
            "invite": referrals.ref_link(username, tg.id) if username else None,
            "prices": [] if (sub and sub.auto_renew) else prices,
            "platforms": platforms.SUPPORTED,
        })

    async def invoice(self, request):
        tg = await self.user(request)
        product = request.match_info["product"]
        if product not in billing.PRODUCTS:
            raise web.HTTPNotFound()
        async with self.sm() as s:
            rt = await runtime.load(s, self.s)
            p = billing.PRODUCTS[product]
            if p.offer and not await offers.usable(s, tg.id, p.offer):
                return web.json_response({"ok": False, "error": "Это предложение уже не действует."})
        return web.json_response({"ok": True, "url": await billing.create_link(self.bot, rt, product)})

    # ---------- библиотека и видео ----------

    async def library(self, request):
        tg = await self.user(request)
        flt = request.query.get("filter", "a")
        flt = flt if flt in library.VIEWS else "a"
        page = int(request.query.get("page", "0") or 0)
        q = (request.query.get("q") or "").strip()[:100] or None
        async with self.sm() as s:
            rows, counts, page, pages = await library.page(s, tg.id, flt, page, q, size=LIBRARY_PAGE)
            states = await library.states_for(s, tg.id, [it.video_id for it, *_ in rows])
        items = [{"video_id": it.video_id, "title": _title(v, ex), "author": v.author or (ex.author if ex else None),
                  "thumb": thumb(it.video_id), "marks": _marks(m), "state": states[it.video_id],
                  "added_at": it.added_at.isoformat() if it.added_at else None, "tag": tg_}
                 for it, v, ex, m, tg_ in rows]
        return web.json_response({"items": items, "counts": counts, "page": page, "pages": pages})

    async def video(self, request):
        tg = await self.user(request)
        vid = request.match_info["vid"]
        async with self.sm() as s:
            if platforms.is_ext(vid):
                row = await s.get(ExtVideo, vid)
                if row is None:
                    raise web.HTTPNotFound()
                v = await s.get(Video, vid)
                summary = load_summary(v.summary if v else None)
                mine = await library.has(s, tg.id, vid, "summary")
                is_file = platforms.is_file(vid) or platforms.is_text(vid)    # скачивать нечего
                # конспект и текст других площадок и файлов — по речи (app/speech.py), статей — по тексту
                info = {"video_id": vid, "title": row.title or f"Видео · {platforms.name_of(vid)}",
                        "author": row.author, "url": row.url if platforms.has_link(vid) else None,
                        "site": platforms.name_of(vid),
                        "thumb": None, "can_summary": True, "is_file": is_file,
                        "summary": summary if (summary and mine) else None, "summary_ready": bool(summary)}
            else:
                v = await s.get(Video, vid)
                ex = await s.get(VideoExtra, vid)
                fv = await s.get(FeedVideo, vid) if v is None and ex is None else None   # из ленты канала
                if fv is not None:
                    ch = await s.get(Channel, fv.channel_id)
                    ex = SimpleNamespace(title=fv.title, author=ch.title if ch else None)
                summary = load_summary(v.summary if v else None)
                mine = await library.has(s, tg.id, vid, "summary")
                info = {"video_id": vid, "title": _title(v, ex),
                        "author": (v and v.author) or (ex and ex.author), "url": f"https://www.youtube.com/watch?v={vid}",
                        "site": "YouTube", "thumb": thumb(vid), "can_summary": True,
                        # готовый конспект показываем тем, у кого он в библиотеке (иначе — по обычному лимиту в чате)
                        "summary": summary if (summary and mine) else None, "summary_ready": bool(summary)}
            marks = (await library.marks_for(s, tg.id, [vid])).get(vid, {})
            plan = await plans.plan_for(s, self.s, tg.id)
            hd = plan.max_quality is not None and bool(await limits.hd_left(s, tg.id))
            ready = await downloads.ready_files(s, vid)
            in_lib = await library.by_video(s, tg.id, vid) is not None
            state = (await library.states_for(s, tg.id, [vid]))[vid] if in_lib else None
            got = await downloads.last_download(s, tg.id, vid, marks.get("download"))
            tag = await library.tag_for(s, tg.id, vid, create=False)
            if platforms.is_file(vid) or platforms.is_text(vid):   # файл и так в чате, у текста — нечего скачивать
                quals, pending = [], False
            else:
                quals, pending = await self._qualities(s, tg.id, vid, plan, hd, ready)
        if info["summary"]:   # конспект — в том же виде, что в чате
            info["summary_html"] = render.summary_web(vid, info["summary"])
            info["short_html"] = render.short_web(vid, info["summary"])
            info["summary_info"] = {"ideas": len(info["summary"].get("ideas") or []),
                                    "minutes": _read_minutes(info["summary"])}
        f = ready.get(got) if got else None
        info.update({"marks": _marks(marks), "tag": tag, "state": state, "qualities": quals, "sizes_pending": pending,
                     "downloaded": {"quality": got, "label": QUALITY_LABELS.get(got, got), "ready": f is not None,
                                    "size": f.size if f else None, "audio": got == "audio"} if got else None})
        return web.json_response(info)

    async def library_state(self, request):
        """Отметки «📖 прочитано», «👁 просмотрено», «🗄 в архив» — сразу для одного или нескольких видео.
        Тело: {"video_ids": [...], "read"/"watched"/"archived": true|false}."""
        tg = await self.user(request)
        body = await request.json() if request.can_read_body else {}
        ids = body.get("video_ids")
        flags = {k: body[k] for k in ("read", "watched", "archived") if isinstance(body.get(k), bool)}
        if not isinstance(ids, list) or not ids or len(ids) > 200 or not flags \
                or not all(isinstance(v, str) and len(v) <= 16 for v in ids):
            raise web.HTTPBadRequest(text="bad state")
        async with self.sm() as s:
            done = [v for v in dict.fromkeys(ids) if await library.set_state(s, tg.id, v, **flags)]
            await s.commit()
        return web.json_response({"ok": True, "count": len(done)})

    async def _qualities(self, s, user_id: int, vid: str, plan, hd: bool, ready: dict) -> tuple[list, bool]:
        """Качества для кнопки «Скачать», как в чате: размер (точный у готового файла, примерный «~» по проверке
        форматов), ⚡ — файл уже в Telegram и придёт мгновенно, 💎 — в Премиуме, 🎁 — бонус HD, ✂️ — придёт частями.
        Второе значение — размеры ещё считаются (проверка форматов поставлена в очередь)."""
        sizes = await downloads.cached_sizes(self.arq, vid)
        pending = False
        if sizes is None:
            pending = not await self._probe_failed(vid)
            if pending:
                await self._ask_sizes(vid)
        us = await repo.get_user_settings(s, user_id, self.s.default_quality, self.s.default_audio)
        default = plans.cap_quality(plan, us.quality)
        out = []
        for q in QUALITIES:
            f = ready.get(q)
            size = (f.size if f and f.size else None) or (sizes or {}).get(q)
            if sizes and q not in sizes and not f:
                continue                                   # такого качества у видео нет
            if size and size > self.s.max_download_bytes and not f:
                continue                                   # такое большое бот не скачивает даже частями
            allowed = plans.quality_allowed(plan, q)
            out.append({"key": q, "label": QUALITY_LABELS[q], "size": size, "exact": bool(f and f.size),
                        "cached": f is not None, "parts": bool(size and size > self.s.max_upload_bytes),
                        "default": q == default,
                        "locked": not allowed and not (hd and limits.hd_allows(q)),
                        "gift": not allowed and hd and limits.hd_allows(q)})
        return out, pending

    async def _probe_failed(self, vid: str) -> bool:
        try:
            return bool(await self.arq.get(downloads.probe_fail_key(vid)))
        except Exception:  # noqa: BLE001
            return False

    async def _ask_sizes(self, vid: str) -> None:
        try:
            await self.arq.enqueue_job("probe_sizes", video_id=vid, _job_id=f"app_sizes:{vid}")
        except Exception:  # noqa: BLE001 — без размеров кнопки всё равно работают
            log.exception("probe_sizes enqueue failed")

    async def sizes(self, request):
        """Размеры качеств, когда фоновая проверка форматов закончилась (приложение спрашивает раз в пару секунд)."""
        tg = await self.user(request)
        vid = request.match_info["vid"]
        async with self.sm() as s:
            plan = await plans.plan_for(s, self.s, tg.id)
            hd = plan.max_quality is not None and bool(await limits.hd_left(s, tg.id))
            quals, pending = await self._qualities(s, tg.id, vid, plan, hd, await downloads.ready_files(s, vid))
        return web.json_response({"qualities": quals, "pending": pending})

    async def resend(self, request):
        """«Видео в чат»: уже скачанное видео приходит в чат заново — мгновенно и без лимита.
        (На старое сообщение в личке с ботом Telegram ссылку дать не позволяет.)"""
        from app.worker import tasks
        tg = await self.user(request)
        vid = request.match_info["vid"]
        async with self.sm() as s:
            marks = (await library.marks_for(s, tg.id, [vid])).get(vid, {})
            got = await downloads.last_download(s, tg.id, vid, marks.get("download"))
        quality = got or ""            # только то качество, в котором человек сам скачивал (не обход тарифа)
        if quality not in QUALITIES:
            return web.json_response({"ok": False, "reason": "not_downloaded",
                                      "message": "Это видео вы ещё не скачивали."})
        ctx = {"bot": self.bot, "settings": self.s, "sessionmaker": self.sm, "redis": self.arq}
        if not await tasks.resend_ready(ctx, user_id=tg.id, chat_id=tg.id, video_id=vid, quality=quality):
            return web.json_response({"ok": False, "reason": "no_file",
                                      "message": "Готового файла уже нет — выберите качество, скачаю заново."})
        return web.json_response({"ok": True, "message": "Видео уже в чате"})

    async def tag_to_chat(self, request):
        """Хештег видео — сообщением в чат: нажатие на него покажет всё по этому видео (конспект, файл, текст)."""
        tg = await self.user(request)
        vid = request.match_info["vid"]
        async with self.sm() as s:
            tag = await library.tag_for(s, tg.id, vid, create=False)
            v = await s.get(Video, vid) if tag else None
        if not tag:
            raise web.HTTPNotFound()
        title = html.escape(v.title) if v and v.title and v.title != vid else "это видео"
        await self.bot.send_message(tg.id, f"🔖 {tag} — нажмите на хештег, и Telegram покажет в этом чате всё "
                                           f"по видео «{title}»: конспект, файл и текст.")
        return web.json_response({"ok": True, "message": "Хештег в чате — нажмите на него", "tag": tag})

    async def action(self, request):
        """«Конспект», «Скачать», «Текст видео» — как кнопки в чате; результат придёт в чат с ботом."""
        from app.bot import handlers
        tg = await self.user(request)
        vid = request.match_info["vid"]
        body = await request.json() if request.can_read_body else {}
        what = body.get("action")
        quality = str(body.get("quality") or "d")
        if what not in ("summary", "download", "transcript") or (quality != "d" and quality not in QUALITIES):
            raise web.HTTPBadRequest(text="bad action")
        if (platforms.is_file(vid) or platforms.is_text(vid)) and what == "download":
            raise web.HTTPBadRequest(text="file is already in chat")
        bucket = what
        async with self.sm() as s:
            plan = await plans.plan_for(s, self.s, tg.id)
            if what == "download" and quality != "d" and not plans.quality_allowed(plan, quality) and not (
                    limits.hd_allows(quality) and await limits.hd_left(s, tg.id)):
                return web.json_response({"ok": False, "reason": "premium_quality",
                                          "message": "Это качество — в Премиуме."})
            known = await limits.known(s, tg.id, bucket, vid)
            left = None if known else await limits.available(s, self.s, tg.id, bucket)
        if left is not None and left <= 0:
            return web.json_response({"ok": False, "reason": "limit",
                                      "message": "Лимит на эту неделю закончился."})
        o = self._origin(tg)
        if what == "summary":
            await handlers._enqueue_summary(o, self.s, self.sm, self.arq, vid)
        elif what == "transcript":
            await handlers._enqueue_transcript(o, self.s, self.sm, self.arq, vid)
        else:
            await handlers._enqueue_download(o, self.s, self.sm, self.arq, vid, quality, "d" if quality != "audio"
                                             else "orig")
        return web.json_response({"ok": True, "message": {"summary": "Конспект придёт в чат с ботом",
                                                          "transcript": "Текст видео придёт в чат с ботом",
                                                          "download": "Файл придёт в чат с ботом"}[what]})

    async def link(self, request):
        """Вставили ссылку: видео YouTube, видео другой площадки, канал или плейлист — что это и что с ним можно."""
        tg = await self.user(request)
        text = str((await request.json()).get("text") or "")[:2000]
        ids = extract_video_ids(text)
        if ids:
            vid = ids[0]
            async with self.sm() as s:
                v = await s.get(Video, vid)
            if v is None or v.title == vid:
                from app.services.youtube import fetch_meta
                try:
                    meta = await fetch_meta(vid, self.s.generic_proxy_url or None)
                    async with self.sm() as s:
                        await repo.ensure_video(s, vid, meta.title, meta.author)
                        await s.commit()
                except Exception:  # noqa: BLE001
                    pass
            return web.json_response({"kind": "video", "video_id": vid})
        links = platforms.extract_links(text)
        if links:
            async with self.sm() as s:
                await platforms.remember(s, links[0])
                await s.commit()
            return web.json_response({"kind": "video", "video_id": links[0].id})
        if (pid := pl.extract_playlist(text)):
            if (why := pl.problem(pid)):
                return web.json_response({"kind": "error", "message": why})
            return web.json_response({"kind": "playlist", "playlist_id": pid})
        if (ref := extract_channel_ref(text)):
            await self.arq.enqueue_job("follow_channel", user_id=tg.id, chat_id=tg.id,
                                       status_message_id=(await self.bot.send_message(tg.id, "🔎 Ищу канал…")).message_id,
                                       channel_url=ref)
            return web.json_response({"kind": "channel", "message": "Добавляю канал — ответ придёт в чат"})
        return web.json_response({"kind": "error", "message": texts.need_link(bool(text.strip()))
                                  .split("\n\n")[0].replace("🤔 ", "")})

    # ---------- каналы ----------

    async def channels(self, request):
        tg = await self.user(request)
        async with self.sm() as s:
            chans = await sr.user_channels(s, tg.id)
            feed = await sr.recent_videos_for(s, tg.id, limit=40, offset=int(request.query.get("offset", "0") or 0))
            marks = await library.marks_for(s, tg.id, [v.video_id for v, _ in feed])
            rt = await runtime.load(s, self.s)
            cap = (await plans.plan_for(s, self.s, tg.id, rt)).channels
        return web.json_response({
            "channels": [{"id": c.id, "title": c.title} for c in chans],
            "limit": cap,
            "can_import": yt_connect.ready(self.s),     # /import подписок из YouTube работает, только если есть ключи Google
            "feed": [{"video_id": v.video_id, "title": v.title, "channel": c.title, "channel_id": c.id,
                      "published_at": v.published_at.isoformat() if v.published_at else None,
                      "thumb": thumb(v.video_id), "marks": _marks(marks.get(v.video_id, {}))} for v, c in feed],
        })

    async def follow(self, request):
        """Добавить канал из приложения: ссылка на канал, @имя или ссылка на любое его видео.
        Добавляет фоновая задача (как в чате); карточка канала с последними видео придёт в чат."""
        tg = await self.user(request)
        text = str((await request.json()).get("text") or "").strip()[:500]
        ref = extract_channel_ref(text)
        if ref is None and re.fullmatch(r"@[\w.\-]{3,100}", text):
            ref = f"https://www.youtube.com/{text}"
        if ref is None and re.fullmatch(r"UC[\w-]{22}", text):
            ref = f"https://www.youtube.com/channel/{text}"
        vids = [] if ref else extract_video_ids(text)
        if not ref and not vids:
            return web.json_response({"ok": False, "reason": "bad", "message":
                                      "Не похоже на YouTube-канал. Вставьте ссылку на канал, его @имя "
                                      "или ссылку на любое его видео."})
        async with self.sm() as s:
            rt = await runtime.load(s, self.s)
            plan = await plans.plan_for(s, self.s, tg.id, rt)
            if await plans.channel_slots(s, plan, tg.id) == 0:
                return web.json_response({"ok": False, "reason": "limit", "message": texts.channels_full(plan, rt)
                                          .replace(" Подробнее: /premium", "").replace("в /channels", "здесь")})
        status = await self.bot.send_message(tg.id, "🔎 Ищу канал…")
        kw = {"channel_url": ref} if ref else {"video_id": vids[0]}
        await self.arq.enqueue_job("follow_channel", user_id=tg.id, chat_id=tg.id,
                                   status_message_id=status.message_id, **kw)
        return web.json_response({"ok": True, "message": "Добавляю канал…"})

    async def unfollow(self, request):
        tg = await self.user(request)
        async with self.sm() as s:
            await sr.unfollow(s, tg.id, request.match_info["cid"])
            await s.commit()
        return web.json_response({"ok": True})

    # ---------- плейлисты ----------

    async def playlists(self, request):
        tg = await self.user(request)
        async with self.sm() as s:
            rows = await pl.user_playlists(s, tg.id)
            out = []
            for wp in rows:
                counts = dict((await s.execute(select(PlaylistItem.state, func.count()).where(
                    PlaylistItem.watched_id == wp.id).group_by(PlaylistItem.state))).all())
                out.append({"id": wp.id, "title": wp.title, "mode": wp.mode, "videos": wp.video_count,
                            "done": counts.get("done", 0), "pending": counts.get("pending", 0),
                            "url": f"https://www.youtube.com/playlist?list={wp.playlist_id}"})
            rt = await runtime.load(s, self.s)
            key = await plans.plan_key_for(s, self.s, tg.id)
        return web.json_response({"playlists": out, "slots": pl.slots(rt, key),
                                  "minutes": pl._minutes(rt, key in ("premium", "owner"))})

    async def playlist_add(self, request):
        tg = await self.user(request)
        body = await request.json()
        pid, mode = str(body.get("playlist_id") or ""), body.get("mode")
        if mode not in pl.MODE_TITLES or not pid or pl.problem(pid):
            raise web.HTTPBadRequest(text="bad playlist")
        async with self.sm() as s:
            row, status = await pl.watch(s, self.s, tg.id, pid, mode)
            rt = await runtime.load(s, self.s)
            key = await plans.plan_key_for(s, self.s, tg.id)
            await s.commit()
        if status == "limit":
            return web.json_response({"ok": False, "message": html.unescape(pl.limit_text(rt, key))})
        return web.json_response({"ok": True, "message": "Слежу за плейлистом — подтверждение придёт в чат"})

    async def playlist_update(self, request):
        tg = await self.user(request)
        body = await request.json() if request.can_read_body else {}
        async with self.sm() as s:
            wp = await s.get(WatchedPlaylist, int(request.match_info["wid"]))
            if wp is None or wp.user_id != tg.id or not wp.active:
                raise web.HTTPNotFound()
            if request.method == "DELETE":
                wp.active = False
            elif body.get("mode") in pl.MODE_TITLES:
                wp.mode = body["mode"]
            await s.commit()
        return web.json_response({"ok": True})


def routes(api: Api) -> list:
    return [
        web.get("/api/me", api.me),
        web.post("/api/invoice/{product}", api.invoice),
        web.get("/api/library", api.library),
        web.post("/api/library/state", api.library_state),
        web.get("/api/video/{vid}", api.video),
        web.post("/api/video/{vid}/action", api.action),
        web.get("/api/video/{vid}/sizes", api.sizes),
        web.post("/api/video/{vid}/resend", api.resend),
        web.post("/api/video/{vid}/tag", api.tag_to_chat),
        web.post("/api/link", api.link),
        web.get("/api/channels", api.channels),
        web.post("/api/channels", api.follow),
        web.delete("/api/channels/{cid}", api.unfollow),
        web.get("/api/playlists", api.playlists),
        web.post("/api/playlists", api.playlist_add),
        web.post("/api/playlists/{wid}", api.playlist_update),
        web.delete("/api/playlists/{wid}", api.playlist_update),
    ]

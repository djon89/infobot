"""Мягкое знакомство с возможностями бота: после удачного конспекта или скачивания иногда — одна подсказка
о том, чем человек ещё не пользовался.

- Только сразу после действия (человек в чате и видит результат), а не сообщением «из ниоткуда».
- Каждая подсказка — один раз за всё время; между подсказками — не меньше GAP (вместе с подсказкой после первого
  конспекта и «поделитесь» — они тоже считаются).
- Порядок — от самого полезного в этот момент: скачал видео, но не делал конспектов → про конспекты; смотрит одного
  автора → про сводку канала; только YouTube → про другие площадки; потом — плейлисты, @бот в чатах, свой YouTube.
- Владельцу не показываем. Отметки — в UserProfile.tips («tip:<ключ>», «tiplast:<unix>»).
"""
import logging
import time
from datetime import timedelta, timezone

from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup
from sqlalchemy import func, select

from app import referrals, yt_connect
from app.db.models import GoogleAccount, Job, UserChannel, WatchedPlaylist
from app.services import platforms

log = logging.getLogger(__name__)

GAP = timedelta(days=2)
DONE_KINDS = ("youtube_summary", "youtube_video", "transcript", "deep_dive")


def _stamps(tips: list, prefix: str) -> list[int]:
    return [int(t[len(prefix):]) for t in tips if isinstance(t, str) and t.startswith(prefix) and t[len(prefix):].isdigit()]


def last_hint(prof) -> float:
    """Когда бот последний раз что-то подсказывал этому человеку (unix-время; 0 — никогда)."""
    tips = list(prof.tips or [])
    times = _stamps(tips, "tiplast:") + _stamps(tips, "share:")
    if prof.first_summary_at:
        at = prof.first_summary_at
        times.append(int((at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()))
    return max(times, default=0)


async def _stats(s, user_id: int) -> dict:
    async def count(q) -> int:
        return (await s.execute(q)).scalar_one()
    done = (Job.user_id == user_id, Job.status == "done")
    return {
        "done": await count(select(func.count()).select_from(Job).where(*done, Job.kind.in_(DONE_KINDS))),
        "summaries": await count(select(func.count()).select_from(Job).where(*done, Job.kind == "youtube_summary")),
        "downloads": await count(select(func.count()).select_from(Job).where(*done, Job.kind == "youtube_video")),
        "other_sites": await count(select(func.count()).select_from(Job).where(*done, Job.kind == "youtube_video",
                                                                                Job.target.like(".%"))),
        "channels": await count(select(func.count()).select_from(UserChannel).where(UserChannel.user_id == user_id)),
        "playlists": await count(select(func.count()).select_from(WatchedPlaylist)
                                 .where(WatchedPlaylist.user_id == user_id)),
        "google": await s.get(GoogleAccount, user_id) is not None,
    }


def choose(event: str, video_id: str, st: dict, shown: set[str], youtube_ready: bool) -> str | None:
    """Какую подсказку показать сейчас (None — никакую). event: summary | download."""
    youtube = not platforms.is_ext(video_id)
    order = [
        ("summary", event == "download" and youtube and st["summaries"] == 0 and st["downloads"] >= 2),
        ("channel", youtube and st["channels"] == 0 and st["done"] >= 2),
        ("platforms", st["other_sites"] == 0 and st["done"] >= 3),
        ("playlists", st["playlists"] == 0 and st["done"] >= 4),
        ("inline", st["done"] >= 7),
        ("youtube", youtube_ready and st["channels"] >= 1 and not st["google"] and st["done"] >= 5),
    ]
    return next((key for key, ok in order if ok and key not in shown), None)


def message(key: str, video_id: str, bot_username: str) -> tuple[str, InlineKeyboardMarkup | None]:
    def kb(*rows):
        return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])
    if key == "summary":
        return ("📝 <b>Кстати, я делаю и конспекты</b> YouTube-видео: главные мысли, выводы и таймкоды — понять видео "
                "за пару минут, не смотря его целиком. Попробуйте на этом 👇",
                kb([B(text="📝 Конспект этого видео", callback_data=f"s:{video_id}")]))
    if key == "channel":
        return ("📺 <b>Смотрите этого автора регулярно?</b> Добавьте канал в сводку — каждый день в удобное время пришлю, "
                "что у него вышло и о чём эти видео. Время сводки — в /settings, все каналы — в /channels.",
                kb([B(text="➕ Следить за этим каналом", callback_data=f"fv:{video_id}")]))
    if key == "platforms":
        return (f"🌐 <b>Не только YouTube.</b> Другие площадки — {platforms.SUPPORTED}: скачаю видео, сделаю конспект "
                "и текст (распознаю речь). Просто пришлите ссылку — или перешлите пост, где она есть. "
                "А голосовое, кружок или запись созвона — пришлите файлом: сделаю текст и конспект.", None)
    if key == "playlists":
        return ("📋 <b>Можно даже не присылать ссылки.</b> Заведите на YouTube свой плейлист (доступ «Открытый» или "
                "«По ссылке») и пришлите мне ссылку на него — всё, что вы туда добавите, пришлю сам.\n\n"
                "Удобно завести два: в один кидать то, что хотите прочитать, — придут конспекты; в другой то, что хотите "
                "посмотреть, — придут файлы. Например, перед перелётом: накидали видео в плейлисты — и в самолёте всё "
                "уже с собой, без интернета.",
                kb([B(text="📋 Как это работает", callback_data="plv")]))
    if key == "inline":
        at = f"@{bot_username}" if bot_username else "@бот"
        return (f"💬 <b>Делитесь прямо в переписке.</b> В любом чате напишите {at} и ссылку — пришлю конспект или видео "
                f"прямо туда. Или ответьте на сообщение со ссылкой: «{at} конспект» или «{at} скачай».", None)
    if key == "youtube":
        return (f"🔗 <b>Не добавлять каналы по одному?</b> {yt_connect.OFFER[0].upper()}{yt_connect.OFFER[1:]}.",
                InlineKeyboardMarkup(inline_keyboard=[yt_connect.button_row()]))
    raise KeyError(key)


async def maybe_tip(ctx, user_id: int, chat_id: int, video_id: str, event: str) -> str | None:
    """После удачного конспекта или скачивания — подсказка, если пора. Возвращает ключ отправленной подсказки."""
    settings = ctx["settings"]
    if user_id in settings.owner_ids:
        return None
    try:
        async with ctx["sessionmaker"]() as s:
            prof = await referrals.profile_tips(s, user_id)
            if time.time() - last_hint(prof) < GAP.total_seconds():
                return None
            shown = {t[4:] for t in prof.tips or [] if isinstance(t, str) and t.startswith("tip:")}
            key = choose(event, video_id, await _stats(s, user_id), shown, yt_connect.ready(settings))
            if key is None:
                return None
            keep = [t for t in prof.tips or [] if not (isinstance(t, str) and t.startswith("tiplast:"))]
            prof.tips = [*keep, f"tip:{key}", f"tiplast:{int(time.time())}"]
            await s.commit()
        username, _ = await referrals.bot_identity(ctx["bot"])
        text, markup = message(key, video_id, username)
        await ctx["bot"].send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)
        return key
    except Exception:  # noqa: BLE001 — подсказка не должна мешать основному
        log.exception("tip for %s failed", user_id)
        return None

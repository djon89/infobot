"""«Приведи друга»: личные ссылки, ссылки на конспект, бонусы.

Ссылки:
- t.me/бот?start=ref_<код>            — личная ссылка-приглашение;
- t.me/бот?start=sum_<видео>_<код>    — ссылка на конспект: друг сразу видит этот конспект, а приглашение засчитывается.
Код — номер пользователя в 36-ричной записи: короткий и без лишних символов.
Если по коду такого пользователя нет (например, это рекламная метка «ref_partner»), параметр считается обычной меткой.

Бонус пригласившему начисляется, когда приглашённый обработал первое видео — конспект, расшифровка или
скачивание (а не просто нажал «Старт»): так приглашения сложнее накрутить пустыми аккаунтами.
Другу подарок — сразу при первом запуске. Бонусы — это видео сверх лимита, они не сгорают.
"""
import html
import re
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import func, select

from app import limits
from app.config import Settings
from app.db.models import Referral, User, UserProfile, utcnow

_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def code_for(user_id: int) -> str:
    n, out = int(user_id), ""
    while True:
        n, r = divmod(n, 36)
        out = _DIGITS[r] + out
        if n == 0:
            return out


def decode(code: str) -> int | None:
    if not code or not re.fullmatch(r"[0-9a-z]{1,11}", code):
        return None
    n = int(code, 36)
    return n if 0 < n < 2**53 else None  # номера пользователей Telegram меньше 2^53 — и влезают в базу


def clean_source(raw: str | None) -> str | None:
    """Метка источника из ссылки t.me/бот?start=метка: латиница, цифры, _ и -, до 64 символов."""
    raw = (raw or "").strip()
    return raw[:64] if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw) else None


def parse_start(arg: str | None) -> tuple[str | None, int | None, str | None]:
    """Параметр /start → (метка источника, кто пригласил, видео, которым поделились)."""
    arg = (arg or "").strip()
    m = re.fullmatch(r"ref_([0-9a-z]{1,11})", arg)
    if m and (inviter := decode(m.group(1))):
        return "ref", inviter, None
    m = re.fullmatch(r"sum_([A-Za-z0-9_-]{11})(?:_([0-9a-z]{1,11}))?", arg)
    if m:
        return "share", decode(m.group(2)) if m.group(2) else None, m.group(1)
    return clean_source(arg), None, None


def ref_link(username: str, user_id: int) -> str:
    return f"https://t.me/{username}?start=ref_{code_for(user_id)}"


def summary_link(username: str, video_id: str, user_id: int) -> str:
    return f"https://t.me/{username}?start=sum_{video_id}_{code_for(user_id)}"


def share_url(url: str, text: str) -> str:
    """Кнопка «Поделиться»: Telegram откроет выбор чата с готовым сообщением."""
    return f"https://t.me/share/url?url={quote(url, safe='')}&text={quote(text, safe='')}"


def summary_share_url(username: str, video_id: str, user_id: int, title: str) -> str | None:
    """Кнопка «Поделиться конспектом»: друг откроет бота и сразу увидит этот конспект."""
    if not username:
        return None
    return share_url(summary_link(username, video_id, user_id), share_text_summary(title))


def enabled(rt) -> bool:
    return bool(rt.ref_bonus_videos)


async def bot_identity(bot) -> tuple[str, str]:
    """(@username без @, отображаемое имя) — для ссылок и подписей. getMe кешируется самой библиотекой."""
    try:
        me = await bot.me()
        username = me.username if isinstance(getattr(me, "username", None), str) else ""
        name = me.first_name if isinstance(getattr(me, "first_name", None), str) else username
        return username, name or username
    except Exception:  # noqa: BLE001 — без имени бота просто не будет ссылок
        return "", ""


# ---------- учёт ----------

async def on_new_user(s, settings: Settings, rt, invitee_id: int, inviter_id: int | None, via: str) -> bool:
    """Новый пользователь пришёл по ссылке. True — запомнили приглашение и подарили бонус другу."""
    if not inviter_id or inviter_id == invitee_id or not await s.get(User, inviter_id):
        return False
    if await s.get(Referral, invitee_id):
        return False
    s.add(Referral(invitee_id=invitee_id, inviter_id=inviter_id, via=via))
    await limits.grant_bonus(s, invitee_id, rt.ref_friend_videos, "ref_friend")
    await s.flush()
    return True


async def activate(s, settings: Settings, rt, invitee_id: int) -> tuple[int, bool, int] | None:
    """Приглашённый обработал первое видео. Возвращает (кто пригласил, начислен ли бонус,
    сколько всего его друзей уже активны) или None, если приглашения нет или оно уже засчитано."""
    ref = await s.get(Referral, invitee_id)
    if not ref or ref.activated_at:
        return None
    ref.activated_at = utcnow()
    month = (await s.execute(select(func.count()).select_from(Referral).where(
        Referral.inviter_id == ref.inviter_id, Referral.rewarded.is_(True),
        Referral.activated_at >= utcnow() - timedelta(days=30)))).scalar_one()
    rewarded = enabled(rt) and month < rt.ref_month_cap
    if rewarded:
        ref.rewarded = True
        await limits.grant_bonus(s, ref.inviter_id, rt.ref_bonus_videos, "ref_invite")
    total = (await s.execute(select(func.count()).select_from(Referral).where(
        Referral.inviter_id == ref.inviter_id, Referral.activated_at.is_not(None)))).scalar_one()
    await s.flush()
    return ref.inviter_id, rewarded, total


async def notify_first_use(bot, sessionmaker, settings: Settings, user_id: int) -> None:
    """Человек обработал первое видео: если его пригласили — начислить бонус пригласившему и сообщить ему.
    Ошибки не мешают выдаче результата."""
    import logging

    from aiogram.exceptions import TelegramAPIError

    from app import runtime
    from app.bot import keyboards as kb
    try:
        async with sessionmaker() as s:
            rt = await runtime.load(s, settings)
            res = await activate(s, settings, rt, user_id)
            await s.commit()
        if res and res[1]:
            inviter, _, total = res
            await bot.send_message(inviter, reward_message(rt, total), reply_markup=kb.invite_button())
    except TelegramAPIError:
        pass  # пригласивший мог заблокировать бота — бонус всё равно начислен
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("referral activation failed")


async def stats(s, user_id: int) -> tuple[int, int]:
    """(сколько пришло по ссылкам, сколько из них сделали первый конспект)."""
    invited, active = (await s.execute(select(
        func.count(), func.count(Referral.activated_at)).where(Referral.inviter_id == user_id))).one()
    return invited, active


# ---------- тексты ----------

def reward_text(rt) -> str:
    from app.texts import n_videos
    return n_videos(rt.ref_bonus_videos)


def friend_gift_text(rt) -> str:
    from app.texts import n_videos
    return n_videos(rt.ref_friend_videos)


def invite_message(rt, link: str, invited: int, active: int, bonus: int) -> str:
    text = "🎁 <b>Приведите друга — получите видео бесплатно</b>\n\n"
    if enabled(rt):
        text += (f"За каждого, кто придёт по вашей ссылке и обработает первое видео, вам — "
                 f"<b>{reward_text(rt)}</b> сверх лимита: конспект, расшифровка или скачивание — что угодно.")
        if rt.ref_friend_videos:
            text += f" Другу — {friend_gift_text(rt)} в подарок."
        text += "\nБонусы тратятся, когда кончился обычный лимит, и не сгорают.\n\n"
    text += (f"Ваша ссылка (нажмите, чтобы скопировать):\n<code>{html.escape(link)}</code>\n\n"
             f"Пришли по ссылке: {invited} · начали пользоваться: {active}")
    if bonus:
        from app.texts import n_videos
        text += f"\nВаши бонусы сейчас: {n_videos(bonus)}"
    text += "\n\nУдобнее всего — кнопкой ниже: выберите чат, и ссылка уйдёт с готовым текстом."
    return text


def reward_message(rt, total: int) -> str:
    from app.texts import plural
    return (f"🎉 <b>Ваш друг начал пользоваться ботом</b> — вам {reward_text(rt)} в подарок.\n\n"
            "Бонусы не сгорают: они тратятся, когда закончится обычный лимит. "
            f"Всего по вашей ссылке: {plural(total, 'друг', 'друга', 'друзей')}.")


def share_nudge_text(rt) -> str:
    text = ("📤 <b>Полезный конспект?</b> Отправьте его другу — кнопкой ниже, в любой чат. "
            "Друг откроет конспект в боте за пару секунд, без пересказа и ссылок на часовое видео.")
    if enabled(rt):
        text += (f"\n\n🎁 Ссылка личная: когда друг начнёт пользоваться ботом, вам — {reward_text(rt)}"
                 + (f", а ему — {friend_gift_text(rt)} в подарок." if rt.ref_friend_videos else "."))
    return text


def share_text_bot(rt) -> str:
    return "Бот делает конспект любого YouTube-видео за пару минут и скачивает видео прямо в Telegram. Попробуй:"


def share_text_summary(title: str) -> str:
    return f"Конспект видео «{title[:80]}» — главные идеи за пару минут:"


async def profile_tips(s, user_id: int) -> UserProfile:
    prof = await s.get(UserProfile, user_id)
    if prof is None:
        prof = UserProfile(user_id=user_id, tips=[])
        s.add(prof)
        await s.flush()
    return prof

"""«Приведи друга»: личные ссылки, ссылки на конспект, бонусы.

Ссылки:
- t.me/бот?start=<код>                — личная ссылка-приглашение: просто 10 букв и цифр, вида «k3Fq9ZrT0x»;
- t.me/бот?start=sum_<видео>_<код>    — ссылка на конспект: друг сразу видит этот конспект, а приглашение засчитывается.
Код — номер пользователя, перемешанный обратимым способом, плюс контрольный знак: по ссылке не видно,
что она пригласительная и чья. Старые ссылки «ref_<номер в 36-ричной записи>» продолжают работать.
Если по коду такого пользователя нет (например, это рекламная метка «ref_partner»), параметр считается обычной меткой.

Бонус пригласившему начисляется, когда приглашённый обработал первое видео — конспект, расшифровка или
скачивание (а не просто нажал «Старт»): так приглашения сложнее накрутить пустыми аккаунтами.
Другу подарок — сразу при первом запуске. Бонусы — конспекты и скачивания сверх лимита; действуют bonus_days дней
(по умолчанию 30), за несколько дней до сгорания бот напоминает.
"""
import hashlib
import html
import re
from datetime import timedelta
from urllib.parse import quote

from sqlalchemy import func, select

from app import limits
from app.config import Settings
from app.db.models import Referral, User, UserProfile, utcnow

_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# Обратимое перемешивание 53-битного числа (номера Telegram меньше 2^53): умножение на нечётное по модулю 2^53
# и XOR. Это не шифр — только чтобы код выглядел случайным и соседние номера не давали похожих кодов.
_M = 1 << 53
_A, _K = 0x1D872B41C5E7B, 0x0B5F3A9C2E471
_A_INV = pow(_A, -1, _M)
_PAYLOAD, CODE_LEN = 9, 10            # 62^9 > 2^53; последний знак — контрольный


def _legacy_code(user_id: int) -> str:
    n, out = int(user_id), ""
    while True:
        n, r = divmod(n, 36)
        out = _DIGITS[r] + out
        if n == 0:
            return out


def _legacy_decode(code: str) -> int | None:
    if not code or not re.fullmatch(r"[0-9a-z]{1,11}", code):
        return None
    n = int(code, 36)
    return n if 0 < n < 2**53 else None  # номера пользователей Telegram меньше 2^53 — и влезают в базу


def _check(payload: str) -> str:
    return _B62[int.from_bytes(hashlib.blake2s(payload.encode(), digest_size=4).digest(), "big") % 62]


def code_for(user_id: int) -> str:
    """Код приглашения: 10 букв и цифр, по которым не видно ни номера, ни того, что это приглашение."""
    x = ((int(user_id) % _M) * _A % _M ^ _K) * _A % _M
    out = ""
    for _ in range(_PAYLOAD):
        x, r = divmod(x, 62)
        out = _B62[r] + out
    return out + _check(out)


def _decode_new(code: str) -> int | None:
    if len(code) != CODE_LEN or not re.fullmatch(r"[0-9A-Za-z]+", code):
        return None
    payload = code[:_PAYLOAD]
    if _check(payload) != code[-1]:
        return None
    x = 0
    for ch in payload:
        x = x * 62 + _B62.index(ch)
    if x >= _M:
        return None
    n = ((x * _A_INV % _M) ^ _K) * _A_INV % _M
    return n if 0 < n < 2**53 else None


def decode(code: str | None) -> int | None:
    """Номер пользователя по коду — новому (10 знаков) или старому (36-ричному, до 8 знаков)."""
    if not code:
        return None
    return _decode_new(code) or _legacy_decode(code)


def clean_source(raw: str | None) -> str | None:
    """Метка источника из ссылки t.me/бот?start=метка: латиница, цифры, _ и -, до 64 символов."""
    raw = (raw or "").strip()
    return raw[:64] if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw) else None


def parse_start(arg: str | None) -> tuple[str | None, int | None, str | None]:
    """Параметр /start → (метка источника, кто пригласил, видео, которым поделились)."""
    arg = (arg or "").strip()
    if inviter := _decode_new(arg):                       # новая ссылка-приглашение: просто код
        return "ref", inviter, None
    m = re.fullmatch(r"ref_([0-9a-z]{1,11})", arg)        # старые ссылки «ref_…» продолжают работать
    if m and (inviter := _legacy_decode(m.group(1))):
        return "ref", inviter, None
    m = re.fullmatch(r"sum_([A-Za-z0-9_-]{11})(?:_([0-9A-Za-z]{1,11}))?", arg)
    if m:
        return "share", decode(m.group(2)) if m.group(2) else None, m.group(1)
    return clean_source(arg), None, None


def ref_link(username: str, user_id: int) -> str:
    return f"https://t.me/{username}?start={code_for(user_id)}"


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
    return bool(rt.ref_bonus_summaries or rt.ref_bonus_downloads)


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

async def grant(s, rt, user_id: int, summaries: int, downloads: int, reason: str,
                days: int | None = None, campaign_id: int | None = None) -> None:
    """Начислить бонусы на конспекты и скачивания; срок — days дней (по умолчанию bonus_days из настроек)."""
    days = days or rt.bonus_days or None
    await limits.grant(s, user_id, "summary", summaries, reason, days, campaign_id)
    await limits.grant(s, user_id, "download", downloads, reason, days, campaign_id)

async def on_new_user(s, settings: Settings, rt, invitee_id: int, inviter_id: int | None, via: str) -> bool:
    """Новый пользователь пришёл по ссылке. True — запомнили приглашение и подарили бонус другу."""
    if not inviter_id or inviter_id == invitee_id or not await s.get(User, inviter_id):
        return False
    if await s.get(Referral, invitee_id):
        return False
    s.add(Referral(invitee_id=invitee_id, inviter_id=inviter_id, via=via))
    await grant(s, rt, invitee_id, rt.ref_friend_summaries, rt.ref_friend_downloads, "ref_friend")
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
        await grant(s, rt, ref.inviter_id, rt.ref_bonus_summaries, rt.ref_bonus_downloads, "ref_invite")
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
    from app.texts import amounts
    return amounts(rt.ref_bonus_summaries, rt.ref_bonus_downloads)


def friend_gift_text(rt) -> str:
    from app.texts import amounts
    return amounts(rt.ref_friend_summaries, rt.ref_friend_downloads)


def _lasts(rt) -> str:
    from app.texts import n_days
    return f"действуют {n_days(rt.bonus_days)}" if rt.bonus_days else "не сгорают"


def invite_message(rt, link: str, invited: int, active: int, bonus: str) -> str:
    """bonus — строка о текущих бонусах (texts.bonus_status) или пусто."""
    text = "🎁 <b>Приведите друга — получите бонусы</b>\n\n"
    if enabled(rt):
        text += (f"За каждого, кто придёт по вашей ссылке и обработает первое видео, вам — "
                 f"<b>{reward_text(rt)}</b> сверх лимита.")
        if friend := friend_gift_text(rt):
            text += f" Другу — {friend} в подарок."
        text += f"\nБонусы тратятся, когда кончился обычный лимит, и {_lasts(rt)}.\n\n"
    text += (f"Ваша ссылка (нажмите, чтобы скопировать):\n<code>{html.escape(link)}</code>\n\n"
             f"Пришли по ссылке: {invited} · начали пользоваться: {active}")
    if bonus:
        text += f"\nВаши бонусы сейчас: {bonus}"
    text += "\n\nУдобнее всего — кнопкой ниже: выберите чат, и ссылка уйдёт с готовым текстом."
    return text


def reward_message(rt, total: int) -> str:
    from app.texts import plural
    return (f"🎉 <b>Ваш друг начал пользоваться ботом</b> — вам {reward_text(rt)} в подарок.\n\n"
            f"Бонусы тратятся, когда закончится обычный лимит, и {_lasts(rt)}. "
            f"Всего по вашей ссылке: {plural(total, 'друг', 'друга', 'друзей')}.")


def share_nudge_text(rt) -> str:
    text = ("📤 <b>Полезный конспект?</b> Отправьте его другу — кнопкой ниже, в любой чат. "
            "Друг откроет конспект в боте за пару секунд, без пересказа и ссылок на часовое видео.")
    if enabled(rt):
        friend = friend_gift_text(rt)
        text += (f"\n\n🎁 Ссылка личная: когда друг начнёт пользоваться ботом, вам — {reward_text(rt)}"
                 + (f", а ему — {friend} в подарок." if friend else "."))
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

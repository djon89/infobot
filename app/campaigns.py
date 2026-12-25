"""Рекламные ссылки для каналов и блогеров: t.me/бот?start=c_<код>.

У каждой ссылки свои условия для новых пользователей:
- бонусные конспекты и скачивания сверх бесплатного лимита (со сроком годности);
- Премиум на несколько дней;
- или ничего — тогда ссылка просто показывает, сколько людей пришло от этого блогера и сколько заплатило.

Подарок получают только новые пользователи (кто ещё ни разу не запускал бота), один раз.
Выключенная ссылка (/link off) работает как обычная метка: люди приходят, подарков нет.
Создаются и смотрятся владельцем и маркетологом (/marketer): кнопками в /marketing или командой /link new,
статистика — /links (app/bot/marketing.py). Маркетолог видит только свои ссылки и ограничен в подарках (caps).
UTM-меток Telegram боту не передаёт — их роль играет код ссылки; строку с метками можно вставить вместо названия.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import unquote_plus

from sqlalchemy import case, exists, func, select

from app import plans, referrals
from app.db.models import Campaign, CampaignAuthor, Job, Payment, UserProfile, utcnow

PREFIX = "c_"
CODE_RE = r"[a-z0-9][a-z0-9_-]{0,29}"


def source_for(code: str) -> str:
    """Метка источника в профиле пользователя (UserProfile.source) — по ней считается воронка ссылки."""
    return PREFIX + code


def code_from_source(source: str | None) -> str | None:
    m = re.fullmatch(PREFIX + f"({CODE_RE})", (source or "").lower())
    return m.group(1) if m else None


def link(username: str, code: str) -> str:
    return f"https://t.me/{username}?start={source_for(code)}"


async def get(s, code: str) -> Campaign | None:
    return (await s.execute(select(Campaign).where(Campaign.code == code.lower()))).scalar_one_or_none()


async def all_(s, author: int | None = None) -> list[Campaign]:
    """Все ссылки или только созданные этим человеком: сначала включённые, новые — выше."""
    q = select(Campaign).order_by(Campaign.active.desc(), Campaign.id.desc())
    if author is not None:
        q = q.where(Campaign.id.in_(select(CampaignAuthor.campaign_id).where(CampaignAuthor.user_id == author)))
    return list((await s.execute(q)).scalars())


async def is_author(s, campaign_id: int, user_id: int) -> bool:
    row = await s.get(CampaignAuthor, campaign_id)
    return row is not None and row.user_id == user_id


# ---------- название, метки и код ----------

UTM = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
_LAT = dict(zip("абвгдеёзийклмнопрстуфхцыэъь", "abvgdeeziyklmnoprstufhcye")) | {
    "ж": "zh", "ч": "ch", "ш": "sh", "щ": "sch", "ю": "yu", "я": "ya", "ъ": "", "ь": ""}


def utm_name(text: str) -> str | None:
    """«…?utm_source=vk&utm_campaign=ny» → «vk / ny»; None — меток в тексте нет."""
    tags = {k.lower(): unquote_plus(v).strip(" ,;") for k, v in re.findall(r"(utm_[a-z]+)=([^\s&#]+)", text or "", re.I)}
    return " / ".join(tags[k] for k in UTM if tags.get(k)) or None


def slug(name: str) -> str:
    """Название → код для адреса ссылки: «Канал Ивана» → «kanal-ivana»."""
    lat = "".join(_LAT.get(ch, ch) for ch in name.lower())
    return re.sub(r"[^a-z0-9_]+", "-", lat).strip("-_")[:26].rstrip("-_") or "promo"


async def free_code(s, name: str) -> str:
    base, n = slug(name), 1
    while await get(s, code := base if n == 1 else f"{base}-{n}"):
        n += 1
    return code


# ---------- пределы подарков ----------

@dataclass(frozen=True)
class Caps:
    summaries: int = 365
    downloads: int = 365
    bonus_days: int = 365
    premium_days: int = 365

    def check(self, p: dict) -> None:
        for key, word in (("summaries", "конспектов"), ("downloads", "скачиваний"), ("bonus_days", "дней действия бонусов"),
                          ("premium_days", "дней Премиума")):
            if (p.get(key) or 0) > getattr(self, key):
                raise ValueError(f"Можно не больше {getattr(self, key)} {word}. Нужно больше — попросите владельца бота")


def marketer_caps(rt) -> Caps:
    return Caps(rt.marketer_summaries, rt.marketer_downloads, 90, rt.marketer_premium_days)


def parse_new(args: str) -> dict:
    """«ivan s=5 d=5 days=14 premium=7 Блог Ивана» → параметры новой ссылки. ValueError — с понятным текстом."""
    words = (args or "").split()
    if not words:
        raise ValueError("Нужен код ссылки, например: /link new ivan s=5 d=5 Блог Ивана")
    code = words[0].lower()
    if not re.fullmatch(CODE_RE, code):
        raise ValueError("Код — латинские буквы, цифры, «_» или «-», до 30 символов, например ivan_blog")
    out = {"code": code, "summaries": 0, "downloads": 0, "bonus_days": None, "premium_days": 0}
    keys = {"s": "summaries", "d": "downloads", "days": "bonus_days", "premium": "premium_days", "p": "premium_days"}
    name = []
    for w in words[1:]:
        k, eq, v = w.partition("=")
        if eq and k.lower() in keys:
            if not v.isdigit() or not 0 <= int(v) <= 365:
                raise ValueError(f"«{w}»: нужно число от 0 до 365")
            out[keys[k.lower()]] = int(v)
        else:
            name.append(w)
    if out["bonus_days"] == 0:
        out["bonus_days"] = None
    out["name"] = (" ".join(name) or code)[:64]
    return out


async def create(s, code: str, name: str, summaries: int = 0, downloads: int = 0, bonus_days: int | None = None,
                 premium_days: int = 0, author: int | None = None) -> Campaign:
    if await get(s, code):
        raise ValueError(f"Ссылка с кодом «{code}» уже есть — выберите другой код или измените условия этой")
    c = Campaign(code=code, name=name, summaries=summaries, downloads=downloads, bonus_days=bonus_days,
                 premium_days=premium_days, active=True)
    s.add(c)
    await s.flush()
    if author is not None:
        s.add(CampaignAuthor(campaign_id=c.id, user_id=author))
        await s.flush()
    return c


@dataclass
class Gift:
    summaries: int
    downloads: int
    days: int | None             # сколько живут бонусы
    premium_until: datetime | None


async def on_new_user(s, rt, c: Campaign, user_id: int) -> Gift | None:
    """Новый пользователь пришёл по ссылке: выдать подарки. None — ссылка выключена или подарков в ней нет."""
    if not c.active or not (c.summaries or c.downloads or c.premium_days):
        return None
    days = c.bonus_days or rt.bonus_days
    await referrals.grant(s, rt, user_id, c.summaries, c.downloads, "campaign", days=days, campaign_id=c.id)
    sub = await plans.grant(s, user_id, c.premium_days, source="campaign") if c.premium_days else None
    return Gift(c.summaries, c.downloads, days, sub.expires_at if sub else None)


def preview(c: Campaign, rt) -> Gift:
    """Какой подарок получит новичок сегодня — для показа, без начисления."""
    until = utcnow() + timedelta(days=c.premium_days) if c.premium_days else None
    return Gift(c.summaries, c.downloads, c.bonus_days or rt.bonus_days, until)


@dataclass
class Funnel:
    joined: int          # пришли
    active: int          # сделали хоть что-то: конспект, текст или скачивание
    paid: int            # оплатили Премиум
    stars: int           # сколько звёзд заплатили
    bonus_granted: int
    bonus_spent: int


async def funnel(s, c: Campaign) -> Funnel:
    from app.stats import bonus_totals
    users = select(UserProfile.user_id).where(UserProfile.source == source_for(c.code))
    joined = (await s.execute(select(func.count()).select_from(users.subquery()))).scalar_one()
    did = exists().where(Job.user_id == UserProfile.user_id, Job.status == "done")
    active = (await s.execute(select(func.count()).select_from(UserProfile)
                              .where(UserProfile.source == source_for(c.code), did))).scalar_one()
    paid, stars = (await s.execute(select(func.count(func.distinct(Payment.user_id)),
                                          func.coalesce(func.sum(case((Payment.currency == "XTR", Payment.amount),
                                                                      else_=0)), 0))
                                   .where(Payment.user_id.in_(users), Payment.refunded.is_(False)))).one()
    granted, spent = await bonus_totals(s, campaign_id=c.id)
    return Funnel(joined, active, paid, int(stars), granted, spent)

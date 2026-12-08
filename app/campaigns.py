"""Рекламные ссылки для каналов и блогеров: t.me/бот?start=c_<код>.

У каждой ссылки свои условия для новых пользователей:
- бонусные конспекты и скачивания сверх бесплатного лимита (со сроком годности);
- Премиум на несколько дней;
- или ничего — тогда ссылка просто показывает, сколько людей пришло от этого блогера и сколько заплатило.

Подарок получают только новые пользователи (кто ещё ни разу не запускал бота), один раз.
Выключенная ссылка (/link off) работает как обычная метка: люди приходят, подарков нет.
Создаются и смотрятся владельцем: /link new, /links (app/bot/admin.py).
"""
import re
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, exists, func, select

from app import plans, referrals
from app.db.models import Campaign, Job, Payment, UserProfile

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


async def all_(s) -> list[Campaign]:
    return list((await s.execute(select(Campaign).order_by(Campaign.active.desc(), Campaign.id.desc()))).scalars())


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
                 premium_days: int = 0) -> Campaign:
    if await get(s, code):
        raise ValueError(f"Ссылка с кодом «{code}» уже есть — выберите другой код или измените условия этой")
    c = Campaign(code=code, name=name, summaries=summaries, downloads=downloads, bonus_days=bonus_days,
                 premium_days=premium_days, active=True)
    s.add(c)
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

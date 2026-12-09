"""Особые предложения Премиума (цены — настройки week_*, sale_*, в /set):

- «Неделя за 99 ₽» — один раз за всё время: бесплатному, который ещё ни разу не платил, в момент, когда он впервые
  упёрся в лимит (самый «горячий» момент). Действует WEEK_HOURS часов. Разовый платёж, без автопродления.
- «Месяц со скидкой 290 ₽ вместо 390» — иногда: когда Премиум закончился и постоянным бесплатным (автосообщения
  app/retention.py). Действует SALE_HOURS часов; это подписка, и при продлении цена сохраняется.

Отметки хранятся в UserProfile.tips: «offer:week:<до, unix>», «offer:week:paid», «offer:sale:<до, unix>».
Купить по ссылке из предложения можно, только пока оно действует (проверка при оплате — billing.offer_ok).
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db.models import Payment, UserProfile, utcnow

WEEK_HOURS = 24
SALE_HOURS = 72
GRACE = timedelta(hours=1)        # открыл оплату перед самым концом — всё равно пускаем
KINDS = ("week", "sale")


async def _profile(s, user_id: int) -> UserProfile:
    prof = await s.get(UserProfile, user_id)
    if prof is None:
        prof = UserProfile(user_id=user_id, tips=[])
        s.add(prof)
        await s.flush()
    return prof


def _entries(prof: UserProfile | None, kind: str) -> list[str]:
    return [t for t in (prof.tips or []) if isinstance(t, str) and t.startswith(f"offer:{kind}:")] if prof else []


def _until(prof: UserProfile | None, kind: str) -> datetime | None:
    stamps = [int(t.rsplit(":", 1)[1]) for t in _entries(prof, kind) if t.rsplit(":", 1)[1].isdigit()]
    return datetime.fromtimestamp(max(stamps), timezone.utc) if stamps else None


async def active(s, user_id: int, now: datetime | None = None) -> dict[str, datetime]:
    """Действующие предложения: {"week": до когда, "sale": до когда}."""
    now = now or utcnow()
    prof = await s.get(UserProfile, user_id)
    out = {}
    for kind in KINDS:
        until = _until(prof, kind)
        if until and until > now and f"offer:{kind}:paid" not in _entries(prof, kind):
            out[kind] = until
    return out


async def usable(s, user_id: int, kind: str, now: datetime | None = None) -> bool:
    """Можно ли сейчас оплатить по этому предложению (с запасом в час на саму оплату)."""
    now = now or utcnow()
    prof = await s.get(UserProfile, user_id)
    until = _until(prof, kind)
    return bool(until and until + GRACE > now and f"offer:{kind}:paid" not in _entries(prof, kind))


async def give_week(s, user_id: int, now: datetime | None = None) -> datetime | None:
    """Предложить неделю за 99 ₽: только раз в жизни и только тем, кто ни разу не платил. Возвращает срок
    (если уже действует — тот же срок), None — не положено."""
    now = now or utcnow()
    prof = await _profile(s, user_id)
    if _entries(prof, "week"):
        until = _until(prof, "week")
        return until if until and until > now and "offer:week:paid" not in _entries(prof, "week") else None
    paid = (await s.execute(select(Payment.id).where(Payment.user_id == user_id).limit(1))).first()
    if paid:
        return None
    until = now + timedelta(hours=WEEK_HOURS)
    prof.tips = [*(prof.tips or []), f"offer:week:{int(until.timestamp())}"]
    await s.flush()
    return until


async def give_sale(s, user_id: int, now: datetime | None = None) -> datetime:
    """Предложить месяц со скидкой на SALE_HOURS часов (продлевает срок, если скидка уже действует)."""
    now = now or utcnow()
    prof = await _profile(s, user_id)
    until = now + timedelta(hours=SALE_HOURS)
    keep = [t for t in (prof.tips or []) if not (isinstance(t, str) and t.startswith("offer:sale:"))]
    prof.tips = [*keep, f"offer:sale:{int(until.timestamp())}"]
    await s.flush()
    return until


async def mark_paid(s, user_id: int, kind: str) -> None:
    prof = await _profile(s, user_id)
    if f"offer:{kind}:paid" not in (prof.tips or []):
        prof.tips = [*(prof.tips or []), f"offer:{kind}:paid"]
        await s.flush()

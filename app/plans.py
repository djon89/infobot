"""Тарифы: бесплатный, Премиум и владелец (без ограничений)."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app import runtime
from app.config import Settings
from app.db.models import BotMeta, Subscription, UserChannel, utcnow

QUALITY_ORDER = ["360", "480", "720", "1080", "best"]
SIM_PREFIX = "sim:"  # владелец смотрит на бота глазами другого тарифа (/as free)


@dataclass(frozen=True)
class Plan:
    key: str                  # free | premium | owner
    title: str
    summaries: int | None     # за окно; None — без лимита
    downloads: int | None
    transcripts: int | None   # тексты видео (скрытый лимит)
    max_quality: str | None   # None — любое
    channels: int | None

    def limit(self, bucket: str) -> int | None:
        return {"summary": self.summaries, "download": self.downloads, "transcript": self.transcripts}[bucket]

    @property
    def unlimited(self) -> bool:
        return self.summaries is None

    @property
    def is_paid(self) -> bool:
        return self.key != "free"


def build(rt: runtime.Runtime, key: str) -> Plan:
    if key == "owner":
        return Plan("owner", "Владелец", None, None, None, None, None)
    if key == "premium":
        return Plan("premium", "Премиум", rt.premium_summaries, rt.premium_downloads, rt.premium_transcripts, None,
                    rt.premium_channels)
    return Plan("free", "Бесплатный", rt.free_summaries, rt.free_downloads, rt.free_transcripts, rt.free_quality,
                rt.free_channels)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def active_subscription(s, user_id: int) -> Subscription | None:
    sub = await s.get(Subscription, user_id)
    return sub if sub and _aware(sub.expires_at) > utcnow() else None


async def plan_key_for(s, settings: Settings, user_id: int) -> str:
    if user_id in settings.owner_ids:
        sim = await s.get(BotMeta, f"{SIM_PREFIX}{user_id}")
        if not sim or sim.value not in ("free", "premium"):
            return "owner"
        if sim.value == "free" and await active_subscription(s, user_id):
            return "premium"  # как у обычного человека: оплатил — стал Премиумом (чтобы проверить оплату на себе)
        return sim.value
    return "premium" if await active_subscription(s, user_id) else "free"


async def llm_key_for(s, settings: Settings, user_id: int) -> str:
    """Чьей моделью делать конспект. Владелец (в том числе в режиме «/as») и его тестовые аккаунты — моделью
    владельца; остальные — моделью своего тарифа. Лимиты и качество при этом считаются по тарифу (plan_for)."""
    if user_id in settings.owner_ids or await runtime.is_tester(s, user_id):
        return "owner"
    return await plan_key_for(s, settings, user_id)


async def plan_for(s, settings: Settings, user_id: int, rt: runtime.Runtime | None = None) -> Plan:
    rt = rt or await runtime.load(s, settings)
    return build(rt, await plan_key_for(s, settings, user_id))


async def simulate(s, user_id: int, key: str | None) -> None:
    """Владелец примеряет тариф: 'free' | 'premium' | None (вернуться к себе)."""
    row = await s.get(BotMeta, f"{SIM_PREFIX}{user_id}")
    if key is None:
        if row:
            await s.delete(row)
    elif row:
        row.value = key
    else:
        s.add(BotMeta(key=f"{SIM_PREFIX}{user_id}", value=key))
    await s.flush()


# ---------- качество скачивания ----------

def quality_allowed(plan: Plan, quality: str) -> bool:
    if plan.max_quality is None or quality == "audio":
        return True
    if quality not in QUALITY_ORDER:
        return False
    return QUALITY_ORDER.index(quality) <= QUALITY_ORDER.index(plan.max_quality)


def cap_quality(plan: Plan, quality: str) -> str:
    return quality if quality_allowed(plan, quality) else plan.max_quality


# ---------- каналы ----------

async def channel_slots(s, plan: Plan, user_id: int) -> int | None:
    """Сколько ещё каналов можно добавить; None — без ограничения."""
    if plan.channels is None:
        return None
    n = (await s.execute(select(func.count()).select_from(UserChannel)
                         .where(UserChannel.user_id == user_id))).scalar_one()
    return max(0, plan.channels - n)


# ---------- подписка ----------

async def grant(s, user_id: int, days: int, source: str = "grant") -> Subscription:
    """Выдать или продлить Премиум на days дней (складывается с оставшимся временем)."""
    now = utcnow()
    sub = await s.get(Subscription, user_id)
    if sub is None:
        sub = Subscription(user_id=user_id, plan="premium", expires_at=now, source=source)
        s.add(sub)
    base = max(_aware(sub.expires_at), now)
    sub.expires_at = base + timedelta(days=days)
    if sub.source != "stars":  # у платной подписки источник не трогаем — по нему работает автопродление
        sub.source = source
    sub.updated_at = now
    await s.flush()
    return sub


async def revoke(s, user_id: int) -> bool:
    sub = await s.get(Subscription, user_id)
    if not sub:
        return False
    sub.expires_at, sub.auto_renew, sub.updated_at = utcnow(), False, utcnow()
    await s.flush()
    return True

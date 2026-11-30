"""Лимиты по тарифу. Считаются в окне из N дней (по умолчанию 3):

- окно открывается первым запросом пользователя и длится window_days;
- конспекты и разборы частей — одна корзина, скачивания — другая; неудачные задачи не считаются;
- если пользователь исчерпал лимит, в конце окна бот сам напишет, что лимиты обновились
  (см. notify_limit_resets в воркере);
- когда лимит окна кончился, тратятся бонусы (за приглашения друзей): BonusGrant минус задачи с JobBonus;
- владелец — без лимитов.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app import plans, runtime
from app.config import Settings
from app.db.models import BonusGrant, Job, JobBonus, Subscription, UsageWindow, User, utcnow

BUCKETS = {
    "summary": ("youtube_summary", "deep_dive"),
    "download": ("youtube_video",),
}
# Задача «в очереди» старше этого срока уже не выполнится (перезапуск, сбой) — лимит она больше не держит.
STALE_QUEUED = timedelta(hours=2)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Denied:
    """Отказ по лимиту — из него собирается сообщение пользователю (app/texts.py)."""
    bucket: str
    plan: plans.Plan
    limit: int
    used: int
    reset_at: datetime | None
    window_days: int
    premium_ended_at: datetime | None = None  # недавно закончился Премиум — скажем об этом в сообщении


@dataclass
class Usage:
    plan: plans.Plan
    window_days: int
    used: dict[str, int]
    reset_at: datetime | None   # None — окно ещё не открыто (ничего не потрачено)
    bonus: dict[str, int] | None = None  # бонусы, которые ещё можно потратить

    def limit(self, bucket: str) -> int | None:
        return self.plan.summaries if bucket == "summary" else self.plan.downloads

    def left(self, bucket: str) -> int | None:
        """Осталось в окне (без бонусов)."""
        lim = self.limit(bucket)
        return None if lim is None else max(0, lim - self.used[bucket])

    def bonus_left(self, bucket: str) -> int:
        return (self.bonus or {}).get(bucket, 0)

    def total_left(self, bucket: str) -> int | None:
        left = self.left(bucket)
        return None if left is None else left + self.bonus_left(bucket)


async def _active_window(s, user_id: int) -> UsageWindow | None:
    win = await s.get(UsageWindow, user_id)
    return win if win and _aware(win.ends_at) > utcnow() else None


async def _used(s, user_id: int, bucket: str, since: datetime) -> int:
    fresh = utcnow() - STALE_QUEUED
    q = select(func.count()).select_from(Job).where(
        Job.user_id == user_id, Job.kind.in_(BUCKETS[bucket]), Job.created_at >= since,
        (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh)))
    return (await s.execute(q)).scalar_one()


async def bonus_left(s, user_id: int, bucket: str) -> int:
    """Начислено бонусов минус потрачено (задачи с JobBonus, которые выполнены или ещё в работе)."""
    col = BonusGrant.summaries if bucket == "summary" else BonusGrant.downloads
    granted = (await s.execute(select(func.coalesce(func.sum(col), 0)).where(BonusGrant.user_id == user_id))).scalar_one()
    if not granted:
        return 0
    fresh = utcnow() - STALE_QUEUED
    spent = (await s.execute(
        select(func.count()).select_from(JobBonus).join(Job, Job.id == JobBonus.job_id).where(
            JobBonus.user_id == user_id, JobBonus.bucket == bucket,
            (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh))))).scalar_one()
    return max(0, int(granted) - spent)


async def grant_bonus(s, user_id: int, summaries: int, downloads: int, reason: str) -> None:
    if summaries or downloads:
        s.add(BonusGrant(user_id=user_id, summaries=summaries, downloads=downloads, reason=reason[:32]))
        await s.flush()


async def _lock_user(s, user_id: int) -> None:
    """Запросы одного пользователя идут параллельно (несколько ссылок сразу, двойное нажатие).
    Блокировка строки пользователя до конца транзакции не даёт им вместе превысить лимит."""
    await s.execute(select(User.id).where(User.id == user_id).with_for_update())


async def usage(s, settings: Settings, user_id: int, rt: runtime.Runtime | None = None) -> Usage:
    rt = rt or await runtime.load(s, settings)
    plan = await plans.plan_for(s, settings, user_id, rt)
    win = await _active_window(s, user_id)
    used = {b: (await _used(s, user_id, b, _aware(win.started_at)) if win else 0) for b in BUCKETS}
    bonus = {b: await bonus_left(s, user_id, b) for b in BUCKETS} if plan.summaries is not None else {}
    return Usage(plan, rt.window_days, used, _aware(win.ends_at) if win else None, bonus)


async def available(s, settings: Settings, user_id: int, bucket: str) -> int | None:
    """Сколько ещё можно: остаток окна плюс бонусы; None — без лимита."""
    return (await usage(s, settings, user_id)).total_left(bucket)


async def reserve_up_to(s, settings: Settings, user_id: int, bucket: str, n: int = 1) -> tuple[int, Denied | None]:
    """Занять до n единиц лимита — сколько помещается (сами задачи создаёт вызывающий в той же транзакции).
    Возвращает (сколько занято, отказ). Отказ — только когда не поместилось ничего."""
    await _lock_user(s, user_id)
    u = await usage(s, settings, user_id)
    lim = u.limit(bucket)
    if lim is None:
        return n, None
    used = u.used[bucket]
    win = await s.get(UsageWindow, user_id)
    active = win if win and _aware(win.ends_at) > utcnow() else None
    from_window = min(n, max(0, lim - used))
    from_bonus = min(n - from_window, u.bonus_left(bucket))  # лимит окна кончился — тратим бонусы
    if from_bonus:
        pending = s.info.setdefault("bonus_pending", {})  # repo.create_job пометит эти задачи как бонусные
        pending[(user_id, bucket)] = pending.get((user_id, bucket), 0) + from_bonus
    granted = from_window + from_bonus
    if granted == 0:
        if active:
            active.notify = True  # упёрся в лимит — сообщим, когда обновится
        ended = None
        if u.plan.key == "free":
            sub = await s.get(Subscription, user_id)
            if sub and utcnow() - timedelta(days=14) < _aware(sub.expires_at) <= utcnow():
                ended = _aware(sub.expires_at)
        await s.flush()
        return 0, Denied(bucket, u.plan, lim, used, u.reset_at, u.window_days, ended)
    now = utcnow()
    if active is None and from_window:  # первое обращение в новом окне
        if win is None:
            win = UsageWindow(user_id=user_id)
            s.add(win)
        win.started_at, win.ends_at, win.notify = now, now + timedelta(days=u.window_days), False
        active = win
    if active and used + from_window >= lim:
        active.notify = True  # лимит окна выбран полностью
    await s.flush()
    return granted, None


async def reserve(s, settings: Settings, user_id: int, bucket: str, n: int = 1) -> Denied | None:
    """Занять ровно n единиц — всё или ничего. None — можно; Denied — нельзя."""
    await _lock_user(s, user_id)
    u = await usage(s, settings, user_id)
    left = u.total_left(bucket)
    if left is not None and 0 < left < n:  # часть поместилась бы, но просили всё сразу
        return Denied(bucket, u.plan, u.limit(bucket), u.used[bucket], u.reset_at, u.window_days)
    return (await reserve_up_to(s, settings, user_id, bucket, n))[1]


async def reset_window(s, user_id: int) -> None:
    """Начать с чистого листа (например, после оплаты Премиума)."""
    win = await s.get(UsageWindow, user_id)
    if win:
        await s.delete(win)
        await s.flush()

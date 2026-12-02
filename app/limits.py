"""Лимиты по тарифу — на видео, а не на действия.

- Новое видео тратит одну единицу лимита. Дальше с ним можно всё и сколько угодно: конспект, расшифровка,
  скачивание в любом качестве, подробные разборы частей — уже без лимита (в том числе в следующих окнах).
- Окно лимитов открывается первым запросом и длится limit_days дней (по умолчанию неделя). Если человек
  упёрся в лимит, в конце окна бот сам напишет, что лимиты обновились (notify_limit_resets в воркере).
- Неудачные задачи не считаются: видео, по которому ничего не получилось, лимит не тратит.
- Когда лимит окна кончился, тратятся бонусы за приглашения друзей (BonusGrant минус задачи с JobBonus).
- Владелец — без лимитов.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, func, select

from app import plans, runtime
from app.config import Settings
from app.db.models import BonusGrant, Job, JobBonus, Subscription, UsageWindow, User, utcnow

# действия, которые «обрабатывают» видео; target у всех начинается с id видео (11 символов)
VIDEO_KINDS = ("youtube_summary", "deep_dive", "transcript", "youtube_video")
# Задача «в очереди» старше этого срока уже не выполнится (перезапуск, сбой) — лимит она больше не держит.
STALE_QUEUED = timedelta(hours=2)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def video_of(target: str) -> str:
    return (target or "")[:11]


_VID = func.substr(Job.target, 1, 11)


def _counted(user_id: int):
    """Задачи пользователя, которые держат лимит: выполненные и свежие в очереди."""
    fresh = utcnow() - STALE_QUEUED
    return (Job.user_id == user_id, Job.kind.in_(VIDEO_KINDS),
            (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh)))


_IS_BONUS = exists().where(JobBonus.job_id == Job.id)


@dataclass
class Denied:
    """Отказ по лимиту — из него собирается сообщение пользователю (app/texts.py)."""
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
    used: int                   # новых видео в текущем окне
    reset_at: datetime | None   # None — окно ещё не открыто (ничего не потрачено)
    bonus: int = 0              # бонусных видео, которые ещё можно потратить

    @property
    def limit(self) -> int | None:
        return self.plan.videos

    def left(self) -> int | None:
        """Осталось в окне (без бонусов)."""
        return None if self.limit is None else max(0, self.limit - self.used)

    def total_left(self) -> int | None:
        left = self.left()
        return None if left is None else left + self.bonus


async def _active_window(s, user_id: int) -> UsageWindow | None:
    win = await s.get(UsageWindow, user_id)
    return win if win and _aware(win.ends_at) > utcnow() else None


async def known(s, user_id: int, video_id: str) -> bool:
    """Это видео человек уже обрабатывал — дальнейшие действия с ним лимит не тратят."""
    q = select(Job.id).where(*_counted(user_id), _VID == video_id[:11]).limit(1)
    return (await s.execute(q)).first() is not None


async def _used(s, user_id: int, since: datetime) -> int:
    """Сколько новых видео в окне: обработанные с его начала, кроме уже знакомых раньше и оплаченных бонусом."""
    before = select(_VID).where(*_counted(user_id), Job.created_at < since)
    by_bonus = select(_VID).where(*_counted(user_id), _IS_BONUS)
    q = select(func.count(func.distinct(_VID))).where(
        *_counted(user_id), Job.created_at >= since, _VID.not_in(before), _VID.not_in(by_bonus))
    return (await s.execute(q)).scalar_one()


async def bonus_left(s, user_id: int) -> int:
    """Начислено бонусных видео минус потрачено (задачи с JobBonus, которые выполнены или ещё в работе)."""
    granted = (await s.execute(select(func.coalesce(func.sum(BonusGrant.videos), 0))
                               .where(BonusGrant.user_id == user_id))).scalar_one()
    if not granted:
        return 0
    spent = (await s.execute(select(func.count()).select_from(Job).where(*_counted(user_id), _IS_BONUS))).scalar_one()
    return max(0, int(granted) - spent)


async def grant_bonus(s, user_id: int, videos: int, reason: str) -> None:
    if videos:
        s.add(BonusGrant(user_id=user_id, videos=videos, reason=reason[:32]))
        await s.flush()


async def _lock_user(s, user_id: int) -> None:
    """Запросы одного пользователя идут параллельно (несколько ссылок сразу, двойное нажатие).
    Блокировка строки пользователя до конца транзакции не даёт им вместе превысить лимит."""
    await s.execute(select(User.id).where(User.id == user_id).with_for_update())


async def usage(s, settings: Settings, user_id: int, rt: runtime.Runtime | None = None) -> Usage:
    rt = rt or await runtime.load(s, settings)
    plan = await plans.plan_for(s, settings, user_id, rt)
    win = await _active_window(s, user_id)
    used = await _used(s, user_id, _aware(win.started_at)) if win else 0
    bonus = await bonus_left(s, user_id) if plan.videos is not None else 0
    return Usage(plan, rt.limit_days, used, _aware(win.ends_at) if win else None, bonus)


async def available(s, settings: Settings, user_id: int) -> int | None:
    """Сколько ещё новых видео можно: остаток окна плюс бонусы; None — без лимита."""
    return (await usage(s, settings, user_id)).total_left()


async def reserve(s, settings: Settings, user_id: int, video_id: str) -> Denied | None:
    """Можно ли что-то сделать с этим видео. None — можно (задачу создаёт вызывающий в той же транзакции);
    Denied — лимит новых видео исчерпан."""
    await _lock_user(s, user_id)
    u = await usage(s, settings, user_id)
    lim = u.limit
    if lim is None or await known(s, user_id, video_id):
        return None
    win = await s.get(UsageWindow, user_id)
    active = win if win and _aware(win.ends_at) > utcnow() else None
    if u.used < lim:
        now = utcnow()
        if active is None:  # первое новое видео в новом окне
            if win is None:
                win = UsageWindow(user_id=user_id)
                s.add(win)
            win.started_at, win.ends_at, win.notify = now, now + timedelta(days=u.window_days), False
            active = win
        if u.used + 1 >= lim:
            active.notify = True  # лимит окна выбран полностью — сообщим, когда обновится
        await s.flush()
        return None
    if u.bonus > 0:  # лимит окна кончился — тратим бонус; repo.create_job пометит задачу как бонусную
        s.info.setdefault("bonus_pending", set()).add((user_id, video_id[:11]))
        return None
    if active:
        active.notify = True  # упёрся в лимит — сообщим, когда обновится
    ended = None
    if u.plan.key == "free":
        sub = await s.get(Subscription, user_id)
        if sub and utcnow() - timedelta(days=14) < _aware(sub.expires_at) <= utcnow():
            ended = _aware(sub.expires_at)
    await s.flush()
    return Denied(u.plan, lim, u.used, u.reset_at, u.window_days, ended)


async def reset_window(s, user_id: int) -> None:
    """Начать с чистого листа (например, после оплаты Премиума)."""
    win = await s.get(UsageWindow, user_id)
    if win:
        await s.delete(win)
        await s.flush()

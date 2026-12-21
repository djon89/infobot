"""Лимиты по тарифу: отдельно конспекты, скачивания и тексты видео — за окно из limit_days дней (неделя).

- Окно открывается первым запросом и длится limit_days дней. Если человек упёрся в лимит, в конце окна бот сам
  напишет, что лимиты обновились (notify_limit_resets в воркере).
- Счётчик считает новые видео: повторное действие с тем же видео в том же счётчике бесплатно — открыть конспект
  ещё раз, разобрать часть уже законспектированного видео, скачать его в другом качестве.
- Неудачные задачи не считаются; задача, зависшая в очереди дольше двух часов, тоже.
- Когда лимит окна кончился, тратятся бонусы (BonusPack) этого вида — сначала те, что сгорают раньше.
- Лимит текстов видео пользователю не показываем; сообщаем о нём, только когда он кончился.
- Владелец — без лимитов.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, func, select

from app import plans, runtime
from app.config import Settings
from app.db.models import BonusPack, BonusSpend, HdSpend, Job, Subscription, UncountedJob, UsageWindow, User, utcnow

BUCKETS = {
    "summary": ("youtube_summary", "deep_dive"),
    "download": ("youtube_video",),
    "transcript": ("transcript",),
}
BONUS_BUCKETS = ("summary", "download")           # бонусы бывают на конспекты и скачивания
HD = "hd"              # и «скачивание в HD»: бесплатному — один раз скачать выше потолка тарифа (до HD_MAX)
HD_MAX = "1080"
SHORT_SEC = 300        # короткие видео (Reels, Shorts, TikTok — до 5 минут) в Премиуме скачиваются без лимита


def short_free(plan, duration: int | float | None) -> bool:
    """Это скачивание не тратит лимит: Премиум и видео не длиннее SHORT_SEC."""
    return plan.key == "premium" and bool(duration) and 0 < duration <= SHORT_SEC


RESERVE = "reserve"    # короткий ролик по ссылке из бесплатного резерва (short_free за окно, сверх лимита)


async def reserve_used(s, user_id: int, days: int) -> int:
    """Сколько бесплатных коротких роликов из резерва человек скачал за последние days дней."""
    since, fresh = utcnow() - timedelta(days=days), utcnow() - STALE_QUEUED
    q = (select(func.count()).select_from(Job).join(UncountedJob, UncountedJob.job_id == Job.id)
         .where(Job.user_id == user_id, UncountedJob.reason == RESERVE, Job.created_at >= since,
                (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh))))
    return (await s.execute(q)).scalar_one()


async def mark_uncounted(s, job_id: int, reason: str = "short") -> None:
    if await s.get(UncountedJob, job_id) is None:
        s.add(UncountedJob(job_id=job_id, reason=reason))
        await s.flush()
KIND_BUCKET = {kind: b for b, kinds in BUCKETS.items() for kind in kinds}
# Задача «в очереди» старше этого срока уже не выполнится (перезапуск, сбой) — лимит она больше не держит.
STALE_QUEUED = timedelta(hours=2)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def bucket_of(kind: str) -> str | None:
    return KIND_BUCKET.get(kind)


_VID = func.substr(Job.target, 1, 11)
_IS_BONUS = exists().where(BonusSpend.job_id == Job.id)


def _counted(user_id: int, bucket: str):
    """Задачи пользователя в этом счётчике, которые держат лимит: выполненные и свежие в очереди."""
    fresh = utcnow() - STALE_QUEUED
    return (Job.user_id == user_id, Job.kind.in_(BUCKETS[bucket]),
            (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh)),
            ~exists().where(UncountedJob.job_id == Job.id))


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
    reset_at: datetime | None                      # None — окно ещё не открыто (ничего не потрачено)
    bonus: dict[str, int] = field(default_factory=dict)          # сколько бонусов осталось
    bonus_expires: dict[str, datetime | None] = field(default_factory=dict)  # когда сгорает ближайший
    short: tuple[int, int] | None = None   # бесплатные короткие ролики: (скачано, всего) — только бесплатный тариф

    def limit(self, bucket: str) -> int | None:
        return self.plan.limit(bucket)

    def left(self, bucket: str) -> int | None:
        """Осталось в окне (без бонусов)."""
        lim = self.limit(bucket)
        return None if lim is None else max(0, lim - self.used[bucket])

    def bonus_left(self, bucket: str) -> int:
        return self.bonus.get(bucket, 0)

    def total_left(self, bucket: str) -> int | None:
        left = self.left(bucket)
        return None if left is None else left + self.bonus_left(bucket)


async def _active_window(s, user_id: int) -> UsageWindow | None:
    win = await s.get(UsageWindow, user_id)
    return win if win and _aware(win.ends_at) > utcnow() else None


async def known(s, user_id: int, bucket: str, video_id: str) -> bool:
    """С этим видео человек уже делал это действие — повтор лимит не тратит."""
    q = select(Job.id).where(*_counted(user_id, bucket), _VID == video_id[:11]).limit(1)
    return (await s.execute(q)).first() is not None


async def _used(s, user_id: int, bucket: str, since: datetime) -> int:
    """Сколько новых видео в окне: с его начала, кроме знакомых раньше и оплаченных бонусом."""
    before = select(_VID).where(*_counted(user_id, bucket), Job.created_at < since)
    by_bonus = select(_VID).where(*_counted(user_id, bucket), _IS_BONUS)
    q = select(func.count(func.distinct(_VID))).where(
        *_counted(user_id, bucket), Job.created_at >= since, _VID.not_in(before), _VID.not_in(by_bonus))
    return (await s.execute(q)).scalar_one()


# ---------- бонусы ----------

async def packs(s, user_id: int, bucket: str | None = None, live_only: bool = True) -> list[tuple[BonusPack, int]]:
    """Пачки бонусов и сколько в каждой осталось: [(пачка, остаток)], сначала те, что сгорают раньше."""
    fresh = utcnow() - STALE_QUEUED
    spent = (select(func.count()).select_from(BonusSpend).join(Job, Job.id == BonusSpend.job_id)
             .where(BonusSpend.pack_id == BonusPack.id,
                    (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh)))
             .scalar_subquery())
    q = select(BonusPack, spent).where(BonusPack.user_id == user_id)
    q = q.where(BonusPack.kind == bucket) if bucket else q.where(BonusPack.kind.in_(BONUS_BUCKETS))
    if live_only:
        q = q.where((BonusPack.expires_at.is_(None)) | (BonusPack.expires_at > utcnow()))
    rows = [(p, max(0, p.amount - int(n))) for p, n in (await s.execute(q)).all()]
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(rows, key=lambda r: (_aware(r[0].expires_at) or far, r[0].id))


async def bonus_left(s, user_id: int, bucket: str) -> int:
    return sum(left for _, left in await packs(s, user_id, bucket))


async def grant(s, user_id: int, bucket: str, amount: int, reason: str, days: int | None = None,
                campaign_id: int | None = None) -> BonusPack | None:
    """Начислить бонус. days=None — бессрочно."""
    if not amount or bucket not in (*BONUS_BUCKETS, HD):
        return None
    p = BonusPack(user_id=user_id, kind=bucket, amount=amount, reason=reason[:48], campaign_id=campaign_id,
                  expires_at=utcnow() + timedelta(days=days) if days else None)
    s.add(p)
    await s.flush()
    return p


async def hd_packs(s, user_id: int) -> list[tuple[BonusPack, int]]:
    """Живые бонусы «скачивание в HD» и сколько в каждой пачке осталось, сначала те, что сгорают раньше."""
    fresh = utcnow() - STALE_QUEUED
    spent = (select(func.count()).select_from(HdSpend).join(Job, Job.id == HdSpend.job_id)
             .where(HdSpend.pack_id == BonusPack.id,
                    (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh)))
             .scalar_subquery())
    q = select(BonusPack, spent).where(BonusPack.user_id == user_id, BonusPack.kind == HD,
                                       (BonusPack.expires_at.is_(None)) | (BonusPack.expires_at > utcnow()))
    rows = [(p, max(0, p.amount - int(n))) for p, n in (await s.execute(q)).all()]
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(rows, key=lambda r: (_aware(r[0].expires_at) or far, r[0].id))


async def hd_left(s, user_id: int) -> int:
    return sum(left for _, left in await hd_packs(s, user_id))


def hd_allows(quality: str) -> bool:
    """Это качество можно скачать бонусом «в HD» (выше — «Максимум», 4K — только в Премиуме)."""
    order = plans.QUALITY_ORDER
    return quality in order and order.index(quality) <= order.index(HD_MAX)


async def use_hd(s, user_id: int, job_id: int) -> bool:
    """Потратить бонус «в HD» на эту задачу. False — бонусов нет."""
    live = [p for p, left in await hd_packs(s, user_id) if left > 0]
    if not live:
        return False
    s.add(HdSpend(job_id=job_id, pack_id=live[0].id, user_id=user_id))
    await s.flush()
    return True


async def _lock_user(s, user_id: int) -> None:
    """Запросы одного пользователя идут параллельно (несколько ссылок сразу, двойное нажатие).
    Блокировка строки пользователя до конца транзакции не даёт им вместе превысить лимит."""
    await s.execute(select(User.id).where(User.id == user_id).with_for_update())


async def usage(s, settings: Settings, user_id: int, rt: runtime.Runtime | None = None) -> Usage:
    rt = rt or await runtime.load(s, settings)
    plan = await plans.plan_for(s, settings, user_id, rt)
    win = await _active_window(s, user_id)
    used = {b: (await _used(s, user_id, b, _aware(win.started_at)) if win else 0) for b in BUCKETS}
    u = Usage(plan, rt.limit_days, used, _aware(win.ends_at) if win else None)
    if plan.key == "free" and rt.short_free > 0:
        u.short = (await reserve_used(s, user_id, rt.limit_days), rt.short_free)
    if not plan.unlimited:
        for b in BONUS_BUCKETS:
            live = [(p, left) for p, left in await packs(s, user_id, b) if left > 0]
            u.bonus[b] = sum(left for _, left in live)
            u.bonus_expires[b] = _aware(live[0][0].expires_at) if live else None
        if plan.max_quality is not None:
            hd = [(p, left) for p, left in await hd_packs(s, user_id) if left > 0]
            if hd:
                u.bonus[HD] = sum(left for _, left in hd)
                u.bonus_expires[HD] = _aware(hd[0][0].expires_at)
    return u


async def available(s, settings: Settings, user_id: int, bucket: str) -> int | None:
    """Сколько ещё новых видео в этом счётчике: остаток окна плюс бонусы; None — без лимита."""
    return (await usage(s, settings, user_id)).total_left(bucket)


async def reserve(s, settings: Settings, user_id: int, bucket: str, video_id: str) -> Denied | None:
    """Можно ли сделать это действие с этим видео. None — можно (задачу создаёт вызывающий в той же транзакции,
    через repo.create_job); Denied — лимит исчерпан."""
    await _lock_user(s, user_id)
    u = await usage(s, settings, user_id)
    lim = u.limit(bucket)
    if lim is None or await known(s, user_id, bucket, video_id):
        return None
    used = u.used[bucket]
    win = await s.get(UsageWindow, user_id)
    active = win if win and _aware(win.ends_at) > utcnow() else None
    if used < lim:
        now = utcnow()
        if active is None:  # первое новое видео в новом окне
            if win is None:
                win = UsageWindow(user_id=user_id)
                s.add(win)
            win.started_at, win.ends_at, win.notify = now, now + timedelta(days=u.window_days), False
            active = win
        if used + 1 >= lim and bucket != "transcript":
            active.notify = True  # лимит окна выбран полностью — сообщим, когда обновится
        await s.flush()
        return None
    if bucket in BONUS_BUCKETS:
        live = [p for p, left in await packs(s, user_id, bucket) if left > 0]
        if live:  # лимит окна кончился — тратим бонус, который сгорает раньше всех
            s.info.setdefault("bonus_pending", {})[(user_id, video_id[:11], bucket)] = live[0].id
            return None
    if active:
        active.notify = True  # упёрся в лимит — сообщим, когда обновится
    ended = None
    if u.plan.key == "free":
        sub = await s.get(Subscription, user_id)
        if sub and utcnow() - timedelta(days=14) < _aware(sub.expires_at) <= utcnow():
            ended = _aware(sub.expires_at)
    await s.flush()
    return Denied(bucket, u.plan, lim, used, u.reset_at, u.window_days, ended)


async def reset_window(s, user_id: int) -> None:
    """Начать с чистого листа (например, после оплаты Премиума)."""
    win = await s.get(UsageWindow, user_id)
    if win:
        await s.delete(win)
        await s.flush()


# ---------- перенос старых бонусов ----------

MIGRATION_KEY = "migr:limits_v2"
OLD_LIMIT_KEYS = ("cfg:free_summaries", "cfg:free_downloads", "cfg:premium_summaries", "cfg:premium_downloads",
                  "cfg:window_days", "cfg:free_videos", "cfg:premium_videos", "cfg:ref_bonus_videos",
                  "cfg:ref_friend_videos")


async def migrate(s) -> int:
    """Один раз при запуске версии 1.22: забыть старые настройки лимитов (до 1.13 окно было 3 дня, в 1.13–1.21 лимит
    был общий «на видео» — эти значения больше не подходят, действуют новые по умолчанию) и перенести несгоревшие
    бонусы «на видео» в новые пачки:
    каждое бонусное видео — конспект и скачивание, без срока (раньше обещали, что они не сгорают)."""
    from app.db.models import BonusGrant, BotMeta, JobBonus
    if await s.get(BotMeta, MIGRATION_KEY):
        return 0
    for key in OLD_LIMIT_KEYS:
        row = await s.get(BotMeta, key)
        if row:
            await s.delete(row)
    fresh = utcnow() - STALE_QUEUED
    moved = 0
    users = (await s.execute(select(BonusGrant.user_id).distinct())).scalars().all()
    for uid in users:
        granted = (await s.execute(select(func.coalesce(func.sum(BonusGrant.videos), 0))
                                   .where(BonusGrant.user_id == uid))).scalar_one()
        spent = (await s.execute(select(func.count()).select_from(JobBonus).join(Job, Job.id == JobBonus.job_id).where(
            JobBonus.user_id == uid,
            (Job.status == "done") | ((Job.status == "queued") & (Job.created_at >= fresh))))).scalar_one()
        left = max(0, int(granted) - int(spent))
        if left:
            for b in BONUS_BUCKETS:
                await grant(s, uid, b, left, "old_bonus")
            moved += 1
    s.add(BotMeta(key=MIGRATION_KEY, value=str(moved)))
    await s.flush()
    return moved

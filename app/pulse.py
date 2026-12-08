"""«Пульс» — утренний отчёт владельцу за вчерашний день: пользователи, воронка новичков, источники и реклама,
когорты по неделям, деньги, нагрузка и короткий список «на что обратить внимание».

Приходит каждый день в pulse_hour (по умолчанию 9:00, время бота), по запросу — /pulse. Выключить: /set pulse off.
Владельцы бота в цифры не входят (их собственные тесты не искажают картину).

Определения:
- «пришёл» — первый раз написал боту (запись в users);
- «пользовался» — в этот день хотя бы одна успешная задача: конспект, разбор части, текст или скачивание;
- когорта — люди, пришедшие за одну неделю (с понедельника); клетка — сколько процентов из них пользовались ботом
  на N-й неделе после прихода (0 — неделя прихода).
"""
import logging
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError
from sqlalchemy import func, select

from app import runtime
from app.config import Settings
from app.db.models import (BotMeta, Campaign, Job, LlmUsage, Payment, RetentionSend, Subscription, User, UserProfile,
                           UsageWindow, utcnow)

log = logging.getLogger(__name__)

ACTIVE_KINDS = ("youtube_summary", "deep_dive", "youtube_video", "transcript")
KIND_NAMES = {"youtube_summary": "конспекты", "deep_dive": "разборы", "youtube_video": "скачивания",
              "transcript": "тексты"}
COHORT_WEEKS = 6
SENT_KEY = "pulse:sent:"   # + дата: отчёт за этот день уже отправлен


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Clock:
    """Границы суток по времени бота."""
    tz: ZoneInfo
    day: date                       # отчётный день (вчера)

    def start(self, d: date) -> datetime:
        return datetime(d.year, d.month, d.day, tzinfo=self.tz).astimezone(timezone.utc)

    def local_day(self, dt: datetime) -> date:
        return _aware(dt).astimezone(self.tz).date()

    @property
    def ys(self) -> datetime:
        return self.start(self.day)

    @property
    def ye(self) -> datetime:
        return self.start(self.day + timedelta(days=1))


def _pct(a: int, b: int) -> str:
    return f"{round(100 * a / b)}%" if b else "—"


def _delta(usual: float) -> str:
    """Сравнение со средним в день за прошлую неделю: «(обычно ~8 в день)» или «(за прошлую неделю всего 3)»."""
    week = round(usual * 7)
    if not week:
        return " (за прошлую неделю — ни одного)"
    return f" (обычно ~{usual:.0f} в день)" if usual >= 1 else f" (за прошлую неделю всего {week})"


def _source_label(src: str | None, names: dict[str, str]) -> str:
    if not src:
        return "без метки"
    if src == "ref":
        return "приглашения друзей"
    if src == "share":
        return "поделились конспектом"
    if src.startswith("c_"):
        return f"🔗 {names.get(src[2:], src[2:])}"
    return src


async def _active_users(s, since: datetime, until: datetime, owners) -> int:
    q = select(func.count(func.distinct(Job.user_id))).where(
        Job.status == "done", Job.kind.in_(ACTIVE_KINDS), Job.created_at >= since, Job.created_at < until,
        Job.user_id.not_in(owners))
    return (await s.execute(q)).scalar_one()


async def _jobs_of(s, uids: list[int], since: datetime) -> dict[int, list[tuple[datetime, str, str]]]:
    """Успешные задачи этих людей с момента since: {uid: [(когда, вид, видео)]}."""
    out: dict[int, list] = {}
    for i in range(0, len(uids), 500):
        q = select(Job.user_id, Job.created_at, Job.kind, Job.target).where(
            Job.user_id.in_(uids[i:i + 500]), Job.status == "done", Job.kind.in_(ACTIVE_KINDS),
            Job.created_at >= since)
        for uid, at, kind, target in (await s.execute(q)).all():
            out.setdefault(uid, []).append((_aware(at), kind, target[:11]))
    return out


async def build(s, settings: Settings, now: datetime | None = None) -> str:
    now = now or utcnow()
    tz = ZoneInfo(settings.default_tz)
    c = Clock(tz, now.astimezone(tz).date() - timedelta(days=1))
    owners = list(settings.owner_ids) or [0]
    rt = await runtime.load(s, settings)
    ys, ye = c.ys, c.ye
    notes: list[str] = []
    out = [f"☀️ <b>Пульс бота за {c.day:%d.%m}</b>"]

    # ---------- пользователи ----------
    not_owner = User.id.not_in(owners)
    total = (await s.execute(select(func.count()).select_from(User).where(not_owner, User.created_at < ye))).scalar_one()
    new_y = (await s.execute(select(func.count()).select_from(User).where(
        not_owner, User.created_at >= ys, User.created_at < ye))).scalar_one()
    new_prev = (await s.execute(select(func.count()).select_from(User).where(
        not_owner, User.created_at >= ys - timedelta(days=7), User.created_at < ys))).scalar_one() / 7
    dau = await _active_users(s, ys, ye, owners)
    dau_prev = [await _active_users(s, ys - timedelta(days=k), ye - timedelta(days=k), owners) for k in range(1, 8)]
    wau = await _active_users(s, ye - timedelta(days=7), ye, owners)
    mau = await _active_users(s, ye - timedelta(days=30), ye, owners)
    out += ["", "<b>👥 Пользователи</b>",
            f"Всего: {total} · новых: {new_y}{_delta(new_prev)}",
            f"Пользовались: за день {dau}{_delta(sum(dau_prev) / 7)} · за 7 дней {wau} · за 30 дней {mau}"]
    if mau:
        out.append(f"Возвращаемость (день / месяц): {_pct(dau, mau)} — чем выше, тем больше бот стал привычкой")
    if new_prev >= 3 and new_y < new_prev / 2:
        notes.append(f"Новых вдвое меньше обычного ({new_y} против {new_prev:.0f}) — проверьте рекламу и ссылки.")
    elif new_prev >= 2 and new_y > new_prev * 2:
        notes.append(f"Всплеск новых: {new_y} против обычных {new_prev:.0f} — источник смотрите ниже.")

    # ---------- воронка новичков за 7 дней ----------
    week_start = ys - timedelta(days=6)
    newbies = (await s.execute(select(User.id, User.created_at).where(
        not_owner, User.created_at >= week_start, User.created_at < ye))).all()
    uids = [u for u, _ in newbies]
    jobs = await _jobs_of(s, uids, week_start)
    paid_ids = set((await s.execute(select(Payment.user_id).where(
        Payment.user_id.in_(uids or [0]), Payment.refunded.is_(False)).distinct())).scalars())
    started = {u: _aware(at) for u, at in newbies}
    did = {u for u in uids if jobs.get(u)}
    again = {u for u in did if len({c.local_day(at) for at, _, _ in jobs[u]}) >= 2}
    three = {u for u in did if len({vid for _, _, vid in jobs[u]}) >= 3}
    waits = [(min(at for at, _, _ in jobs[u]) - started[u]).total_seconds() / 60 for u in did]
    n = len(uids)
    out += ["", f"<b>🪜 Воронка новичков за 7 дней</b> ({(c.day - timedelta(days=6)):%d.%m}–{c.day:%d.%m})",
            f"Пришли {n} → получили первый результат {len(did)} ({_pct(len(did), n)}) → вернулись в другой день "
            f"{len(again)} ({_pct(len(again), n)}) → 3+ видео {len(three)} → оплатили {len(paid_ids)}"]
    if waits:
        med = statistics.median(waits)
        out.append(f"До первого результата: в среднем {med:.0f} мин" if med < 120 else
                   f"До первого результата: в среднем {med / 60:.0f} ч")
    if n >= 5 and len(did) < n * 0.4:
        notes.append(f"До первого результата доходят только {_pct(len(did), n)} новичков — "
                     "стоит упростить приветствие или пример.")

    # ---------- источники ----------
    names = {cp.code: cp.name for cp in (await s.execute(select(Campaign))).scalars()}
    prof = dict((await s.execute(select(UserProfile.user_id, UserProfile.source).where(
        UserProfile.user_id.in_(uids or [0])))).all())
    by_src: dict[str, list[int]] = {}
    yesterday_src: dict[str, int] = {}
    for u in uids:
        src = prof.get(u)
        row = by_src.setdefault(src or "", [0, 0, 0])
        row[0] += 1
        row[1] += u in did
        row[2] += u in paid_ids
        if ys <= started[u] < ye:
            yesterday_src[src or ""] = yesterday_src.get(src or "", 0) + 1
    if by_src:
        out += ["", "<b>📣 Откуда пришли за 7 дней</b> (пришли → пользуются → оплатили; в скобках — вчера)"]
        for src, (a, b, p) in sorted(by_src.items(), key=lambda kv: -kv[1][0])[:8]:
            y = yesterday_src.get(src, 0)
            out.append(f"• {_source_label(src or None, names)}: {a} → {b} → {p}" + (f" ({y})" if y else ""))
            if src.startswith("c_") and a >= 5 and b == 0:
                notes.append(f"Ссылка «{_source_label(src, names)[2:]}»: пришли {a}, но никто не начал пользоваться.")

    # ---------- когорты ----------
    this_monday = c.day - timedelta(days=c.day.weekday())
    first = this_monday - timedelta(weeks=COHORT_WEEKS - 1)
    cohort_users = (await s.execute(select(User.id, User.created_at).where(
        not_owner, User.created_at >= c.start(first), User.created_at < ye))).all()
    cjobs = await _jobs_of(s, [u for u, _ in cohort_users], c.start(first))
    weeks: dict[date, list[int]] = {}
    for u, at in cohort_users:
        d = c.local_day(at)
        weeks.setdefault(d - timedelta(days=d.weekday()), []).append(u)
    if weeks:
        out += ["", "<b>📅 Когорты</b>: % пользовавшихся на N-й неделе после прихода", "<pre>",
                "неделя  чел " + "".join(f"{k:>4}" for k in range(COHORT_WEEKS))]
        for wk in sorted(weeks, reverse=True):
            members = weeks[wk]
            cells = []
            for k in range(COHORT_WEEKS):
                w0 = wk + timedelta(weeks=k)
                if w0 > c.day:
                    break
                w1 = w0 + timedelta(days=7)
                act = sum(1 for u in members
                          if any(w0 <= c.local_day(at) < w1 for at, _, _ in cjobs.get(u, [])))
                cells.append(f"{round(100 * act / len(members)):>4}")
            out.append(f"{wk:%d.%m} {len(members):>5} " + "".join(cells))
        out.append("</pre>")

    # ---------- как пользуются ----------
    by_kind = dict((await s.execute(select(Job.kind, func.count()).where(
        Job.status == "done", Job.created_at >= ys, Job.created_at < ye, Job.user_id.not_in(owners))
        .group_by(Job.kind))).all())
    failed = (await s.execute(select(func.count()).select_from(Job).where(
        Job.status == "failed", Job.created_at >= ys, Job.created_at < ye, Job.user_id.not_in(owners)))).scalar_one()
    done = sum(by_kind.get(k, 0) for k in ACTIVE_KINDS)
    limited = (await s.execute(select(func.count()).select_from(UsageWindow).where(
        UsageWindow.notify.is_(True), UsageWindow.ends_at > now, UsageWindow.user_id.not_in(owners)))).scalar_one()
    usage = " · ".join(f"{name} {by_kind.get(k, 0)}" for k, name in KIND_NAMES.items())
    out += ["", "<b>⚙️ Как пользуются</b>", usage.capitalize()
            + (f" · на человека {done / dau:.1f}" if dau else "")]
    out.append(f"Ошибок: {failed} из {done + failed} ({_pct(failed, done + failed)})" if failed else "Ошибок не было")
    if limited:
        out.append(f"Упёрлись в лимит на этой неделе: {limited}")
    if done + failed >= 10 and failed > (done + failed) * 0.1:
        notes.append(f"Много ошибок: {_pct(failed, done + failed)} задач не получилось — подробности в /stats.")

    # ---------- деньги ----------
    pays, stars = (await s.execute(select(func.count(), func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.created_at >= ys, Payment.created_at < ye, Payment.refunded.is_(False),
        Payment.currency == "XTR"))).one()
    paying = (await s.execute(select(func.count()).select_from(Subscription).where(
        Subscription.source == "stars", Subscription.expires_at > now, Subscription.user_id.not_in(owners)))).scalar_one()
    cards, rub = (await s.execute(select(func.count(), func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.created_at >= ys, Payment.created_at < ye, Payment.refunded.is_(False),
        Payment.currency == "RUB"))).one()
    by_card = (await s.execute(select(func.count()).select_from(Subscription).where(
        Subscription.source == "card", Subscription.expires_at > now, Subscription.user_id.not_in(owners)))).scalar_one()
    trials = (await s.execute(select(func.count()).select_from(Subscription).where(
        Subscription.source.in_(("campaign", "retention")), Subscription.expires_at > now))).scalar_one()
    lapsed = (await s.execute(select(func.count()).select_from(Subscription).where(
        Subscription.expires_at >= ys, Subscription.expires_at < ye, Subscription.source != "grant",
        Subscription.user_id.not_in(owners)))).scalar_one()
    out += ["", "<b>⭐ Деньги</b>",
            f"Оплат вчера: {pays}" + (f" на {int(stars)} ⭐" if pays else "")
            + (f" · картой: {cards} на {int(rub)} ₽" if cards else "")
            + f" · платят сейчас: {paying} (≈ {paying * rt.price_stars} ⭐ в месяц)"
            + (f" · оплатили картой, Премиум идёт: {by_card}" if by_card else "")]
    extra = []
    if trials:
        extra.append(f"на пробном Премиуме: {trials}")
    if lapsed:
        extra.append(f"Премиум закончился вчера: {lapsed}")
        notes.append(f"У {lapsed} чел. вчера закончился Премиум — бот напомнит им сам (сценарий «Премиум закончился»).")
    if extra:
        out.append(" · ".join(extra).capitalize())
    cost = (await s.execute(select(func.coalesce(func.sum(LlmUsage.cost_usd), 0.0)).where(
        LlmUsage.created_at >= ys, LlmUsage.created_at < ye))).scalar_one()
    if cost:
        out.append(f"Нейросеть вчера: ${cost:.2f} по ценам API" + (f" · ${cost / dau:.3f} на человека" if dau else ""))

    # ---------- автосообщения ----------
    auto = (await s.execute(select(func.count()).select_from(RetentionSend).where(
        RetentionSend.sent_at >= ys, RetentionSend.sent_at < ye, RetentionSend.ok.is_(True)))).scalar_one()
    if auto:
        out.append(f"🤖 Автосообщений вчера: {auto} (что они дают — в отчёте по понедельникам, /retention)")

    out += ["", "<b>👀 На что обратить внимание</b>"] + ([f"• {x}" for x in notes] or ["• Всё ровно, тревожных сигналов нет"])
    text = "\n".join(out)
    return text if len(text) <= 4000 else text[:3990] + "…"


async def tick(ctx) -> bool:
    """Раз в час из воркера: в pulse_hour (время бота) отправить отчёт за вчера, один раз в день."""
    bot, sm, settings = ctx["bot"], ctx["sessionmaker"], ctx["settings"]
    return await send_daily(bot, sm, settings)


async def send_daily(bot, sessionmaker, settings: Settings, now: datetime | None = None) -> bool:
    now = now or utcnow()
    local = now.astimezone(ZoneInfo(settings.default_tz))
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        if rt.pulse != "on" or local.hour < rt.pulse_hour:
            return False
        key = f"{SENT_KEY}{local.date().isoformat()}"
        if await s.get(BotMeta, key):
            return False
        s.add(BotMeta(key=key, value=now.isoformat()))
        text = await build(s, settings, now)
        await s.commit()
    for uid in settings.owner_ids:
        try:
            await bot.send_message(uid, text, disable_notification=True)
        except TelegramAPIError as e:
            log.warning("pulse to %s failed: %s", uid, e)
    return True

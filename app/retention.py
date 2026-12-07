"""Автосообщения для удержания: кому, когда и что бот пишет сам, и еженедельный отчёт владельцу.

Сценарии (в порядке важности — человеку уходит не больше одного сообщения за раз):
- premium_lapsed   — Премиум (платный или пробный) закончился 1 час – 7 дней назад: итоги и «продлить»;
- bonus_expiring   — бонусы сгорят в ближайшие 3 дня: напоминание, сколько и когда;
- limit_gift       — бесплатный упёрся в лимит, а до обновления ещё больше 2 дней: 2 конспекта (или скачивания)
                     в подарок на 3 дня; не чаще раза в 30 дней;
- onboard_1d       — запустил бота сутки назад и ничего не сделал: инструкция в три шага и пример;
- comeback_21      — бесплатный пропал на 3 недели и не вернулся после comeback_7: неделя Премиума в подарок
                     (один раз в жизни и только тем, у кого Премиума никогда не было);
- comeback_7       — бесплатный не заходил 7–20 дней: 2 конспекта в подарок на 7 дней и напоминание про /digest;
- regular_pitch    — бесплатный пользуется регулярно (6+ видео за 4 недели): его итоги и предложение Премиума;
- premium_idle     — платит за Премиум, но неделю не пользуется: подсказки, что ещё умеет бот.

Правила: не больше одного автосообщения человеку за 3 дня; только с 11 до 21 по времени бота; не пишем владельцу,
тем, кто заблокировал бота, и тем, кого не пускает закрытый режим; за раз — не больше MAX_PER_RUN сообщений.
Выключить всё: /set retention off. Отчёт: каждый понедельник в 10:00 и по команде /retention.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup
from sqlalchemy import exists, func, select

from app import limits, plans, runtime, texts
from app.config import Settings
from app.db.models import (BonusPack, BotMeta, Job, Payment, RetentionSend, Subscription, User, UserChannel,
                           UserProfile, UsageWindow, utcnow)

log = logging.getLogger(__name__)

MAX_PER_RUN = 150
COOLDOWN = timedelta(days=3)          # не чаще одного автосообщения за 3 дня
HOURS = range(11, 21)                 # когда можно писать (время бота)
REPORT_KEY = "retention:report:"      # + год-неделя: отчёт за эту неделю уже отправлен
ACTIVE_KINDS = ("youtube_summary", "deep_dive", "youtube_video", "transcript")


@dataclass(frozen=True)
class Scenario:
    key: str
    title: str
    who: str
    gift: str


SCENARIOS = [
    Scenario("premium_lapsed", "Премиум закончился", "Премиум истёк 1 ч – 7 дней назад", "—"),
    Scenario("bonus_expiring", "Бонусы скоро сгорят", "есть бонусы, сгорают в ближайшие 3 дня", "—"),
    Scenario("limit_gift", "Подарок при лимите", "бесплатный упёрся в лимит, до обновления > 2 дней",
             "2 конспекта или скачивания на 3 дня"),
    Scenario("onboard_1d", "Не попробовал", "запустил бота сутки назад и ничего не сделал", "—"),
    Scenario("comeback_21", "Пропал на 3 недели", "не вернулся после «Давно не виделись»", "неделя Премиума"),
    Scenario("comeback_7", "Давно не виделись", "бесплатный не заходил 7–20 дней", "2 конспекта на 7 дней"),
    Scenario("regular_pitch", "Постоянный бесплатный", "6+ видео за 4 недели, не платил", "—"),
    Scenario("premium_idle", "Премиум без дела", "платит, но неделю не пользуется", "—"),
]
BY_KEY = {sc.key: sc for sc in SCENARIOS}


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _done(uid_col, since=None, until=None):
    conds = [Job.user_id == uid_col, Job.status == "done", Job.kind.in_(ACTIVE_KINDS)]
    if since is not None:
        conds.append(Job.created_at >= since)
    if until is not None:
        conds.append(Job.created_at < until)
    return exists().where(*conds)


def _sent(uid_col, keys: tuple[str, ...], since=None):
    conds = [RetentionSend.user_id == uid_col, RetentionSend.scenario.in_(keys)]
    if since is not None:
        conds.append(RetentionSend.sent_at >= since)
    return exists().where(*conds)


def _active_sub(uid_col, now):
    return exists().where(Subscription.user_id == uid_col, Subscription.expires_at > now)


async def _ids(s, q, limit: int = 300) -> list[int]:
    return list((await s.execute(q.limit(limit))).scalars())


# ---------- кто подходит под сценарий ----------

async def candidates(s, key: str, now: datetime) -> list[int]:
    U = User.id
    if key == "premium_lapsed":
        q = (select(Subscription.user_id).where(Subscription.expires_at <= now - timedelta(hours=1),
                                                Subscription.expires_at > now - timedelta(days=7),
                                                Subscription.source != "grant",
                                                ~_sent(Subscription.user_id, (key,), now - timedelta(days=25))))
        return await _ids(s, q)
    if key == "bonus_expiring":
        q = (select(BonusPack.user_id).distinct()
             .where(BonusPack.expires_at > now, BonusPack.expires_at <= now + timedelta(days=3),
                    BonusPack.reminded_at.is_(None), BonusPack.created_at <= now - timedelta(days=1),
                    BonusPack.reason != "retention:limit_gift"))
        return await _ids(s, q)
    if key == "limit_gift":
        q = (select(UsageWindow.user_id).where(UsageWindow.notify.is_(True),
                                               UsageWindow.started_at <= now - timedelta(hours=6),
                                               UsageWindow.ends_at >= now + timedelta(days=2),
                                               ~_active_sub(UsageWindow.user_id, now),
                                               ~_sent(UsageWindow.user_id, (key,), now - timedelta(days=30))))
        return await _ids(s, q)
    if key == "onboard_1d":
        q = (select(UserProfile.user_id).where(UserProfile.started_at <= now - timedelta(hours=24),
                                               UserProfile.started_at > now - timedelta(hours=72),
                                               ~_done(UserProfile.user_id), ~_sent(UserProfile.user_id, (key,))))
        return await _ids(s, q)
    if key == "comeback_21":
        nudge = exists().where(RetentionSend.user_id == U, RetentionSend.scenario == "comeback_7",
                               RetentionSend.ok.is_(True), RetentionSend.sent_at <= now - timedelta(days=7))
        q = (select(U).where(_done(U, until=now - timedelta(days=21)), ~_done(U, since=now - timedelta(days=21)),
                             _done(U, since=now - timedelta(days=60)), nudge, ~_sent(U, (key,)),
                             ~exists().where(Subscription.user_id == U)))
        return await _ids(s, q)
    if key == "comeback_7":
        q = (select(U).where(_done(U, since=now - timedelta(days=21)), ~_done(U, since=now - timedelta(days=7)),
                             ~_active_sub(U, now), ~_sent(U, ("comeback_7", "comeback_21"), now - timedelta(days=30))))
        return await _ids(s, q)
    if key == "regular_pitch":
        recent = (select(Job.user_id).where(Job.status == "done", Job.kind.in_(ACTIVE_KINDS),
                                            Job.created_at >= now - timedelta(days=28))
                  .group_by(Job.user_id).having(func.count(func.distinct(func.substr(Job.target, 1, 11))) >= 6))
        q = (select(U).where(U.in_(recent), _done(U, since=now - timedelta(days=7)), ~_active_sub(U, now),
                             ~exists().where(Payment.user_id == U), ~_sent(U, (key,), now - timedelta(days=30))))
        return await _ids(s, q)
    if key == "premium_idle":
        q = (select(Subscription.user_id).where(Subscription.source == "stars",
                                                Subscription.expires_at > now + timedelta(days=3),
                                                ~_done(Subscription.user_id, since=now - timedelta(days=7)),
                                                Subscription.updated_at <= now - timedelta(days=7),
                                                ~_sent(Subscription.user_id, (key,), now - timedelta(days=14))))
        return await _ids(s, q)
    raise KeyError(key)


# ---------- что написать ----------

@dataclass
class Message:
    text: str
    markup: InlineKeyboardMarkup | None
    gift: str | None = None       # что подарили — для отчёта


def _prem_row(rt) -> list:
    return [B(text=f"⭐ Премиум — {rt.price_stars} ⭐/мес", callback_data="prem")]


async def _counts(s, uid: int, since: datetime) -> tuple[int, int]:
    """(конспектов, скачиваний) новых видео с момента since."""
    out = []
    for bucket in ("summary", "download"):
        q = select(func.count(func.distinct(func.substr(Job.target, 1, 11)))).where(
            Job.user_id == uid, Job.status == "done", Job.kind.in_(limits.BUCKETS[bucket]), Job.created_at >= since)
        out.append((await s.execute(q)).scalar_one())
    return out[0], out[1]


async def compose(s, settings: Settings, rt, uid: int, key: str, now: datetime, username: str = "") -> Message | None:
    """Текст сообщения и подарок. None — человек уже не подходит (например, бонусы успели потратить)."""
    tz = settings.default_tz
    if key == "premium_lapsed":
        sub = await s.get(Subscription, uid)
        if not sub or _aware(sub.expires_at) > now:
            return None
        trial = sub.source in ("campaign", "retention")
        n_s, n_d = await _counts(s, uid, now - timedelta(days=37 if not trial else 14))
        head = "⏳ <b>Пробный Премиум закончился.</b>" if trial else "⏳ <b>Ваш Премиум закончился.</b>"
        did = texts.amounts(n_s, n_d)
        text = head + (f" За это время: {did}." if did else "")
        free = texts.amounts(rt.free_summaries, rt.free_downloads)
        text += (f"\n\nТеперь снова бесплатный тариф: {free} {texts.every_days(rt.limit_days)}, видео до "
                 f"{texts.quality_label(rt.free_quality)}.\n\nВернуть Премиум — кнопкой ниже: {texts.price(rt)}.")
        return Message(text, InlineKeyboardMarkup(inline_keyboard=[_prem_row(rt)]))
    if key == "bonus_expiring":
        packs = [(p, left) for p, left in await limits.packs(s, uid) if left > 0 and p.expires_at
                 and _aware(p.expires_at) <= now + timedelta(days=3) and p.reminded_at is None]
        if not packs:
            return None
        for p, _ in packs:
            p.reminded_at = now
        n = {b: sum(left for p, left in packs if p.kind == b) for b in limits.BONUS_BUCKETS}
        soonest = min(_aware(p.expires_at) for p, _ in packs)
        text = (f"⏳ <b>Скоро сгорят ваши бонусы:</b> {texts.amounts(n['summary'], n['download'])} — "
                f"{texts.when(soonest, tz)}.\n\nОни тратятся, когда кончился обычный лимит. Пришлите ссылку "
                "на видео — лекцию, интервью, подкаст — и я сделаю конспект.")
        return Message(text, None)
    if key == "limit_gift":
        u = await limits.usage(s, settings, uid, rt)
        if u.plan.key != "free":
            return None
        bucket = next((b for b in limits.BONUS_BUCKETS
                       if u.limit(b) and u.left(b) == 0 and u.bonus_left(b) == 0), None)
        if not bucket:
            return None
        await limits.grant(s, uid, bucket, 2, f"retention:{key}", days=3)
        gift = (texts.n_summaries if bucket == "summary" else texts.n_downloads)(2)
        until = texts.when(now + timedelta(days=3), tz)
        text = (f"🎁 <b>Подарок: {gift} сверх лимита</b> — до {until}.\n\n"
                f"Лимит этой недели у вас кончился, а ждать до {texts.when(u.reset_at, tz)} не обязательно. "
                "Пришлите ссылку на видео.")
        rows = [_prem_row(rt)]
        return Message(text + f"\n\nА если нужно больше каждую неделю — Премиум: "
                       f"{texts.amounts(rt.premium_summaries, rt.premium_downloads)}.",
                       InlineKeyboardMarkup(inline_keyboard=rows), gift)
    if key == "onboard_1d":
        demo = bool(rt.demo_video_id)
        text = ("👋 <b>Как получить первый конспект — за минуту:</b>\n"
                "1. В YouTube под видео нажмите «Поделиться» → «Копировать ссылку».\n"
                "2. Вставьте ссылку сюда, в чат.\n"
                "3. Нажмите «📝 Конспект» — через 1–3 минуты придут главные идеи с таймкодами.\n\n"
                "Подойдёт любое видео с речью: лекция, интервью, подкаст, обзор.")
        rows = [[B(text="👀 Показать пример", callback_data="demo")]] if demo else []
        return Message(text, InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
    if key == "comeback_21":
        if await s.get(Subscription, uid):
            return None
        sub = await plans.grant(s, uid, 7, source="retention")
        text = (f"⭐ <b>Неделя Премиума в подарок</b> — уже включена, до {texts.when(sub.expires_at, tz)}.\n\n"
                f"{texts.amounts(rt.premium_summaries, rt.premium_downloads)} в неделю, видео в полном качестве, "
                "тексты видео с запасом. Платить ничего не нужно — потом бот сам вернётся на бесплатный тариф.\n\n"
                "Пришлите ссылку на видео, которое давно хотели посмотреть, — сделаю конспект.")
        return Message(text, None, "Премиум 7 дней")
    if key == "comeback_7":
        await limits.grant(s, uid, "summary", 2, f"retention:{key}", days=7)
        follows = (await s.execute(select(func.count()).select_from(UserChannel)
                                   .where(UserChannel.user_id == uid))).scalar_one()
        text = (f"👋 <b>Давно не виделись!</b> Вот {texts.n_summaries(2)} в подарок сверх лимита — "
                f"до {texts.when(now + timedelta(days=7), tz)}.\n\n")
        text += ("Что нового вышло на ваших каналах и что в этих видео — покажет /digest."
                 if follows else "Пришлите ссылку на любое видео — лекцию, интервью, подкаст, и я сделаю конспект.")
        return Message(text, None, "2 конспекта на 7 дней")
    if key == "regular_pitch":
        n_s, n_d = await _counts(s, uid, now - timedelta(days=28))
        did = texts.amounts(n_s, n_d) or texts.n_videos(n_s + n_d)
        text = (f"📊 <b>За 4 недели вы сделали {did}.</b> Похоже, бот вам пригодился 🙂\n\n"
                f"Если бесплатного лимита не хватает — в Премиуме "
                f"{texts.amounts(rt.premium_summaries, rt.premium_downloads)} в неделю, видео в полном качестве и "
                f"тексты видео с запасом. {texts.price(rt)}, отключить можно в любой момент.")
        rows = [_prem_row(rt)]
        from app import referrals
        if referrals.enabled(rt):
            rows.append([B(text="🎁 Или бонусы за друга", callback_data="inv")])
        return Message(text, InlineKeyboardMarkup(inline_keyboard=rows))
    if key == "premium_idle":
        text = ("⭐ <b>Пока Премиум активен, попробуйте:</b>\n"
                "• /channels — пришлите ссылку на канал, и раз в день будет сводка: что вышло и что в этих видео;\n"
                "• «🔍 Подробнее о части» под конспектом — разбор любого фрагмента;\n"
                f"• в любом чате: напишите @{username or 'имя_бота'} и ссылку — конспект или видео прямо в переписку;\n"
                "• до 10 ссылок одним сообщением.")
        return Message(text, None)
    raise KeyError(key)


# ---------- запуск ----------

async def _allowed(s, settings: Settings, rt, uid: int, now: datetime) -> bool:
    if uid in settings.owner_ids:
        return False
    user = await s.get(User, uid)
    if user is None or user.is_blocked:
        return False
    recent = (await s.execute(select(RetentionSend.id).where(
        RetentionSend.user_id == uid, RetentionSend.sent_at > now - COOLDOWN).limit(1))).first()
    if recent:
        return False
    if rt.access_mode == "allowlist" and not await runtime.is_allowed(s, settings, uid):
        return False
    return True


async def run(bot, sessionmaker, settings: Settings, now: datetime | None = None) -> dict[str, int]:
    """Один проход: найти, кому пора написать, и написать. Возвращает {сценарий: сколько отправлено}."""
    now = now or utcnow()
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
    if rt.retention != "on" or now.astimezone(ZoneInfo(settings.default_tz)).hour not in HOURS:
        return {}
    from app import referrals
    username, _ = await referrals.bot_identity(bot)
    sent: dict[str, int] = {}
    done: set[int] = set()
    for sc in SCENARIOS:
        async with sessionmaker() as s:
            ids = [uid for uid in await candidates(s, sc.key, now) if uid not in done]
        for uid in ids:
            if sum(sent.values()) >= MAX_PER_RUN:
                return sent
            async with sessionmaker() as s:
                if not await _allowed(s, settings, rt, uid, now):
                    continue
                msg = await compose(s, settings, rt, uid, sc.key, now, username)
                if msg is None:
                    await s.rollback()
                    continue
                rec = RetentionSend(user_id=uid, scenario=sc.key, sent_at=now, gift=msg.gift, ok=True)
                s.add(rec)
                try:
                    await bot.send_message(uid, msg.text, reply_markup=msg.markup, disable_web_page_preview=True)
                except TelegramForbiddenError:
                    rec.ok = False
                    (await s.get(User, uid)).is_blocked = True
                except TelegramAPIError as e:
                    log.warning("retention %s to %s failed: %s", sc.key, uid, e)
                    await s.rollback()   # подарок не выдаём, попробуем в следующий раз
                    continue
                await s.commit()
            done.add(uid)
            if rec.ok:
                sent[sc.key] = sent.get(sc.key, 0) + 1
    return sent


# ---------- отчёт ----------

async def report(s, now: datetime | None = None, days: int = 7) -> str:
    """Отчёт по автосообщениям за последние days дней: отправлено → вернулись → оплатили, подарки."""
    now = now or utcnow()
    since = now - timedelta(days=days)
    sends = (await s.execute(select(RetentionSend.user_id, RetentionSend.scenario, RetentionSend.sent_at,
                                    RetentionSend.ok).where(RetentionSend.sent_at >= since))).all()
    uids = list({uid for uid, *_ in sends})
    acts: dict[int, list[datetime]] = {}
    pays: dict[int, list[datetime]] = {}
    for i in range(0, len(uids), 500):   # вернулся ли и заплатил ли — по задачам и платежам после сообщения
        chunk = uids[i:i + 500]
        for uid, at in (await s.execute(select(Job.user_id, Job.created_at).where(
                Job.user_id.in_(chunk), Job.status == "done", Job.kind.in_(ACTIVE_KINDS), Job.created_at > since))):
            acts.setdefault(uid, []).append(_aware(at))
        for uid, at in (await s.execute(select(Payment.user_id, Payment.created_at).where(
                Payment.user_id.in_(chunk), Payment.refunded.is_(False), Payment.created_at > since))):
            pays.setdefault(uid, []).append(_aware(at))

    def after(times: list[datetime], start: datetime, days_: int) -> bool:
        return any(start < t <= start + timedelta(days=days_) for t in times)

    rows: dict[str, list[int]] = {}
    for uid, key, at, ok in sends:
        row = rows.setdefault(key, [0, 0, 0, 0])
        row[0] += 1
        if ok:
            at = _aware(at)
            row[1] += 1
            row[2] += after(acts.get(uid, []), at, 7)
            row[3] += after(pays.get(uid, []), at, 14)
    lines = [f"📈 <b>Автосообщения за {texts.period(days)}</b> (отправлено → вернулись за 7 дней → оплатили за 14)"]
    for sc in SCENARIOS:
        n, ok, r, p = rows.get(sc.key, (0, 0, 0, 0))
        if not n:
            continue
        pct = f" ({round(100 * r / ok)}%)" if ok else ""
        lines.append(f"• {sc.title}: {ok} → {r}{pct} → {p}" + (f" · не доставлено {n - ok}" if n > ok else ""))
    if len(lines) == 1:
        lines.append("• за эти дни бот никому не писал сам")
    granted = (await s.execute(select(BonusPack.kind, func.coalesce(func.sum(BonusPack.amount), 0))
                               .where(BonusPack.reason.like("retention:%"), BonusPack.created_at >= since)
                               .group_by(BonusPack.kind))).all()
    gifts = dict(granted)
    trials = (await s.execute(select(func.count()).select_from(RetentionSend).where(
        RetentionSend.scenario == "comeback_21", RetentionSend.ok.is_(True), RetentionSend.sent_at >= since))).scalar_one()
    gift_line = texts.amounts(gifts.get("summary", 0), gifts.get("download", 0))
    if trials:
        gift_line = (gift_line + ", " if gift_line else "") + f"недель Премиума: {trials}"
    lines.append(f"🎁 Подарено: {gift_line or 'ничего'}")

    week_ago, two_weeks = now - timedelta(days=7), now - timedelta(days=14)
    act = (select(func.count(func.distinct(Job.user_id))).where(Job.status == "done", Job.kind.in_(ACTIVE_KINDS)))
    this_w = (await s.execute(act.where(Job.created_at >= week_ago))).scalar_one()
    prev_w = (await s.execute(act.where(Job.created_at >= two_weeks, Job.created_at < week_ago))).scalar_one()
    new = (await s.execute(select(func.count()).select_from(UserProfile)
                           .where(UserProfile.started_at >= week_ago))).scalar_one()
    blocked = (await s.execute(select(func.count()).select_from(User).where(User.is_blocked.is_(True)))).scalar_one()
    paying = (await s.execute(select(func.count()).select_from(Subscription).where(
        Subscription.source == "stars", Subscription.expires_at > now))).scalar_one()
    lines += ["", f"👥 Пользовались ботом за неделю: {this_w} (неделей раньше: {prev_w}) · новых: {new}",
              f"⭐ Платят сейчас: {paying} · заблокировали бота: {blocked}"]
    return "\n".join(lines)


def scenarios_text(rt) -> str:
    state = "включены" if rt.retention == "on" else "выключены (/set retention on)"
    lines = [f"🤖 <b>Сценарии</b> — {state}; не чаще раза в 3 дня, с 11 до 21:"]
    for sc in SCENARIOS:
        lines.append(f"• <b>{sc.title}</b> — {sc.who}" + (f"; подарок: {sc.gift}" if sc.gift != "—" else ""))
    return "\n".join(lines)


async def weekly(bot, sessionmaker, settings: Settings, now: datetime | None = None) -> bool:
    """По понедельникам в 10 утра (время бота) — отчёт владельцам. True — отправлен сейчас."""
    now = now or utcnow()
    local = now.astimezone(ZoneInfo(settings.default_tz))
    if local.weekday() != 0 or local.hour < 10:
        return False
    year, week, _ = local.isocalendar()
    key = f"{REPORT_KEY}{year}-{week:02d}"
    async with sessionmaker() as s:
        if await s.get(BotMeta, key):
            return False
        s.add(BotMeta(key=key, value=now.isoformat()))
        text = await report(s, now)
        await s.commit()
    for uid in settings.owner_ids:
        try:
            await bot.send_message(uid, text + "\n\nСценарии и подробности — /retention", disable_notification=True)
        except TelegramAPIError as e:
            log.warning("retention report to %s failed: %s", uid, e)
    return True


async def tick(ctx) -> None:
    """Раз в час из воркера: автосообщения и (по понедельникам) отчёт."""
    bot, sm, settings = ctx["bot"], ctx["sessionmaker"], ctx["settings"]
    try:
        sent = await run(bot, sm, settings)
        if sent:
            log.info("retention sent: %s", sent)
    finally:
        await weekly(bot, sm, settings)


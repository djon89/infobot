"""/stats для владельца: что делает бот и не начал ли YouTube блокировать сервер."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, select

from app.db.models import (BonusPack, BonusSpend, Channel, DownloadLog, Job, Payment, Referral, Subscription, User,
                            UserChannel, UserProfile)
from app.services.downloader import human_size


async def build_stats(s) -> str:
    now = datetime.now(timezone.utc)
    periods = [("24 ч", now - timedelta(days=1)), ("7 дн", now - timedelta(days=7)), ("30 дн", now - timedelta(days=30))]
    lines = ["📈 <b>Статистика бота</b>", ""]

    def jobs_q(kind, since):
        return select(
            func.count().filter(Job.status == "done"),
            func.count().filter(Job.status == "failed"),
            func.count().filter(Job.error.ilike("%Blocked%") | Job.error.ilike("%заблокировал%")),
        ).where(Job.kind == kind, Job.created_at >= since)

    def dl_q(since):
        return select(
            func.count().filter(DownloadLog.ok & ~DownloadLog.cached),
            func.coalesce(func.sum(case((DownloadLog.ok & ~DownloadLog.cached, DownloadLog.bytes), else_=0)), 0),
            func.count().filter(DownloadLog.cached),
            func.count().filter(DownloadLog.via_proxy),
            func.count().filter(DownloadLog.direct_blocked),
            func.count().filter(~DownloadLog.ok),
            func.coalesce(func.sum(case((DownloadLog.via_proxy, DownloadLog.bytes), else_=0)), 0),
        ).where(DownloadLog.created_at >= since)

    for label, since in periods:
        sd, sf, sb = (await s.execute(jobs_q("youtube_summary", since))).one()
        dd, _, _ = (await s.execute(jobs_q("deep_dive", since))).one()
        n, size, cached, proxy, blocked, failed, proxy_bytes = (await s.execute(dl_q(since))).one()
        lines.append(f"<b>За {label}</b>")
        lines.append(f"📝 Конспекты: {sd}" + (f" (ошибок {sf}" + (f", блокировок YouTube {sb}" if sb else "") + ")" if sf else ""))
        if dd:
            lines.append(f"🔍 Разборы частей: {dd}")
        lines.append(f"⬇️ Скачано: {n} · {human_size(int(size)) if size else '0 МБ'}"
                     f" (трафик сервера ≈ {human_size(int(size) * 2) if size else '0 МБ'}: туда и обратно)")
        if cached:
            lines.append(f"♻️ Без скачивания, из кэша Telegram: {cached}")
        if proxy:
            lines.append(f"🛡 Через прокси: {proxy} · {human_size(int(proxy_bytes))}")
        if blocked:
            lines.append(f"🚫 YouTube отказал серверу напрямую: {blocked} раз")
        if failed:
            lines.append(f"❌ Неудачных скачиваний: {failed}")
        lines.append("")

    users = (await s.execute(select(func.count()).select_from(User))).scalar_one()
    active = (await s.execute(select(func.count(func.distinct(Job.user_id)))
                              .where(Job.created_at >= now - timedelta(days=7)))).scalar_one()
    chans = (await s.execute(select(func.count(func.distinct(UserChannel.channel_id))))).scalar_one()
    broken = (await s.execute(select(func.count()).select_from(Channel)
                              .where(Channel.last_error.is_not(None)))).scalar_one()
    lines.append(f"👥 Пользователей: {users}, активных за неделю: {active}")
    lines.append(f"📺 Каналов под наблюдением: {chans}" + (f" (с ошибкой ленты: {broken})" if broken else ""))
    lines += await _money(s, now)
    lines += await _sources(s)
    lines += await _referrals(s)

    last_block = (await s.execute(select(func.max(DownloadLog.created_at)).where(DownloadLog.direct_blocked))).scalar_one()
    lines.append("")
    if last_block:
        lb = last_block if last_block.tzinfo else last_block.replace(tzinfo=timezone.utc)
        lines.append(f"⚠️ Последняя блокировка YouTube: {(now - lb).days} дн назад. "
                     "Если блокировки участятся — пора подключать прокси для скачивания.")
    else:
        lines.append("✅ YouTube ни разу не блокировал скачивание с сервера.")
    return "\n".join(lines)




async def _money(s, now) -> list[str]:
    premium = (await s.execute(select(func.count()).select_from(Subscription)
                               .where(Subscription.expires_at > now))).scalar_one()
    auto = (await s.execute(select(func.count()).select_from(Subscription)
                            .where(Subscription.expires_at > now, Subscription.auto_renew))).scalar_one()
    stars, pays = (await s.execute(
        select(func.coalesce(func.sum(Payment.amount), 0), func.count())
        .where(Payment.created_at >= now - timedelta(days=30), Payment.currency == "XTR", Payment.refunded.is_(False)))).one()
    rub, cards = (await s.execute(
        select(func.coalesce(func.sum(Payment.amount), 0), func.count())
        .where(Payment.created_at >= now - timedelta(days=30), Payment.currency == "RUB", Payment.refunded.is_(False)))).one()
    out = ["", f"⭐ Премиум сейчас: {premium}" + (f" (с автопродлением: {auto})" if premium else "")]
    if pays:
        out.append(f"💰 Оплат за 30 дн: {pays} на {int(stars)} ⭐")
    if cards:
        out.append(f"💳 Оплат картой за 30 дн: {cards} на {int(rub)} ₽")
    return out


async def bonus_totals(s, reasons: tuple[str, ...] | None = None, campaign_id: int | None = None) -> tuple[int, int]:
    """(сколько бонусов начислено, сколько потрачено) — по причинам начисления или по рекламной ссылке."""
    conds = []
    if reasons:
        conds.append(BonusPack.reason.in_(reasons))
    if campaign_id is not None:
        conds.append(BonusPack.campaign_id == campaign_id)
    granted = (await s.execute(select(func.coalesce(func.sum(BonusPack.amount), 0)).where(*conds))).scalar_one()
    spent = (await s.execute(select(func.count()).select_from(BonusSpend)
                             .join(BonusPack, BonusPack.id == BonusSpend.pack_id)
                             .join(Job, Job.id == BonusSpend.job_id)
                             .where(Job.status == "done", *conds))).scalar_one()
    return int(granted), int(spent)


async def _referrals(s) -> list[str]:
    """«Приведи друга»: сколько пришло по приглашениям, сколько начали пользоваться, сколько бонусов роздано."""
    invited, active, rewarded = (await s.execute(select(
        func.count(), func.count(Referral.activated_at), func.count().filter(Referral.rewarded)))).one()
    if not invited:
        return []
    granted, spent = await bonus_totals(s, ("ref_invite", "ref_friend"))
    top = (await s.execute(select(Referral.inviter_id, User.username, func.count(Referral.activated_at))
                           .outerjoin(User, User.id == Referral.inviter_id)
                           .group_by(Referral.inviter_id, User.username)
                           .order_by(func.count(Referral.activated_at).desc()).limit(3))).all()
    out = ["", "<b>Приведи друга</b>",
           f"👋 Пришли по приглашениям: {invited}, начали пользоваться: {active}, бонус выдан: {rewarded}",
           f"🎁 Бонусов за приглашения начислено: {granted}, потрачено: {spent}"]
    leaders = [f"@{name}" if name else str(uid) for uid, name, n in top if n]
    if leaders:
        out.append("🏆 Больше всех привели: " + ", ".join(leaders))
    return out


async def _sources(s) -> list[str]:
    """Воронка по источникам (метка из ссылки t.me/бот?start=метка): пришли → сделали конспект → оплатили."""
    activated = (select(Job.user_id).where(Job.kind == "youtube_summary", Job.status == "done").distinct()).subquery()
    paid = select(Payment.user_id).where(Payment.refunded.is_(False)).distinct().subquery()
    src = func.coalesce(UserProfile.source, "—")
    q = (select(src, func.count(UserProfile.user_id), func.count(activated.c.user_id), func.count(paid.c.user_id))
         .outerjoin(activated, activated.c.user_id == UserProfile.user_id)
         .outerjoin(paid, paid.c.user_id == UserProfile.user_id)
         .group_by(src).order_by(func.count(UserProfile.user_id).desc()).limit(15))
    rows = (await s.execute(q)).all()
    if not rows:
        return []
    out = ["", "<b>Источники</b> (пришли → сделали конспект → оплатили)"]
    for name, n, act, pd in rows:
        label = "без метки" if name == "—" else name
        out.append(f"• {label}: {n} → {act} → {pd}")
    out.append("Ссылка с меткой: t.me/ИМЯ_БОТА?start=метка")
    return out

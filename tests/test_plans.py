from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError

from app import limits, plans, runtime, texts
from app.config import Settings
from app.db import repo
from app.db.models import BotMeta, UsageWindow, utcnow
from app.worker import subs_tasks as st
from tests.helpers import buttons, make_db

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=3, free_downloads=1,
              premium_summaries=10, premium_downloads=5)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


def test_plural():
    assert texts.n_summaries(1) == "1 конспект" and texts.n_summaries(3) == "3 конспекта"
    assert texts.n_summaries(11) == "11 конспектов" and texts.n_summaries(21) == "21 конспект"
    assert texts.n_days(3) == "3 дня" and texts.n_downloads(5) == "5 скачиваний"


async def test_runtime_defaults_set_and_validation(sm):
    async with sm() as s:
        rt = await runtime.load(s, ST)
        assert (rt.free_summaries, rt.window_days, rt.access_mode, rt.demo_video_id) == (3, 3, "public", "")
        assert await runtime.set_value(s, "free_summaries", "7") == 7
        assert await runtime.set_value(s, "demo_video_id", "https://youtu.be/dQw4w9WgXcQ?t=5") == "dQw4w9WgXcQ"
        for key, bad in (("free_summaries", "много"), ("free_quality", "4k"), ("window_days", "0"),
                         ("price_stars", "99999"), ("nope", "1"), ("demo_video_id", "не ссылка")):
            with pytest.raises(ValueError):
                await runtime.set_value(s, key, bad)
        s.add(BotMeta(key="cfg:premium_downloads", value="мусор"))  # испорченное значение не роняет бота
        await s.commit()
        rt = await runtime.load(s, ST)
        assert rt.free_summaries == 7 and rt.premium_downloads == 5 and rt.demo_video_id == "dQw4w9WgXcQ"


async def test_plan_resolution_grant_expiry_and_simulation(sm):
    async with sm() as s:
        assert (await plans.plan_for(s, ST, 1)).key == "owner"
        free = await plans.plan_for(s, ST, 2)
        assert (free.key, free.summaries, free.max_quality, free.channels) == ("free", 3, "360", 5)
        sub = await plans.grant(s, 2, 30)
        prem = await plans.plan_for(s, ST, 2)
        assert (prem.key, prem.summaries, prem.max_quality) == ("premium", 10, None)
        again = await plans.grant(s, 2, 30)                      # продление складывается
        assert timedelta(days=59) < again.expires_at - utcnow() < timedelta(days=61)
        sub.expires_at = utcnow() - timedelta(minutes=1)         # истёк → снова бесплатный
        await s.flush()
        assert (await plans.plan_for(s, ST, 2)).key == "free"
        assert await plans.revoke(s, 3) is False
        await plans.simulate(s, 1, "free")                       # владелец примеряет тариф
        assert (await plans.plan_for(s, ST, 1)).key == "free"
        await plans.grant(s, 1, 30, source="stars")              # …и оплатил на себе — становится Премиумом, как все
        assert (await plans.plan_for(s, ST, 1)).key == "premium"
        await plans.revoke(s, 1)
        assert (await plans.plan_for(s, ST, 1)).key == "free"
        await plans.simulate(s, 1, None)
        assert (await plans.plan_for(s, ST, 1)).key == "owner"


def test_quality_cap():
    free = plans.Plan("free", "Бесплатный", 3, 1, "360", 5)
    assert plans.quality_allowed(free, "360") and plans.quality_allowed(free, "audio")
    assert not plans.quality_allowed(free, "720") and not plans.quality_allowed(free, "best")
    assert plans.cap_quality(free, "1080") == "360" and plans.cap_quality(free, "audio") == "audio"
    prem = plans.Plan("premium", "Премиум", 10, 5, None, 100)
    assert plans.cap_quality(prem, "best") == "best"


async def _spend(s, uid, n, kind="youtube_summary", bucket="summary"):
    assert await limits.reserve(s, ST, uid, bucket, n) is None
    for _ in range(n):
        await repo.create_job(s, uid, "x", kind=kind)


async def test_window_opens_counts_and_denies(sm):
    async with sm() as s:
        assert await limits.available(s, ST, 2, "summary") == 3
        assert await s.get(UsageWindow, 2) is None                # до первого запроса окна нет
        await _spend(s, 2, 2)
        win = await s.get(UsageWindow, 2)
        assert win and not win.notify and await limits.available(s, ST, 2, "summary") == 1
        await _spend(s, 2, 1, kind="deep_dive")                   # разборы — та же корзина
        assert win.notify                                         # лимит выбран — предупредим об обновлении
        d = await limits.reserve(s, ST, 2, "summary")
        assert d and (d.limit, d.used, d.plan.key, d.window_days) == (3, 3, "free", 3) and d.reset_at
        rt = await runtime.load(s, ST)
        text = texts.limit_denied(d, rt, "Europe/Moscow")
        assert "3 из 3" in text and "я напишу" in text and "Премиум" in text and "МСК" in text
        assert "Бесплатные конспекты на 3 дня закончились" in text and "20 конспектов и 10 скачиваний" not in text
        assert await limits.reserve(s, ST, 2, "download") is None  # скачивания — отдельная корзина
        failed = await repo.create_job(s, 2, "x", kind="youtube_video")
        failed.status = "failed"                                   # неудачные не считаются
        await s.flush()
        assert await limits.available(s, ST, 2, "download") == 1
        assert await limits.reserve(s, ST, 1, "summary", 500) is None  # владелец без лимитов
        assert await s.get(UsageWindow, 1) is None


async def test_premium_limits_and_window_expiry(sm):
    async with sm() as s:
        await _spend(s, 2, 3)
        assert await limits.reserve(s, ST, 2, "summary")
        await plans.grant(s, 2, 30)                                # купил Премиум — лимит вырос сразу
        assert await limits.available(s, ST, 2, "summary") == 7
        win = await s.get(UsageWindow, 2)
        win.started_at, win.ends_at = utcnow() - timedelta(days=4), utcnow() - timedelta(days=1)
        await s.flush()
        u = await limits.usage(s, ST, 2)                           # окно истекло — всё с нуля
        assert u.used == {"summary": 0, "download": 0} and u.reset_at is None
        assert await limits.reserve(s, ST, 2, "summary") is None
        win = await s.get(UsageWindow, 2)
        assert not win.notify and win.ends_at > utcnow() + timedelta(days=2)


async def test_zero_limit_text(sm):
    st0 = Settings(bot_token="1:x", free_downloads=0)
    async with sm() as s:
        d = await limits.reserve(s, st0, 2, "download")
        assert d and d.reset_at is None
        assert "недоступно" in texts.limit_denied(d, await runtime.load(s, st0), "Europe/Moscow")


async def test_notify_limit_resets(sm):
    async with sm() as s:
        for uid, notify, ended in ((2, True, True), (3, False, True), (1, True, False)):
            start = utcnow() - timedelta(days=4 if ended else 1)
            s.add(UsageWindow(user_id=uid, started_at=start, ends_at=start + timedelta(days=3), notify=notify))
        await s.commit()
    bot = AsyncMock()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST}
    await st.notify_limit_resets(ctx)
    assert bot.send_message.await_count == 1                       # только тому, кто упирался в лимит
    a = bot.send_message.await_args
    assert a.args[0] == 2 and "Лимиты обновились" in a.args[1] and "3 конспекта и 1 скачивание" in a.args[1]
    assert "reply_markup" not in a.kwargs and "/digest" in a.args[1]   # зовём обратно, а не продаём
    async with sm() as s:
        assert await s.get(UsageWindow, 2) is None and await s.get(UsageWindow, 3) is None
        assert await s.get(UsageWindow, 1) is not None             # ещё не закончилось — не трогаем
    await st.notify_limit_resets(ctx)
    assert bot.send_message.await_count == 1                       # повторно не шлём


async def test_notify_survives_blocked_user(sm):
    async with sm() as s:
        start = utcnow() - timedelta(days=4)
        s.add(UsageWindow(user_id=2, started_at=start, ends_at=start + timedelta(days=3), notify=True))
        await s.commit()
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramForbiddenError(method=AsyncMock(), message="blocked")
    await st.notify_limit_resets({"bot": bot, "sessionmaker": sm, "settings": ST})
    async with sm() as s:
        assert await s.get(UsageWindow, 2) is None


async def test_channel_slots(sm):
    from app.db import subs_repo as sr
    async with sm() as s:
        free = await plans.plan_for(s, Settings(bot_token="1:x", free_channels=2), 2)
        assert await plans.channel_slots(s, free, 2) == 2
        for i in range(2):
            await sr.follow(s, 2, f"UC{i:022d}", f"К{i}")
        assert await plans.channel_slots(s, free, 2) == 0
        assert await plans.channel_slots(s, await plans.plan_for(s, ST, 1), 1) is None


async def test_stale_queued_jobs_do_not_hold_quota(sm):
    """Задача, которая зависла «в очереди» (перезапуск, сбой), через пару часов перестаёт занимать лимит."""
    async with sm() as s:
        await _spend(s, 2, 3)
        assert await limits.available(s, ST, 2, "summary") == 0
        jobs = list((await s.execute(__import__("sqlalchemy").select(limits.Job).where(limits.Job.user_id == 2))).scalars())
        (await s.get(UsageWindow, 2)).started_at = utcnow() - timedelta(hours=5)   # окно открыто 5 часов назад
        jobs[0].status = "done"                                    # сделанная — считается всегда
        jobs[1].created_at = utcnow() - timedelta(hours=1)         # свежая в очереди — считается
        jobs[2].created_at = utcnow() - timedelta(hours=3)         # давно в очереди — уже не выполнится
        await s.flush()
        assert await limits.available(s, ST, 2, "summary") == 1


async def test_reserve_up_to_takes_what_fits(sm):
    async with sm() as s:
        granted, d = await limits.reserve_up_to(s, ST, 2, "summary", 5)
        assert (granted, d) == (3, None) and (await s.get(UsageWindow, 2)).notify
        for _ in range(3):
            await repo.create_job(s, 2, "x")
        granted, d = await limits.reserve_up_to(s, ST, 2, "summary", 2)
        assert granted == 0 and d and d.used == 3
        assert (await limits.reserve_up_to(s, ST, 1, "summary", 50)) == (50, None)   # владелец


async def test_denial_mentions_recently_ended_premium(sm):
    async with sm() as s:
        sub = await plans.grant(s, 2, 30)
        sub.expires_at = utcnow() - timedelta(days=1)
        await _spend(s, 2, 3)
        d = await limits.reserve(s, ST, 2, "summary")
        assert d.premium_ended_at and "Ваш Премиум закончился" in texts.limit_denied(d, await runtime.load(s, ST), "Europe/Moscow")
        sub.expires_at = utcnow() - timedelta(days=60)             # давно — уже не напоминаем
        assert (await limits.reserve(s, ST, 2, "summary")).premium_ended_at is None


def test_texts_grammar_for_any_numbers():
    from types import SimpleNamespace as NS
    rt = NS(free_summaries=1, free_downloads=0, window_days=1, premium_summaries=21, premium_downloads=5,
            premium_channels=1, price_stars=150, price_rub=290, stars_help="", free_quality="360", free_channels=1,
            ref_bonus_summaries=1, ref_bonus_downloads=0, ref_friend_summaries=2, ref_friend_downloads=1)
    assert "1 конспект каждый день" in texts.welcome(rt, True)
    assert "Подарок от друга:</b> ещё 2 конспекта и 1 скачивание" in texts.welcome(rt, True, gift=True)
    assert "вам 1 конспект." in texts.invite_offer(rt)
    assert texts.every_days(3) == "каждые 3 дня" and texts.every_days(5) == "каждые 5 дней"
    assert texts.allowance(1, 0) == "1 конспект" and texts.allowance(21, 5) == "21 конспект и 5 скачиваний"
    free = plans.Plan("free", "Бесплатный", 1, 0, "360", 1)
    assert "Каналов в сводке на тарифе «Бесплатный»: 1" in texts.channels_full(free, rt)
    assert "Снова доступно: 1 конспект на 1 день" in texts.limits_refreshed(free, rt)

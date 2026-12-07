from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError

from app import limits, plans, runtime, texts
from app.config import Settings
from app.db import repo
from app.db.models import BotMeta, UsageWindow, utcnow
from app.worker import subs_tasks as st
from tests.helpers import make_db

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=3, free_transcripts=10,
              premium_summaries=10, premium_downloads=30)
A, B, C, D, E = (f"video{i:06d}" for i in range(5))   # 11 символов, как id на YouTube


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


def test_plural():
    assert texts.n_videos(1) == "1 видео" and texts.n_videos(21) == "21 видео"        # «видео» не склоняется
    assert texts.n_days(3) == "3 дня" and texts.n_days(11) == "11 дней"
    assert texts.n_summaries(1) == "1 конспект" and texts.n_summaries(3) == "3 конспекта"
    assert texts.n_downloads(5) == "5 скачиваний" and texts.n_downloads(22) == "22 скачивания"
    assert texts.amounts(21, 2) == "21 конспект и 2 скачивания" and texts.amounts(0, 1) == "1 скачивание"
    assert texts.amounts(0, 0) == ""
    assert texts.period(7) == "неделю" and texts.period(14) == "2 недели" and texts.period(3) == "3 дня"
    assert texts.every_days(7) == "каждую неделю" and texts.every_days(1) == "каждый день"

async def test_runtime_defaults_set_and_validation(sm):
    async with sm() as s:
        rt = await runtime.load(s, ST)
        assert (rt.free_summaries, rt.free_downloads, rt.free_transcripts, rt.limit_days) == (2, 3, 10, 7)
        assert (rt.access_mode, rt.demo_video_id, rt.bonus_days) == ("public", "", 30)
        assert await runtime.set_value(s, "free_summaries", "7") == 7
        assert await runtime.set_value(s, "demo_video_id", "https://youtu.be/dQw4w9WgXcQ?t=5") == "dQw4w9WgXcQ"
        for key, bad in (("free_summaries", "много"), ("free_quality", "4k"), ("limit_days", "0"),
                         ("price_stars", "99999"), ("nope", "1"), ("demo_video_id", "не ссылка"),
                         ("free_videos", "3")):                    # старой настройки больше нет
            with pytest.raises(ValueError):
                await runtime.set_value(s, key, bad)
        s.add(BotMeta(key="cfg:premium_summaries", value="мусор"))   # испорченное значение не роняет бота
        await s.commit()
        rt = await runtime.load(s, ST)
        assert rt.free_summaries == 7 and rt.premium_summaries == 10 and rt.demo_video_id == "dQw4w9WgXcQ"

async def test_plan_resolution_grant_expiry_and_simulation(sm):
    async with sm() as s:
        assert (await plans.plan_for(s, ST, 1)).key == "owner"
        free = await plans.plan_for(s, ST, 2)
        assert (free.key, free.summaries, free.downloads, free.transcripts, free.max_quality, free.channels) == \
            ("free", 2, 3, 10, "360", 5)
        sub = await plans.grant(s, 2, 30)
        prem = await plans.plan_for(s, ST, 2)
        assert (prem.key, prem.summaries, prem.downloads, prem.max_quality) == ("premium", 10, 30, None)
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
    free = plans.Plan("free", "Бесплатный", 2, 3, 10, "360", 5)
    assert plans.quality_allowed(free, "360") and plans.quality_allowed(free, "audio")
    assert not plans.quality_allowed(free, "720") and not plans.quality_allowed(free, "best")
    assert plans.cap_quality(free, "1080") == "360" and plans.cap_quality(free, "audio") == "audio"
    prem = plans.Plan("premium", "Премиум", 10, 30, 50, None, 100)
    assert plans.cap_quality(prem, "best") == "best"


async def _spend(s, uid, vids, kind="youtube_summary", st=ST):
    for vid in vids:
        assert await limits.reserve(s, st, uid, limits.bucket_of(kind), vid) is None
        await repo.create_job(s, uid, vid if kind != "youtube_video" else f"{vid}:720:orig", kind=kind)

async def _left(s, uid, bucket, st=ST):
    return await limits.available(s, st, uid, bucket)

async def test_window_opens_counts_and_denies(sm):
    async with sm() as s:
        assert [await _left(s, 2, b) for b in ("summary", "download", "transcript")] == [2, 3, 10]
        assert await s.get(UsageWindow, 2) is None                # до первого запроса окна нет
        await _spend(s, 2, [A])
        await _spend(s, 2, [B], kind="youtube_video")
        win = await s.get(UsageWindow, 2)
        assert win and not win.notify
        assert (await _left(s, 2, "summary"), await _left(s, 2, "download")) == (1, 2)   # счётчики раздельные
        for kind in ("youtube_summary", "deep_dive"):               # повтор и разбор части того же видео — бесплатно
            await _spend(s, 2, [A], kind=kind)
        assert await _left(s, 2, "summary") == 1
        await _spend(s, 2, [A], kind="transcript")                  # текст видео — свой счётчик
        await _spend(s, 2, [A], kind="youtube_video")               # и скачивание тоже
        assert (await _left(s, 2, "transcript"), await _left(s, 2, "download")) == (9, 1)
        await _spend(s, 2, [C])
        assert win.notify                                         # конспекты выбраны — предупредим об обновлении
        d = await limits.reserve(s, ST, 2, "summary", D)
        assert d and (d.bucket, d.limit, d.used, d.plan.key, d.window_days) == ("summary", 2, 2, "free", 7)
        assert d.reset_at
        rt = await runtime.load(s, ST)
        text = texts.limit_denied(d, rt, "Europe/Moscow")
        assert "Бесплатные конспекты на неделю закончились" in text and "2 из 2" in text and "я напишу" in text
        assert "Премиум: 10 конспектов и 30 скачиваний на неделю" in text and "МСК" in text and "/library" in text
        assert await limits.reserve(s, ST, 2, "download", D) is None   # скачать новое видео ещё можно
        assert await limits.reserve(s, ST, 2, "summary", A) is None   # со своими видео — можно
        assert await limits.reserve(s, ST, 2, "summary", B)        # а скачанное без конспекта — новое для конспектов
        failed = await repo.create_job(s, 3, D, kind="youtube_video")
        failed.status = "failed"                                   # неудачные не считаются
        await s.flush()
        assert await _left(s, 3, "download") == 3 and not await limits.known(s, 3, "download", D)
        assert await limits.reserve(s, ST, 1, "summary", E) is None   # владелец без лимитов
        assert await s.get(UsageWindow, 1) is None

async def test_transcript_limit_is_hidden_until_reached(sm):
    st2 = Settings(bot_token="1:x", owner_ids=[1], free_transcripts=2)
    async with sm() as s:
        rt = await runtime.load(s, st2)
        u = await limits.usage(s, st2, 2, rt)
        assert "текст" not in texts.plan_status(u, None, "Europe/Moscow")      # сколько текстов — не говорим
        assert "текстов" not in texts.welcome(rt, True) and "Бесплатно каждую неделю: 2 конспекта и 3 скачивания" \
            in texts.welcome(rt, True)
        assert "тексты видео — с запасом" in texts.premium_pitch(rt, u, None, "Europe/Moscow")   # без чисел
        await _spend(s, 2, [A, B], kind="transcript", st=st2)
        d = await limits.reserve(s, st2, 2, "transcript", C)
        text = texts.limit_denied(d, rt, "Europe/Moscow")
        assert d.bucket == "transcript" and "Тексты видео на неделю закончились</b>." in text
        assert "из 2" not in text and "Премиум" in text and "пригласите друга" not in text
        assert await limits.reserve(s, st2, 2, "summary", C) is None   # конспект того же видео — отдельно

async def test_premium_limits_and_window_expiry(sm):
    async with sm() as s:
        await _spend(s, 2, [A, B])
        assert await limits.reserve(s, ST, 2, "summary", C)
        await plans.grant(s, 2, 30)                                # купил Премиум — лимит вырос сразу
        assert await _left(s, 2, "summary") == 8
        win = await s.get(UsageWindow, 2)
        win.started_at, win.ends_at = utcnow() - timedelta(days=8), utcnow() - timedelta(days=1)
        await s.flush()
        u = await limits.usage(s, ST, 2)                           # окно истекло — всё с нуля
        assert u.used == {"summary": 0, "download": 0, "transcript": 0} and u.reset_at is None
        assert await limits.reserve(s, ST, 2, "summary", A) is None   # знакомое видео — даже окно не открывает
        assert await s.get(UsageWindow, 2) is win and win.ends_at < utcnow()
        assert await limits.reserve(s, ST, 2, "summary", D) is None
        await repo.create_job(s, 2, D)
        win = await s.get(UsageWindow, 2)
        assert not win.notify and win.ends_at > utcnow() + timedelta(days=6)
        assert (await limits.usage(s, ST, 2)).used["summary"] == 1   # прошлые видео в новом окне не считаются

async def test_zero_limit_text(sm):
    st0 = Settings(bot_token="1:x", free_summaries=0)
    async with sm() as s:
        d = await limits.reserve(s, st0, 2, "summary", A)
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
    assert a.args[0] == 2 and "Лимиты обновились" in a.args[1] and "2 конспекта и 3 скачивания на неделю" in a.args[1]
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
        await _spend(s, 2, [A, B, C], kind="youtube_video")
        assert await _left(s, 2, "download") == 0
        jobs = list((await s.execute(__import__("sqlalchemy").select(limits.Job).where(limits.Job.user_id == 2))).scalars())
        (await s.get(UsageWindow, 2)).started_at = utcnow() - timedelta(hours=5)   # окно открыто 5 часов назад
        jobs[0].status = "done"                                    # сделанная — считается всегда
        jobs[1].created_at = utcnow() - timedelta(hours=1)         # свежая в очереди — считается
        jobs[2].created_at = utcnow() - timedelta(hours=3)         # давно в очереди — уже не выполнится
        await s.flush()
        assert await _left(s, 2, "download") == 1

async def test_same_new_video_twice_costs_once(sm):
    """Двойное нажатие или скачивание в другом качестве — одна единица своего счётчика."""
    async with sm() as s:
        await _spend(s, 2, [A, A], kind="youtube_summary")
        await _spend(s, 2, [A, A], kind="youtube_video")
        assert (await limits.usage(s, ST, 2)).used == {"summary": 1, "download": 1, "transcript": 0}

async def test_denial_mentions_recently_ended_premium(sm):
    async with sm() as s:
        sub = await plans.grant(s, 2, 30)
        sub.expires_at = utcnow() - timedelta(days=1)
        await _spend(s, 2, [A, B])
        d = await limits.reserve(s, ST, 2, "summary", D)
        assert d.premium_ended_at and "Ваш Премиум закончился" in texts.limit_denied(d, await runtime.load(s, ST), "Europe/Moscow")
        sub.expires_at = utcnow() - timedelta(days=60)             # давно — уже не напоминаем
        assert (await limits.reserve(s, ST, 2, "summary", D)).premium_ended_at is None


async def test_bonus_packs_spend_earliest_first_skip_expired_and_return_on_failure(sm):
    from sqlalchemy import select

    from app.db.models import BonusSpend
    async with sm() as s:
        old = await limits.grant(s, 2, "summary", 5, "test", days=1)
        old.expires_at = utcnow() - timedelta(hours=1)             # сгорел — не считается
        later = await limits.grant(s, 2, "summary", 2, "test")     # бессрочный
        soon = await limits.grant(s, 2, "summary", 1, "test", days=10)
        assert await limits.grant(s, 2, "transcript", 3, "test") is None   # на тексты бонусов нет
        u = await limits.usage(s, ST, 2)
        assert u.bonus == {"summary": 3, "download": 0} and u.total_left("summary") == 5
        assert timedelta(days=9) < u.bonus_expires["summary"] - utcnow() < timedelta(days=11)
        status = texts.plan_status(u, None, "Europe/Moscow")
        assert "Бонусы сверх лимита: 3 конспекта (ближайшие сгорят" in status
        await _spend(s, 2, [A, B, C, D])                           # 2 по лимиту + 2 бонусных
        spends = {sp.job_id: sp.pack_id for sp in (await s.execute(select(BonusSpend))).scalars()}
        assert sorted(spends.values()) == sorted([soon.id, later.id])   # сначала тот, что сгорает раньше
        u = await limits.usage(s, ST, 2)
        assert u.used["summary"] == 2 and u.bonus["summary"] == 1      # бонусные видео не съедают лимит окна
        assert await limits.reserve(s, ST, 2, "summary", C) is None    # бонусное видео потом — как своё
        assert len(spends) == len((await s.execute(select(BonusSpend))).scalars().all())
        job = await s.get(limits.Job, max(spends))
        job.status = "failed"                                      # не получилось — бонус вернулся
        await s.flush()
        assert await limits.bonus_left(s, 2, "summary") == 2
        assert await _left(s, 2, "download") == 3                  # скачивания бонусы на конспекты не трогают


async def test_migration_moves_old_bonuses_and_forgets_old_settings(sm):
    from sqlalchemy import select

    from app.db.models import BonusGrant, BonusPack, JobBonus
    async with sm() as s:
        s.add_all([BotMeta(key="cfg:free_summaries", value="9"), BotMeta(key="cfg:free_videos", value="5"),
                   BotMeta(key="cfg:price_stars", value="200"),
                   BonusGrant(user_id=2, videos=3, reason="ref_invite"), BonusGrant(user_id=3, videos=1, reason="x")])
        j = await repo.create_job(s, 3, A)
        j.status = "done"
        await s.flush()
        s.add(JobBonus(job_id=j.id, user_id=3, bucket="video"))
        await s.commit()
        assert await limits.migrate(s) == 1                        # у второго бонус уже потрачен
        assert await limits.migrate(s) == 0                        # второй раз ничего не делает
        await s.commit()
        packs = (await s.execute(select(BonusPack))).scalars().all()
        assert sorted((p.user_id, p.kind, p.amount, p.expires_at) for p in packs) == \
            [(2, "download", 3, None), (2, "summary", 3, None)]
        rt = await runtime.load(s, ST)
        assert rt.free_summaries == 2 and rt.price_stars == ST.price_stars or rt.price_stars == 200
        assert await s.get(BotMeta, "cfg:price_stars")             # остальные настройки не трогаем


def test_texts_grammar_for_any_numbers():
    from types import SimpleNamespace as NS
    rt = NS(free_summaries=1, free_downloads=0, limit_days=1, premium_summaries=21, premium_downloads=2,
            premium_channels=1, price_stars=150, price_rub=290, stars_help="", free_quality="360", free_channels=1,
            ref_bonus_summaries=1, ref_bonus_downloads=0, ref_friend_summaries=2, ref_friend_downloads=2, bonus_days=30)
    assert "Бесплатно каждый день: 1 конспект." in texts.welcome(rt, True)
    assert ("Подарок от друга:</b> ещё 2 конспекта и 2 скачивания сверх бесплатного лимита — действуют 30 дней"
            in texts.welcome(rt, True, gift=True))
    assert "вам 1 конспект сверх лимита" in texts.invite_offer(rt)
    assert texts.every_days(3) == "каждые 3 дня" and texts.every_days(5) == "каждые 5 дней"
    free = plans.Plan("free", "Бесплатный", 1, 0, 1, "360", 1)
    assert "Каналов в сводке на тарифе «Бесплатный»: 1" in texts.channels_full(free, rt)
    assert "Снова доступно: 1 конспект на день" in texts.limits_refreshed(free, rt)

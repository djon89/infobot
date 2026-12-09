"""Автосообщения для удержания: кто попадает в сценарий, что получает, правила частоты и еженедельный отчёт."""
from datetime import datetime, timedelta, timezone

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from sqlalchemy import select

from app import limits, plans, retention, runtime
from app.bot import admin
from app.config import Settings
from app.db.models import (BonusPack, Job, Payment, RetentionSend, Subscription, User, UserProfile, UsageWindow,
                           utcnow)
from tests.helpers import buttons, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=3, premium_summaries=10,
              premium_downloads=30)
NOW = utcnow()


@pytest.fixture
async def sm(monkeypatch):
    monkeypatch.setattr(retention, "HOURS", range(0, 24))     # в тестах — в любое время суток
    engine, sm = await make_db(users=(1, 2, 3, 4))
    yield sm
    await engine.dispose()


async def _profile(sm, uid, hours_ago, blocked=False):
    async with sm() as s:
        s.add(UserProfile(user_id=uid, started_at=NOW - timedelta(hours=hours_ago), tips=[]))
        (await s.get(User, uid)).is_blocked = blocked
        await s.commit()


async def _done(sm, uid, vid, days_ago, kind="youtube_summary"):
    async with sm() as s:
        s.add(Job(user_id=uid, target=vid, kind=kind, status="done", created_at=NOW - timedelta(days=days_ago)))
        await s.commit()


def _sent(bot) -> list[tuple[int, str]]:
    return [(c.args[0], c.args[1]) for c in bot.send_message.await_args_list]


async def _sends(sm) -> list[tuple[int, str, bool]]:
    async with sm() as s:
        return [(r.user_id, r.scenario, r.ok) for r in (await s.execute(select(RetentionSend))).scalars()]


async def test_onboarding_nudge_once_not_owner_not_blocked(sm):
    for uid, blocked in ((1, False), (2, False), (3, True)):
        await _profile(sm, uid, 30, blocked)
    await _profile(sm, 4, 2)                                       # пришёл только что — рано
    bot = AsyncMock()
    assert await retention.run(bot, sm, ST, NOW) == {"onboard_1d": 1}
    (uid, text), = _sent(bot)
    assert uid == 2 and "Как получить первый конспект" in text and "Поделиться" in text
    assert await retention.run(bot, sm, ST, NOW + timedelta(days=1)) == {"onboard_1d": 1}   # сутки спустя — 4-му
    assert await _sends(sm) == [(2, "onboard_1d", True), (4, "onboard_1d", True)]             # второму — не повторяем


async def test_blocked_bot_is_remembered(sm):
    await _profile(sm, 2, 30)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramForbiddenError(method=MagicMock(), message="blocked")
    assert await retention.run(bot, sm, ST, NOW) == {}
    assert await _sends(sm) == [(2, "onboard_1d", False)]
    async with sm() as s:
        assert (await s.get(User, 2)).is_blocked


async def test_no_gift_when_free_user_runs_out(sm):
    """Упёрся в лимит — подарка нет: это момент предложить Премиум, а не раздавать бесплатное."""
    async with sm() as s:
        for vid in ("a" * 11, "b" * 11):
            assert await limits.reserve(s, ST, 2, "summary", vid) is None
            s.add(Job(user_id=2, target=vid, status="done"))
        win = await s.get(UsageWindow, 2)
        win.started_at, win.ends_at = NOW - timedelta(hours=7), NOW + timedelta(days=6, hours=17)
        await s.commit()
    assert "limit_gift" not in retention.BY_KEY
    assert await retention.run(AsyncMock(), sm, ST, NOW) == {}


async def test_bonus_expiring_reminder_once(sm):
    async with sm() as s:
        p = await limits.grant(s, 2, "summary", 3, "ref_invite", days=30)
        p.created_at, p.expires_at = NOW - timedelta(days=28), NOW + timedelta(days=2)
        await limits.grant(s, 2, "download", 1, "campaign", days=30)       # этот ещё не скоро
        await s.commit()
    bot = AsyncMock()
    assert await retention.run(bot, sm, ST, NOW) == {"bonus_expiring": 1}
    assert "Скоро сгорят ваши бонусы:</b> 3 конспекта" in _sent(bot)[0][1]
    async with sm() as s:
        assert (await s.get(BonusPack, p.id)).reminded_at is not None
        assert await retention.candidates(s, "bonus_expiring", NOW + timedelta(days=1)) == []


async def test_comeback_gift_then_premium_week_then_lapsed(sm):
    await _done(sm, 2, "a" * 11, days_ago=10)
    bot = AsyncMock()
    assert await retention.run(bot, sm, ST, NOW) == {"comeback_7": 1}
    text = _sent(bot)[0][1]
    assert "Давно не виделись" in text and "/digest" not in text
    assert "2 конспекта" in text and "2 скачивания" in text and "1 скачивание в HD" in text and "1080p" in text
    async with sm() as s:
        assert await limits.bonus_left(s, 2, "summary") == 2 and await limits.bonus_left(s, 2, "download") == 2
        assert await limits.hd_left(s, 2) == 1
        assert (await limits.usage(s, ST, 2)).bonus["hd"] == 1

    later = NOW + timedelta(days=14)                               # не вернулся — неделя Премиума
    assert await retention.run(bot, sm, ST, later) == {"comeback_21": 1}
    assert "Неделя Премиума в подарок" in _sent(bot)[-1][1]
    async with sm() as s:
        sub = await s.get(Subscription, 2)
        assert sub.source == "retention" and (await plans.plan_for(s, ST, 2)).key == "premium"
        sub.expires_at = later + timedelta(days=6)                 # пробная неделя прошла
        await s.commit()
    assert await retention.run(bot, sm, ST, later + timedelta(days=4)) == {}   # пока Премиум идёт — молчим
    assert await retention.run(bot, sm, ST, later + timedelta(days=7)) == {"premium_lapsed": 1}
    assert "Пробный Премиум закончился" in _sent(bot)[-1][1]
    assert await retention.run(bot, sm, ST, later + timedelta(days=30)) == {}  # подарок неделей — один раз в жизни


async def test_comeback_ignores_active_users_and_premium(sm):
    await _done(sm, 2, "a" * 11, days_ago=10)
    await _done(sm, 2, "b" * 11, days_ago=2)                       # заходил недавно
    await _done(sm, 3, "a" * 11, days_ago=10)
    async with sm() as s:
        await plans.grant(s, 3, 30, source="stars")
        await s.commit()
        assert await retention.candidates(s, "comeback_7", NOW) == []


async def test_regular_user_gets_premium_pitch(sm):
    for i in range(6):
        await _done(sm, 2, f"vid{i:08d}", days_ago=1 + i * 4)
    bot = AsyncMock()
    assert await retention.run(bot, sm, ST, NOW) == {"regular_pitch": 1}
    text, markup = _sent(bot)[0][1], bot.send_message.await_args.kwargs["reply_markup"]
    assert "За 4 недели вы сделали 6 конспектов" in text and buttons(markup) == ["prem", "inv"]
    assert "Скидка для вас:</b> Премиум за 290 ₽ в месяц вместо 390 ₽" in text
    assert markup.inline_keyboard[0][0].text == "💥 Премиум за 290 ₽ вместо 390"
    from app import offers
    async with sm() as s:
        assert "sale" in await offers.active(s, 2, NOW)            # в /premium теперь цена со скидкой
    async with sm() as s:                                          # кто уже платил — не уговариваем
        s.add(Payment(user_id=2, currency="XTR", amount=150, payload="p", charge_id="x"))
        await s.commit()
        assert await retention.candidates(s, "regular_pitch", NOW + timedelta(days=31)) == []


async def test_idle_premium_gets_tips(sm):
    async with sm() as s:
        s.add(Subscription(user_id=2, plan="premium", source="stars", expires_at=NOW + timedelta(days=20),
                           updated_at=NOW - timedelta(days=10), auto_renew=True))
        await s.commit()
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username="seven_ideas_bot", first_name="7 идей"))
    assert await retention.run(bot, sm, ST, NOW) == {"premium_idle": 1}
    assert "Пока Премиум активен" in _sent(bot)[0][1] and "@seven_ideas_bot и ссылку" in _sent(bot)[0][1]


async def test_switch_off_and_quiet_hours(sm, monkeypatch):
    await _profile(sm, 2, 30)
    async with sm() as s:
        await runtime.set_value(s, "retention", "off")
        await s.commit()
    assert await retention.run(AsyncMock(), sm, ST, NOW) == {}
    async with sm() as s:
        await runtime.set_value(s, "retention", "on")
        await s.commit()
    monkeypatch.setattr(retention, "HOURS", range(11, 21))
    night = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)      # 3:30 по Москве
    assert await retention.run(AsyncMock(), sm, ST, night) == {}


async def test_report_counts_returns_and_payments_and_weekly_once(sm):
    for uid in (2, 3):
        await _profile(sm, uid, 80)
    bot = AsyncMock()
    assert await retention.run(bot, sm, ST, NOW - timedelta(days=2)) == {"onboard_1d": 2}
    await _done(sm, 2, "a" * 11, days_ago=1)                       # первый вернулся и заплатил
    async with sm() as s:
        s.add(Payment(user_id=2, currency="XTR", amount=150, payload="p", charge_id="c1"))
        await s.commit()
        text = await retention.report(s, NOW)
    assert "• Не попробовал: 2 → 1 (50%) → 1" in text and "Пользовались ботом за неделю: 1" in text

    monday = datetime(2026, 12, 14, 7, 30, tzinfo=timezone.utc)    # понедельник, 10:30 по Москве
    assert await retention.weekly(bot, sm, ST, monday - timedelta(hours=2)) is False   # 8:30 — рано
    assert await retention.weekly(bot, sm, ST, monday) is True
    assert bot.send_message.await_args.args[0] == 1 and "Автосообщения за неделю" in bot.send_message.await_args.args[1]
    assert await retention.weekly(bot, sm, ST, monday + timedelta(hours=1)) is False   # раз в неделю

    m = msg("/retention", uid=1)
    await admin.retention_cmd(m, ST, sm)
    out = m.answer.await_args.args[0]
    assert "Сценарии</b> — включены" in out and "Давно не виделись" in out and "Автосообщения за 30 дней" in out
    m = msg("/retention", uid=2)
    await admin.retention_cmd(m, ST, sm)
    assert m.answer.await_count == 0



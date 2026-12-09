"""«Пульс» — утренний отчёт владельцу: цифры за вчера, воронка, источники, когорты и предупреждения."""
from datetime import datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app import campaigns, pulse, runtime
from app.bot import admin
from app.config import Settings
from app.db.models import Job, Payment, Subscription, User, UserProfile, utcnow
from tests.helpers import make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])
TZ = ZoneInfo(ST.default_tz)
NOW = utcnow()
TODAY = NOW.astimezone(TZ).date()


def at(days_ago: int, hour: int, minute: int = 0) -> datetime:
    """Время по часам бота: days_ago дней назад в hour:minute."""
    d = TODAY - timedelta(days=days_ago)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=TZ)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3, 4, 5))
    yield sm
    await engine.dispose()


async def _seed(sm):
    async with sm() as s:
        await campaigns.create(s, "ivan", "Блог Ивана", summaries=2)
        for uid, created, source in ((2, at(1, 10), "c_ivan"), (3, at(1, 11), "ref"), (4, at(3, 9), None),
                                     (5, at(20, 9), None), (1, at(40, 9), None)):
            (await s.get(User, uid)).created_at = created
            if source:
                s.add(UserProfile(user_id=uid, source=source, started_at=created, tips=[]))

        def job(uid, when, vid, kind="youtube_summary", status="done"):
            s.add(Job(user_id=uid, target=vid, kind=kind, status=status, created_at=when))
        job(2, at(1, 10, 5), "aaaaaaaaaaa")                       # первый результат через 5 минут
        job(4, at(3, 9, 30), "bbbbbbbbbbb")
        job(4, at(3, 9, 40), "ccccccccccc", kind="youtube_video")
        job(4, at(1, 12), "ddddddddddd")                         # вернулся в другой день, 3 разных видео
        job(5, at(20, 10), "eeeeeeeeeee")
        job(5, at(1, 15), "fffffffffff")
        job(5, at(1, 16), "ggggggggggg", status="failed")
        job(1, at(1, 12), "hhhhhhhhhhh")                         # владелец в цифры не входит
        s.add(Payment(user_id=4, currency="XTR", amount=150, payload="p", charge_id="c1", created_at=at(1, 13)))
        s.add(Subscription(user_id=4, plan="premium", source="stars", expires_at=NOW + timedelta(days=29)))
        await s.commit()


async def test_daily_numbers_funnel_sources_and_cohorts(sm):
    await _seed(sm)
    async with sm() as s:
        text = await pulse.build(s, ST, NOW)
    day = TODAY - timedelta(days=1)
    assert f"Пульс бота за {day:%d.%m}" in text
    assert "Всего: 4 · новых: 2 (за прошлую неделю всего 1)" in text and "Пользовались: за день 3" in text
    assert "Пришли 3 → получили первый результат 2 (67%) → вернулись в другой день 1 (33%) → 3+ видео 1 → оплатили 1" \
        in text
    assert "До первого результата: в среднем" in text
    assert "• 🔗 Блог Ивана: 1 → 1 → 0 (1)" in text and "• приглашения друзей: 1 → 0 → 0 (1)" in text
    assert "• без метки: 1 → 1 → 1" in text
    assert "<pre>" in text and "неделя  чел" in text and text.count("</pre>") == 1
    assert "Конспекты 3 · разборы 0 · скачивания 0 · тексты 0" in text and "Ошибок: 1 из 4 (25%)" in text
    assert "Оплат вчера: 1 на 150 ⭐ · платят сейчас: 1 (≈ 200 ⭐ в месяц)" in text
    assert "Всё ровно" in text and len(text) < 4000


async def test_warnings_when_something_is_off(sm):
    async with sm() as s:
        await campaigns.create(s, "promo", "Промо")
        for uid in range(10, 17):                                 # 7 человек по ссылке, никто ничего не сделал
            s.add(User(id=uid, created_at=at(2, 10)))
            s.add(UserProfile(user_id=uid, source="c_promo", started_at=at(2, 10), tips=[]))
        for i in range(12):                                       # и много ошибок
            s.add(Job(user_id=2, target=f"v{i:010d}", status="failed" if i < 4 else "done", created_at=at(1, 9, i)))
        await s.commit()
        text = await pulse.build(s, ST, NOW)
    assert "До первого результата доходят только" in text
    assert "Ссылка «Промо»: пришли 7, но никто не начал пользоваться" in text
    assert "Много ошибок: 33%" in text


async def test_sent_every_morning_once_and_can_be_switched_off(sm):
    bot = AsyncMock()
    morning = at(0, 8, 30).astimezone(NOW.tzinfo)
    assert await pulse.send_daily(bot, sm, ST, morning) is False             # 8:30 — ещё рано
    assert await pulse.send_daily(bot, sm, ST, morning + timedelta(minutes=37)) is True
    assert bot.send_message.await_args.args[0] == 1 and "Пульс бота" in bot.send_message.await_args.args[1]
    assert await pulse.send_daily(bot, sm, ST, morning + timedelta(hours=2)) is False   # раз в день
    async with sm() as s:
        await runtime.set_value(s, "pulse", "off")
        await s.commit()
    assert await pulse.send_daily(bot, sm, ST, morning + timedelta(days=1, hours=1)) is False
    assert bot.send_message.await_count == 1


async def test_pulse_command_owner_only(sm):
    m = msg("/pulse", uid=1)
    await admin.pulse_cmd(m, ST, sm)
    out = m.answer.await_args.args[0]
    assert "Пульс бота" in out and "Каждое утро в 9:07" in out and "Всё ровно" in out   # пустой бот не падает
    m = msg("/pulse", uid=2)
    await admin.pulse_cmd(m, ST, sm)
    assert m.answer.await_count == 0

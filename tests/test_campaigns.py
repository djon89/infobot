"""Рекламные ссылки для каналов и блогеров: /link new, /links, подарки новичкам по t.me/бот?start=c_<код>."""
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select

from app import campaigns, limits, plans
from app.bot import marketing, onboarding
from app.config import Settings
from app.db import repo
from app.db.models import BonusPack, Payment, Subscription, UserProfile, utcnow
from tests.helpers import make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=3, premium_summaries=10,
              premium_downloads=30)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def named_bot():
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username="seven_ideas_bot", first_name="7 идей"))
    return bot


async def _cmd(sm, handler, text, uid=1):
    m = msg(text, uid=uid)
    m.bot = named_bot()
    args = text.partition(" ")[2] or None
    if handler is marketing.links_cmd:
        await handler(m, ST, sm)
    else:
        await handler(m, NS(args=args), ST, sm)
    return m.answer.await_args.args[0] if m.answer.await_args else None


async def _start(sm, uid, arg):
    m = msg(f"/start {arg}", uid=uid)
    m.bot = named_bot()
    await onboarding.start(m, NS(args=arg), ST, sm, AsyncMock())
    return m.answer.await_args.args[0]


def test_parse_new():
    p = campaigns.parse_new("Ivan s=5 d=3 days=14 premium=7 Блог Ивана")
    assert p == {"code": "ivan", "summaries": 5, "downloads": 3, "bonus_days": 14, "premium_days": 7,
                 "name": "Блог Ивана"}
    assert campaigns.parse_new("tg_post")["name"] == "tg_post"            # без подарков — просто метка
    for bad in ("", "иван s=1", "ivan s=много", "ivan d=999"):
        with pytest.raises(ValueError):
            campaigns.parse_new(bad)
    assert campaigns.code_from_source("C_Ivan") == "ivan" and campaigns.code_from_source("ref_x") is None


async def test_owner_creates_link_and_sees_it(sm):
    assert await _cmd(sm, marketing.link_cmd, "/link new ivan s=5 d=3 days=14 premium=7", uid=2) is None   # не владелец
    text = await _cmd(sm, marketing.link_cmd, "/link new ivan s=5 d=3 days=14 premium=7 Блог Ивана")
    assert "Ссылка создана" in text and "https://t.me/seven_ideas_bot?start=c_ivan" in text
    assert "🎁 5 конспектов и 3 скачивания на 14 дней · ⭐ Премиум 7 дней" in text
    assert "уже есть" in await _cmd(sm, marketing.link_cmd, "/link new ivan")
    await _cmd(sm, marketing.link_cmd, "/link new tg_post Пост в канале")
    text = await _cmd(sm, marketing.links_cmd, "/links")
    assert "Блог Ивана" in text and "Пост в канале" in text and "без подарков" in text
    assert "пришли 0 → пользуются 0 → оплатили 0" in text
    assert "Не нашёл" in await _cmd(sm, marketing.link_cmd, "/link off nope")


async def test_new_user_gets_gifts_once_and_funnel_counts(sm):
    await _cmd(sm, marketing.link_cmd, "/link new ivan s=5 d=3 days=14 premium=7 Блог Ивана")
    text = await _start(sm, 3, "c_IVAN")                                   # регистр не важен
    assert "Подарок для вас:</b> ещё 5 конспектов и 3 скачивания сверх бесплатного лимита — действуют 14 дней" in text
    assert "Премиум уже включён" in text and "10 конспектов и 30 скачиваний в неделю" in text
    async with sm() as s:
        assert (await s.get(UserProfile, 3)).source == "c_ivan"
        sub = await s.get(Subscription, 3)
        assert sub.source == "campaign" and timedelta(days=6) < sub.expires_at.replace(tzinfo=None) - utcnow().replace(
            tzinfo=None) < timedelta(days=8)
        assert (await plans.plan_for(s, ST, 3)).key == "premium"
        packs = (await s.execute(select(BonusPack).where(BonusPack.user_id == 3))).scalars().all()
        c = await campaigns.get(s, "ivan")
        assert sorted((p.kind, p.amount, p.campaign_id) for p in packs) == [("download", 3, c.id), ("summary", 5, c.id)]
        assert all(timedelta(days=13) < p.expires_at.replace(tzinfo=None) - utcnow().replace(tzinfo=None)
                   < timedelta(days=15) for p in packs)

    again = await _start(sm, 3, "c_ivan")                                  # второй раз — без подарков
    assert "Подарок" not in again
    old = await _start(sm, 2, "c_ivan")                                    # старый пользователь — тоже без подарков
    assert "Подарок" not in old
    async with sm() as s:
        assert len((await s.execute(select(BonusPack))).scalars().all()) == 2
        assert (await s.get(UserProfile, 2)).source is None                  # и в воронку блогера не попал

    await _cmd(sm, marketing.link_cmd, "/link off ivan")                       # выключили — приходят без подарков
    text = await _start(sm, 4, "c_ivan")
    assert "Подарок" not in text and "Премиум уже включён" not in text
    async with sm() as s:
        assert (await s.get(UserProfile, 4)).source == "c_ivan"
        assert (await plans.plan_for(s, ST, 4)).key == "free"

    async with sm() as s:                                                  # первый воспользовался и заплатил
        assert await limits.reserve(s, ST, 3, "summary", "dQw4w9WgXcQ") is None
        j = await repo.create_job(s, 3, "dQw4w9WgXcQ")
        await repo.finish_job(s, j.id, True, "m")
        s.add(Payment(user_id=3, currency="XTR", amount=150, payload="p", charge_id="ch1"))
        await s.commit()
    text = await _cmd(sm, marketing.links_cmd, "/links")
    assert "⏸ <b>Блог Ивана</b>" in text and "(выключено)" in text
    assert "пришли 2 → пользуются 1 → оплатили 1 (150 ⭐)" in text and "бонусов потрачено 0 из 8" in text


async def test_link_without_gifts_is_just_a_label(sm):
    await _cmd(sm, marketing.link_cmd, "/link new tg_post")
    text = await _start(sm, 3, "c_tg_post")
    assert "Подарок" not in text and "Здравствуйте" in text
    async with sm() as s:
        assert (await s.get(UserProfile, 3)).source == "c_tg_post"
        assert (await s.execute(select(BonusPack))).scalars().all() == []

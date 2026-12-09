"""Монетизация: бонус «скачивание в HD», предложения Премиума, короткие видео в Премиуме, очередь."""
from unittest.mock import AsyncMock

import pytest

from app import limits
from app.bot import handlers
from app.config import Settings
from app.db.models import HdSpend, Job
from tests.helpers import cb, make_db

ST = Settings(bot_token="1:x", owner_ids=[1])


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


async def test_hd_bonus_lets_free_user_download_in_1080_once(sm):
    async with sm() as s:
        await limits.grant(s, 2, limits.HD, 1, "retention:comeback_7", days=7)
        await s.commit()
    arq = AsyncMock()
    c = cb("dl:aaaaaaaaaaa:best:orig", uid=2)                     # «Максимум» бонусом нельзя — только до 1080p
    await handlers.download_cb(c, ST, sm, arq)
    arq.enqueue_job.assert_not_awaited()
    c = cb("dl:aaaaaaaaaaa:1080:orig", uid=2)
    await handlers.download_cb(c, ST, sm, arq)
    assert arq.enqueue_job.await_args.kwargs["quality"] == "1080"
    assert "бонусное скачивание в HD" in c.message.answer.await_args.args[0]
    async with sm() as s:
        assert await limits.hd_left(s, 2) == 0
        spend = (await s.execute(HdSpend.__table__.select())).one()
        job = await s.get(Job, spend.job_id)
        job.status = "failed"                                       # не получилось — бонус возвращается
        await s.commit()
        assert await limits.hd_left(s, 2) == 1
        job.status = "done"
        await s.commit()
    arq = AsyncMock()
    c = cb("dl:bbbbbbbbbbb:1080:orig", uid=2)                     # бонус потрачен — снова предложение Премиума
    await handlers.download_cb(c, ST, sm, arq)
    arq.enqueue_job.assert_not_awaited()
    assert "Премиум" in c.message.answer.await_args.args[0]


# ---------- цены и особые предложения ----------

from datetime import timedelta  # noqa: E402
from types import SimpleNamespace as NS  # noqa: E402

from app import billing, offers  # noqa: E402
from app.bot import premium  # noqa: E402
from app.db.models import Subscription, utcnow  # noqa: E402
from tests.helpers import buttons, msg  # noqa: E402


def pay(payload, amount, charge="c1", recurring=False):
    return NS(currency="XTR", total_amount=amount, invoice_payload=payload, telegram_payment_charge_id=charge,
              provider_payment_charge_id="p", is_recurring=recurring, is_first_recurring=recurring,
              subscription_expiration_date=None)


def close(a, b, tol=timedelta(minutes=5)):
    return abs(a.replace(tzinfo=None) - b.replace(tzinfo=None)) < tol


async def test_week_offer_once_when_free_user_hits_limit(sm):
    from app import limits as lim
    arq = AsyncMock()
    async with sm() as s:
        for vid in ("a" * 11, "b" * 11):
            assert await lim.reserve(s, ST, 2, "summary", vid) is None
            s.add(Job(user_id=2, target=vid, status="done"))
        await s.commit()
    c = cb("s:ccccccccccc", uid=2)
    c.bot.create_invoice_link.return_value = "https://t.me/$week"
    await handlers.summary_cb(c, ST, sm, arq)
    text, kb = c.message.answer.await_args.args[0], c.message.answer.await_args.kwargs["reply_markup"]
    assert "неделя Премиума за 99 ₽ (50 ⭐)" in text and buttons(kb)[0] == "https://t.me/$week"
    assert c.bot.create_invoice_link.await_args.kwargs["payload"] == "premium:week"
    async with sm() as s:
        until = (await offers.active(s, 2))["week"]
        assert close(until, utcnow() + timedelta(hours=24))
        assert await offers.give_week(s, 2) == until                # повторно — тот же срок, не продлевается
        assert await offers.give_week(s, 2, now=utcnow() + timedelta(hours=30)) is None   # истекло — больше никогда

        await billing.apply_payment(s, 3, pay(billing.PAYLOAD, 200, "old"))              # платил раньше — не предлагаем
        assert await offers.give_week(s, 3) is None


async def test_products_days_and_offer_checks(sm):
    rt = NS(price_stars=200, sale_stars=150, week_stars=50, year_stars=1500)
    q = NS(invoice_payload="premium:week", currency="XTR", total_amount=50, from_user=NS(id=2))
    assert billing.check_pre_checkout(q, rt) is None
    assert "Цена изменилась" in billing.check_pre_checkout(NS(**{**q.__dict__, "total_amount": 49}), rt)
    assert "устарел" in billing.check_pre_checkout(NS(**{**q.__dict__, "invoice_payload": "x"}), rt)

    answered = []

    async def answer(**kw):
        answered.append(kw)
    pq = NS(**q.__dict__, answer=answer)
    await premium.pre_checkout(pq, ST, sm)                         # предложения нет — не пускаем
    assert answered[-1]["ok"] is False and "не действует" in answered[-1]["error_message"]
    async with sm() as s:
        await offers.give_week(s, 2)
        await s.commit()
    await premium.pre_checkout(pq, ST, sm)
    assert answered[-1]["ok"] is True

    async with sm() as s:
        sub, _ = await billing.apply_payment(s, 2, pay("premium:week", 50, "w1"))
        assert close(sub.expires_at, utcnow() + timedelta(days=7)) and not sub.auto_renew and sub.charge_id is None
        sub, _ = await billing.apply_payment(s, 2, pay("premium:year", 1500, "y1"))
        assert close(sub.expires_at, utcnow() + timedelta(days=372))                     # год поверх недели
        sub, _ = await billing.apply_payment(s, 3, pay("premium:sale", 150, "s1", recurring=True))
        assert close(sub.expires_at, utcnow() + timedelta(days=30)) and sub.auto_renew and sub.charge_id == "s1"


async def test_premium_screen_shows_prices_and_offers(sm):
    m = msg("/premium", uid=2)
    m.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.premium_cmd(m, ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert "от 390 ₽ в месяц" in text and "год — 2900 ₽ (1500 ⭐), на 38% выгоднее" in text
    assert "Оплата сейчас — только звёздами Telegram. Звёзды легко купить" in text and "СБП" in text
    labels = [b.text for row in kb.inline_keyboard for b in row]
    assert labels[:2] == ["⭐ Премиум на месяц — 390 ₽", "⭐ Год — 2900 ₽ (−38%)"]
    payloads = [c.kwargs["payload"] for c in m.bot.create_invoice_link.await_args_list]
    assert payloads == ["premium:v1", "premium:year"]

    async with sm() as s:
        await offers.give_week(s, 2)
        await offers.give_sale(s, 2)
        await s.commit()
    m = msg("/premium", uid=2)
    m.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await premium.premium_cmd(m, ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    labels = [b.text for row in kb.inline_keyboard for b in row]
    assert labels[:3] == ["🔥 Неделя — 99 ₽ (50 ⭐)", "⭐ Премиум на месяц — 290 ₽ вместо 390", "⭐ Год — 2900 ₽ (−38%)"]
    assert "Скидка для вас" in text and "Только для вас, один раз" in text
    assert [c.kwargs["payload"] for c in m.bot.create_invoice_link.await_args_list] == [
        "premium:week", "premium:sale", "premium:year"]


# ---------- короткие видео в Премиуме — без лимита ----------

class FakeRedis:
    def __init__(self, d=None):
        self.d = d or {}

    async def get(self, key):
        return self.d.get(key)

    async def set(self, key, value, ex=None):
        self.d[key] = value


async def test_short_videos_do_not_use_premium_download_limit(sm):
    import json

    from app import downloads, plans
    from app.db.models import UncountedJob
    st = Settings(bot_token="1:x", owner_ids=[1], premium_downloads=1)
    async with sm() as s:
        await plans.grant(s, 2, 30)
        await s.commit()
    redis = FakeRedis({downloads.probe_key("short000001"): json.dumps({"duration": 45}),
                       downloads.probe_key("long0000001"): json.dumps({"duration": 3600}),
                       downloads.probe_key("long0000002"): json.dumps({"duration": 3600})})
    arq = AsyncMock(get=redis.get)
    for vid in ("long0000001", "short000001", "short000001"):
        await handlers.download_cb(cb(f"dl:{vid}:720:orig", uid=2), st, sm, arq)
    assert arq.enqueue_job.await_count == 3                             # длинное по лимиту, короткие — сверх
    c = cb("dl:long0000002:720:orig", uid=2)
    await handlers.download_cb(c, st, sm, arq)
    assert arq.enqueue_job.await_count == 3 and "закончились" in c.message.answer.await_args.args[0]
    async with sm() as s:
        assert len((await s.execute(UncountedJob.__table__.select())).all()) == 2
        assert (await limits.usage(s, st, 2)).used["download"] == 1

    async with sm() as s:                                               # бесплатному короткое — по обычному лимиту
        s.add(Job(id=99, user_id=3, target="short000001:360:orig", kind="youtube_video", status="done"))
        await s.commit()
    from app.worker import tasks
    await tasks._short_is_free({"sessionmaker": sm, "settings": st}, 99, 3, 45)
    async with sm() as s:
        assert await s.get(UncountedJob, 99) is None
        s.add(Job(id=100, user_id=2, target="unknown0001:720:orig", kind="youtube_video", status="done"))
        await s.commit()
    await tasks._short_is_free({"sessionmaker": sm, "settings": st}, 100, 2, 200)   # длительность узнали при скачивании
    async with sm() as s:
        assert (await s.get(UncountedJob, 100)).reason == "short"


# ---------- очередь: Премиум — первым, бесплатным — честно про очередь ----------

async def test_premium_skips_queue_and_free_user_is_told_about_it(sm):
    from datetime import datetime, timezone

    from app import plans
    from app import queue as jobq
    from app.config import DOWNLOAD_QUEUE
    async with sm() as s:
        await plans.grant(s, 3, 30)
        await s.commit()
    arq = AsyncMock()
    arq.zcard.return_value = 10                                        # 3 качаются, 7 ждут
    c = cb("dl:aaaaaaaaaaa:360:orig", uid=2)
    await handlers.download_cb(c, ST, sm, arq)
    status = c.message.answer.await_args
    assert "Сейчас очередь: перед вами примерно 7" in status.args[0] and "/premium" in status.args[0]
    assert buttons(status.kwargs["reply_markup"]) == ["prem"]
    assert "_defer_until" not in arq.enqueue_job.await_args.kwargs
    arq.zcard.assert_awaited_with(DOWNLOAD_QUEUE)

    c = cb("dl:bbbbbbbbbbb:720:orig", uid=3)
    await handlers.download_cb(c, ST, sm, arq)
    status = c.message.answer.await_args
    assert "Премиум — без очереди" in status.args[0] and status.kwargs["reply_markup"] is None
    first = arq.enqueue_job.await_args.kwargs["_defer_until"]
    assert first < datetime.now(timezone.utc) - jobq.AHEAD / 2           # встаёт впереди ждущих

    arq.zcard.return_value = 2                                         # очереди нет — ничего лишнего
    c = cb("s:ccccccccccc", uid=2)
    await handlers.summary_cb(c, ST, sm, arq)
    assert "очередь" not in c.message.answer.await_args.args[0]
    assert jobq.note(0, False) == "" and await jobq.waiting(AsyncMock(zcard=AsyncMock(side_effect=OSError))) == 0

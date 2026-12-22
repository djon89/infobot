"""Случаи, найденные проверкой перед запуском: оплата в закрытом режиме, зависшие задачи, сводка для новичков."""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import CallbackQuery, Chat, Message, PreCheckoutQuery, SuccessfulPayment, Update, User
from sqlalchemy import select

from app import billing, limits, plans, runtime
from app.bot import admin, handlers, onboarding, premium
from app.bot.middlewares import AccessMiddleware
from app.config import Settings
from app.db import repo
from app.db import subs_repo as sr
from app.db.models import DigestSettings, Job, Payment, Subscription, UsageWindow, Video, utcnow
from app.services.feeds import ChannelInfo, FeedEntry
from app.services.llm.anthropic_api import AnthropicProvider
from app.worker import subs_tasks as st
from app.worker import tasks
from tests.helpers import cb, make_db, msg

VID = "dQw4w9WgXcQ"
ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=2)
CLOSED = Settings(bot_token="1:x", owner_ids=[1], access_mode="allowlist", allowlist_ids=[5])


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2, 3))
    yield sm
    await engine.dispose()


# ---------- настоящий Dispatcher с роутерами в том же порядке, что в app/bot/main.py ----------

class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        name = type(method).__name__
        self.calls.append((name, method))
        if name in ("SendMessage", "EditMessageText"):
            return Message(message_id=1000 + len(self.calls), date=int(time.time()),
                           chat=Chat(id=getattr(method, "chat_id", 0) or 0, type="private"), text="x")
        if name == "CreateInvoiceLink":
            return "https://t.me/$invoice"
        return True

    async def stream_content(self, *a, **k):
        yield b""

    def texts(self):
        return [getattr(m, "text", None) or "" for _, m in self.calls]


def make_dp(settings, sm):
    session = FakeSession()
    bot = Bot("1:x", session=session, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(settings=settings, sessionmaker=sm, arq=AsyncMock())
    dp.message.middleware(AccessMiddleware(settings))
    dp.callback_query.middleware(AccessMiddleware(settings))
    dp.include_routers(admin.router, premium.router, onboarding.router, handlers.router)
    return dp, bot, session


def _user(uid):
    return User(id=uid, is_bot=False, first_name="U", username=f"user{uid}")


def text_update(uid, text, n=1):
    return Update(update_id=n, message=Message(message_id=n, date=int(time.time()), chat=Chat(id=uid, type="private"),
                                               from_user=_user(uid), text=text))


def pay_update(uid, charge, first=True, n=1):
    sp = SuccessfulPayment(currency="XTR", total_amount=150, invoice_payload=billing.PAYLOAD,
                           telegram_payment_charge_id=charge, provider_payment_charge_id="",
                           is_recurring=True, is_first_recurring=True if first else None,
                           subscription_expiration_date=int(time.time()) + 30 * 86400)
    return Update(update_id=n, message=Message(message_id=n, date=int(time.time()), chat=Chat(id=uid, type="private"),
                                               from_user=_user(uid), successful_payment=sp))


@pytest.fixture(autouse=True)
def _detach_routers():
    """Роутер нельзя подключить к двум диспетчерам — после каждого теста отвязываем."""
    yield
    for r in (admin.router, premium.router, onboarding.router, handlers.router):
        r._parent_router = None


async def test_payment_is_recorded_even_when_bot_is_closed(sm):
    """Главная находка проверки: в закрытом режиме оплата проходила, а Премиум не выдавался."""
    dp, bot, session = make_dp(CLOSED, sm)
    assert "subscription" in dp.resolve_used_update_types()      # события о подписке запрашиваются у Telegram
    await dp.feed_update(bot, pay_update(2, "ch1"))               # Telegram уже списал звёзды у не-владельца
    async with sm() as s:
        assert [p.charge_id for p in (await s.execute(select(Payment))).scalars()] == ["ch1"]
        assert (await plans.plan_for(s, CLOSED, 2)).key == "premium"
    assert any("Премиум подключён" in t for t in session.texts())

    session.calls.clear()                                         # подписчик пользуется ботом и в закрытом режиме
    await dp.feed_update(bot, text_update(2, "/premium", 2))
    assert any("Премиум" in t and "закрытом режиме" not in t for t in session.texts())

    session.calls.clear()                                         # посторонний — нет
    await dp.feed_update(bot, text_update(3, "/premium", 3))
    assert any("закрытом режиме" in t for t in session.texts())

    async with sm() as s:                                         # подписка истекла: остаются только вопросы оплаты
        (await s.get(Subscription, 2)).expires_at = utcnow() - timedelta(days=1)
        await s.commit()
    session.calls.clear()
    await dp.feed_update(bot, text_update(2, "/paysupport", 4))
    assert any("Помощь с оплатой" in t for t in session.texts())
    session.calls.clear()
    await dp.feed_update(bot, text_update(2, "https://youtu.be/" + VID, 5))
    assert any("закрытом режиме" in t for t in session.texts())


async def test_closed_bot_declines_new_purchase_before_charging(sm):
    dp, bot, session = make_dp(CLOSED, sm)
    q = PreCheckoutQuery(id="q1", from_user=_user(3), currency="XTR", total_amount=ST.price_stars, invoice_payload=billing.PAYLOAD)
    await dp.feed_update(bot, Update(update_id=1, pre_checkout_query=q))
    name, method = session.calls[-1]
    assert name == "AnswerPreCheckoutQuery" and method.ok is False and "закрыт" in method.error_message


async def test_routes_reach_the_right_handlers(sm):
    """Команды новых разделов не перехватывает обработчик «любой текст»."""
    dp, bot, session = make_dp(ST, sm)
    for i, (text, expect) in enumerate([("/start ad1", "Здравствуйте"), ("/premium", "Премиум"), ("/terms", "Условия"),
                                        ("/paysupport", "Помощь с оплатой"), ("/help", "Версия бота"),
                                        ("/settings", "Настройки"), ("привет", "Не нашёл в сообщении ссылку")], start=1):
        session.calls.clear()
        await dp.feed_update(bot, text_update(2, text, i))
        assert any(expect in t for t in session.texts()), text
    session.calls.clear()                                         # чужой не видит панель владельца
    await dp.feed_update(bot, text_update(2, "/admin", 20))
    assert not session.calls
    await dp.feed_update(bot, text_update(1, "/admin", 21))
    assert any("Панель владельца" in t for t in session.texts())
    session.calls.clear()                                         # кнопка «Премиум» не путается с prem:terms
    c = CallbackQuery(id="c1", from_user=_user(2), chat_instance="x", data="prem:terms",
                      message=Message(message_id=5, date=int(time.time()), chat=Chat(id=2, type="private"), text="x"))
    await dp.feed_update(bot, Update(update_id=30, callback_query=c))
    assert any("Условия" in t for t in session.texts())


# ---------- лимит не тратится впустую ----------

async def test_failed_enqueue_does_not_burn_quota(sm):
    arq = AsyncMock()
    for data, handler in ((f"tr:{'a' * 11}", handlers.transcript_cb), (f"dl:{'b' * 11}:d:d", handlers.download_cb)):
        c = cb(data, uid=2)                                       # Telegram не принял «в очереди…»
        c.message.answer.side_effect = TelegramNetworkError(method=MagicMock(), message="timeout")
        with pytest.raises(TelegramNetworkError):
            await handler(c, ST, sm, arq)
    async with sm() as s:
        assert [j.status for j in (await s.execute(select(Job))).scalars()] == ["failed", "failed"]
        assert [await limits.available(s, ST, 2, b) for b in ("transcript", "download")] == [10, 2]

    c = cb(f"s:{VID}", uid=2)                                     # очередь недоступна
    arq.enqueue_job.side_effect = ConnectionError("redis")
    with pytest.raises(ConnectionError):
        await handlers.summary_cb(c, ST, sm, arq)
    async with sm() as s:
        assert await limits.available(s, ST, 2, "summary") == 2


async def test_job_interrupted_by_update_is_finished_later(sm):
    """Бот обновляется посреди задачи: человеку не нужно присылать ссылку ещё раз — закончим сами (app/repair.py)."""
    from app import repair
    from app.db.models import PendingRetry
    async with sm() as s:
        assert await limits.reserve(s, ST, 2, "summary", VID) is None
        job = await repo.create_job(s, 2, VID)
        s.add(Video(id=VID, title="Т", segments=[[0, "x"]], language="en", is_generated=True))
        await s.commit()
    bot = AsyncMock()
    slow = MagicMock()

    async def never(*a, **k):
        await asyncio.sleep(60)
    router = MagicMock(rank_for=lambda k: 1, for_plan=lambda k: NS(name="m", complete_json=never))
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": router, "transcripts": slow}
    task = asyncio.create_task(tasks.process_youtube(ctx, job_id=job.id, user_id=2, chat_id=10, video_id=VID,
                                                     status_message_id=5))
    await asyncio.sleep(0.3)
    task.cancel()                                                 # так arq останавливает задачу при обновлении бота
    with pytest.raises(asyncio.CancelledError):
        await task
    async with sm() as s:
        assert (await s.get(Job, job.id)).status == "queued"
        assert (await s.get(PendingRetry, job.id)).state == "waiting"
    assert "Бот обновляется" in bot.edit_message_text.await_args.args[0]

    async with sm() as s:                                         # перезапуски не помогли — отпускаем и говорим как есть
        (await s.get(PendingRetry, job.id)).attempts = len(repair.DELAYS[repair.RESTART])
        await s.commit()
    await tasks._cancelled(ctx, "process_youtube", dict(job_id=job.id, user_id=2, chat_id=10, video_id=VID,
                                                        status_message_id=5, reply_to=None))
    async with sm() as s:
        assert (await s.get(Job, job.id)).status == "failed"
        assert await limits.available(s, ST, 2, "summary") == 2
    assert "лимит не потрачен" in bot.edit_message_text.await_args.args[0]


async def test_demo_deep_dive_is_free_for_newcomers(sm):
    async with sm() as s:
        await runtime.set_value(s, "demo_video_id", VID)
        await s.commit()
    arq = AsyncMock()
    for i in range(4):                                            # больше, чем весь бесплатный лимит
        await handlers.deep_cb(cb(f"dd:{VID}:{i}", uid=2), ST, sm, arq)
    assert arq.enqueue_job.await_count == 4
    async with sm() as s:
        assert (await limits.usage(s, ST, 2)).used["summary"] == 0 and await s.get(UsageWindow, 2) is None
    await handlers.deep_cb(cb(f"dd:{'z' * 11}:0", uid=2), ST, sm, arq)   # обычное видео — считается
    async with sm() as s:
        assert (await limits.usage(s, ST, 2)).used["summary"] == 1


# ---------- сводка приходит сама ----------

class _Feeds:
    async def resolve(self, url):
        return ChannelInfo("UC" + "a" * 22, "Канал", "Описание")

    async def uploads(self, cid):
        return [FeedEntry("vid00000001", cid, "Видео", datetime.now(timezone.utc))]


async def test_following_a_channel_enables_the_daily_digest(sm):
    """Без записи в digest_settings ежедневная сводка не приходила, пока человек сам не откроет /digest."""
    ctx = {"feeds": _Feeds(), "downloader": MagicMock(), "sessionmaker": sm, "bot": AsyncMock(), "settings": ST}
    await st.follow_channel(ctx, user_id=2, chat_id=2, channel_url="https://www.youtube.com/@x", status_message_id=5)
    async with sm() as s:
        ds = await s.get(DigestSettings, 2)
        assert ds and ds.hour == ST.default_digest_hour
    async with sm() as s:                                         # и при подписке кнопкой под списком видео
        from app.db.models import Post
        p = Post(user_id=3, kind="channel", items=[], meta={"channel_id": "UC" + "a" * 22, "channel_title": "Канал"})
        s.add(p)
        await s.commit()
    await handlers.follow_from_post_cb(cb(f"fc:{'UC' + 'a' * 22}:{p.id}", uid=3), ST, sm)
    async with sm() as s:
        assert await s.get(DigestSettings, 3) and await sr.is_following(s, 3, "UC" + "a" * 22)


async def test_limits_notification_respects_closed_bot(sm):
    async with sm() as s:
        start = utcnow() - timedelta(days=4)
        for uid in (2, 3):
            s.add(UsageWindow(user_id=uid, started_at=start, ends_at=start + timedelta(days=3), notify=True))
        await plans.grant(s, 3, 30)                               # подписчика пускаем и в закрытом режиме
        await s.commit()
    bot = AsyncMock()
    await st.notify_limit_resets({"bot": bot, "sessionmaker": sm, "settings": CLOSED})
    assert [c.args[0] for c in bot.send_message.await_args_list] == [3]
    async with sm() as s:
        assert await s.get(UsageWindow, 2) is None                # окно всё равно закрыто


# ---------- запрос к модели ----------

class _Stream:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get_final_message(self):
        return NS(stop_reason="end_turn", content=[NS(type="thinking", thinking=""), NS(type="text", text='{"ok": true}')])


class _Rejected:
    async def __aenter__(self):
        request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        raise anthropic.BadRequestError("fallbacks is not supported", response=httpx.Response(400, request=request), body=None)

    async def __aexit__(self, *a):
        return False


async def test_anthropic_retries_without_fallbacks_when_beta_is_rejected():
    client = MagicMock()
    client.beta.messages.stream.return_value = _Rejected()
    client.messages.stream.return_value = _Stream()
    p = AnthropicProvider("k", "claude-sonnet-5-5", client=client)
    assert await p.complete_json("s", "p", {"type": "object"}) == {"ok": True}
    assert client.beta.messages.stream.call_count == 1 and client.messages.stream.call_count == 1
    assert "fallbacks" not in client.messages.stream.call_args.kwargs


def test_long_model_name_fits_the_jobs_column():
    """На PostgreSQL слишком длинная строка — ошибка, а не обрезка, как в тестовой базе."""
    j = Job(user_id=1, target="x")
    s = MagicMock()

    async def get(*a):
        return j
    s.get = get
    asyncio.run(repo.finish_job(s, 1, True, "anthropic:" + "claude-some-very-long-model-name-2026"))
    assert len(j.llm_provider) == 32


# ---------- список допущенных: /allow и /deny прямо в боте ----------

async def test_allow_and_deny_from_the_bot(sm):
    dp, bot, session = make_dp(CLOSED, sm)
    await dp.feed_update(bot, text_update(3, "/help", 1))
    assert any("закрытом режиме" in t and "3" in t for t in session.texts())   # человек видит свой ID

    m = msg("/allow 3", uid=2)                                     # не владелец — молча игнорируем
    await admin.allow_cmd(m, NS(args="3"), CLOSED, sm)
    m.answer.assert_not_awaited()

    m = msg("/allow 3 @user2 @nobody", uid=1)
    await admin.allow_cmd(m, NS(args="3 @user2 @nobody"), CLOSED, sm)
    text = m.answer.await_args.args[0]
    assert "Добавлены: <code>3</code>, <code>2</code>" in text and "Не нашёл: @nobody" in text
    assert "Ключа API нет" in text                                 # честно: без ключа будут только расшифровки
    assert [c.args[0] for c in m.bot.send_message.await_args_list] == [3, 2]

    session.calls.clear()
    await dp.feed_update(bot, text_update(3, "/help", 2))           # теперь пускает
    assert any("Версия бота" in t for t in session.texts())

    m = msg("/allow", uid=1)                                       # без аргументов — показать список
    await admin.allow_cmd(m, NS(args=None), CLOSED, sm)
    lst = m.answer.await_args.args[0]
    assert "<code>3</code>" in lst and "<code>5</code>" in lst and "@user2" in lst

    m = msg("/deny 3", uid=1)
    await admin.deny_cmd(m, NS(args="3"), CLOSED, sm)
    assert "Убраны: <code>3</code>" in m.answer.await_args.args[0]
    session.calls.clear()
    await dp.feed_update(bot, text_update(3, "/help", 3))
    assert any("закрытом режиме" in t for t in session.texts())

    m = msg("/deny 5", uid=1)                                      # из .env командой не убрать — говорим об этом
    await admin.deny_cmd(m, NS(args="5"), CLOSED, sm)
    assert "ALLOWLIST_IDS" in m.answer.await_args.args[0]


async def test_allowed_user_can_buy_in_closed_bot(sm):
    async with sm() as s:
        await runtime.allow(s, 3)
        await s.commit()
    q = NS(invoice_payload=billing.PAYLOAD, currency="XTR", total_amount=CLOSED.price_stars, answer=AsyncMock(),
           from_user=NS(id=3))
    await premium.pre_checkout(q, CLOSED, sm)
    assert q.answer.await_args.kwargs["ok"] is True


# ---------- тестовые аккаунты владельца ----------

async def test_tester_gets_owner_model_but_user_limits(sm, monkeypatch):
    from app.services.transcript.base import Segment, Transcript
    from app.services.youtube import VideoMeta
    from tests.fixtures_summary import SUMMARY
    from tests.helpers import FakeRouter
    import copy

    class LLM:
        def __init__(self, name):
            self.name, self.calls = name, 0

        async def complete_json(self, system, prompt, schema):
            self.calls += 1
            return copy.deepcopy(SUMMARY)
    owner_llm, free_llm = LLM("owner-cli"), LLM("free-api")
    monkeypatch.setattr(tasks, "fetch_meta", AsyncMock(return_value=VideoMeta(VID, "Тест", "Канал")))
    transcripts = MagicMock()
    transcripts.get = AsyncMock(return_value=Transcript(VID, "en", True, [Segment(0, "a"), Segment(600, "b")], "t"))
    ctx = {"bot": AsyncMock(), "sessionmaker": sm, "settings": ST, "transcripts": transcripts,
           "llm": FakeRouter(by_plan={"owner": owner_llm, "free": free_llm, "premium": free_llm},
                             ranks={"owner": 3, "free": 1, "premium": 1})}

    m = msg("/tester 2", uid=1)
    await admin.tester_cmd(m, NS(args="2"), CLOSED, sm)
    assert "Тестовые аккаунты: <code>2</code>" in m.answer.await_args.args[0]
    async with sm() as s:
        assert await runtime.is_allowed(s, CLOSED, 2) and await runtime.is_tester(s, 2)
        assert (await plans.plan_for(s, ST, 2)).key == "free"               # лимиты — как у бесплатного
        assert await plans.llm_key_for(s, ST, 2) == "owner"                  # а модель — ваша
        await limits.reserve(s, ST, 2, "summary", VID)
        job = await repo.create_job(s, 2, VID)
        await s.commit()
    await tasks.process_youtube(ctx, job_id=job.id, user_id=2, chat_id=10, video_id=VID, status_message_id=5)
    assert (owner_llm.calls, free_llm.calls) == (1, 0)
    assert ctx["bot"].send_rich_message.await_count == 1                     # конспект пришёл

    for i in range(ST.free_summaries - 1):                                      # лимит у тестового настоящий
        await handlers.summary_cb(cb(f"s:{i:011d}", uid=2), ST, sm, AsyncMock())
    c = cb(f"s:{'n' * 11}", uid=2)
    await handlers.summary_cb(c, ST, sm, AsyncMock())
    assert "закончились" in c.message.answer.await_args.args[0]

    m = msg("/tester", uid=1)                                                # список
    await admin.tester_cmd(m, NS(args=None), CLOSED, sm)
    assert "<code>2</code>" in m.answer.await_args.args[0]
    m = msg("/deny 2", uid=1)                                                # убрали доступ — и отметку тоже
    await admin.deny_cmd(m, NS(args="2"), CLOSED, sm)
    async with sm() as s:
        assert not await runtime.is_tester(s, 2) and await plans.llm_key_for(s, ST, 2) == "free"


async def test_owner_simulating_free_keeps_own_model(sm):
    async with sm() as s:
        await plans.simulate(s, 1, "free")
        assert (await plans.plan_for(s, ST, 1)).key == "free"
        assert await plans.llm_key_for(s, ST, 1) == "owner"
    m = msg("/tester 2", uid=3)                                              # не владелец — ничего
    await admin.tester_cmd(m, NS(args="2"), ST, sm)
    m.answer.assert_not_awaited()

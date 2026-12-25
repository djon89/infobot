"""Роль маркетолога: назначение, инструкция, ссылки и подарки кнопками, границы прав."""
import re
from datetime import datetime, timezone
from html.parser import HTMLParser
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import EditMessageText, SendMessage, SetMyCommands, DeleteMyCommands
from aiogram.types import CallbackQuery, Chat, Message, SharedUser, Update, User as TgUser, UsersShared

from app import campaigns, plans, runtime, texts
from app.bot.middlewares import AccessMiddleware
from app.config import Settings
from app.db.models import CampaignAuthor, Subscription, UserProfile
from tests.helpers import make_db

OWNER, MARK, NEW, OTHER = 1, 2, 3, 4
ST = Settings(bot_token="1:x", owner_ids=[OWNER], free_summaries=2, free_downloads=3)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(OWNER, MARK, OTHER))
    yield sm
    await engine.dispose()


class World:
    """Бот с настоящим диспетчером и роутерами; вместо Telegram — список того, что он отправил."""

    def __init__(self, sm, monkeypatch, settings=ST):
        from app.bot import admin, marketing, onboarding
        self.sm, self.sent, self.blocked, self.n = sm, [], set(), 0
        self.bot = Bot("1:x")
        world = self

        async def call(bot, method, request_timeout=None):
            if isinstance(method, SendMessage) and method.chat_id in world.blocked:
                raise TelegramForbiddenError(method=method, message="bot can't initiate conversation with a user")
            world.sent.append(method)
            if isinstance(method, SendMessage):
                return world.message(method.text, method.chat_id)
            return True
        monkeypatch.setattr(Bot, "__call__", call)
        monkeypatch.setattr(Bot, "me", AsyncMock(return_value=NS(username="seven_bot", first_name="7 идей")))
        self.dp = Dispatcher(settings=settings, sessionmaker=sm, arq=AsyncMock())
        for obs in (self.dp.message, self.dp.callback_query):
            obs.middleware(AccessMiddleware(settings))
        self.rest = []                       # что дошло до обычных обработчиков бота
        for r in (admin.router, marketing.router, onboarding.router):
            r._parent_router = None
        last = Router()                      # как в боте: «любой текст» — последним
        last.message.register(self._rest)
        self.dp.include_routers(admin.router, marketing.router, onboarding.router, last)

    async def _rest(self, m):
        self.rest.append(m.text)

    def message(self, text, uid, **kw):
        self.n += 1
        return Message(message_id=self.n, date=datetime.now(timezone.utc), chat=Chat(id=uid, type="private"),
                       from_user=TgUser(id=uid, is_bot=False, first_name=f"U{uid}", username=f"user{uid}"),
                       text=text, **kw)

    async def _feed(self, **kw):
        self.n += 1
        before = len(self.sent)
        await self.dp.feed_update(self.bot, Update(update_id=self.n, **kw))
        return [x for x in self.sent[before:] if isinstance(x, (SendMessage, EditMessageText))]

    async def say(self, text, uid, **kw):
        return await self._feed(message=self.message(text, uid, **kw))

    async def press(self, data, uid, on=None):
        """Нажать кнопку под сообщением on (отправленным ранее ботом)."""
        text = plain(on.text) if on else "сообщение"
        return await self._feed(callback_query=CallbackQuery(
            id=str(self.n), chat_instance="x", data=data, message=self.message(text, uid),
            from_user=TgUser(id=uid, is_bot=False, first_name=f"U{uid}", username=f"user{uid}")))


def plain(t):
    from html import unescape
    return unescape(re.sub(r"<[^>]+>", "", t))


def button(method, label):
    return next(b for row in method.reply_markup.inline_keyboard for b in row if label in b.text)


def plus_for(ed, label):
    """Кнопка «➕» в строке мастера с этой подписью."""
    return next(row[2] for row in ed.reply_markup.inline_keyboard if len(row) == 3 and label in row[1].text)


@pytest.fixture
def w(sm, monkeypatch):
    return World(sm, monkeypatch)


async def appoint(w, uid=MARK):
    out = await w.say(f"/marketer {uid}", OWNER)
    w.sent.clear()
    return out


async def test_appointing_sends_guide_to_both(w, sm):
    out = await w.say("/marketer @user2", OWNER)
    to_mark = [x for x in out if x.chat_id == MARK]
    to_owner = [x for x in out if x.chat_id == OWNER]
    assert len(to_mark) == 1 and "Вы — маркетолог бота «7 идей»" in to_mark[0].text
    assert "Назначен маркетолог" in to_owner[0].text and "Инструкция отправлена" in to_owner[0].text
    assert "Копия инструкции" in to_owner[1].text and to_mark[0].text in to_owner[1].text
    menu = next(x for x in w.sent if isinstance(x, SetMyCommands))
    assert menu.scope.chat_id == MARK and [c.command for c in menu.commands[:2]] == ["marketing", "links"]
    async with sm() as s:
        assert await runtime.marketer_ids(s) == [MARK]


async def test_picked_from_contacts_before_first_start(w, sm):
    """Человек ещё не запускал бота: владелец получает ссылку, а инструкция уходит сразу после «Старт»."""
    w.blocked.add(NEW)
    ask = (await w.say("/marketer", OWNER))[0]
    req = ask.reply_markup.keyboard[0][0].request_users
    assert len(ask.reply_markup.keyboard) > 1                                    # обычное меню осталось
    out = await w._feed(message=w.message(None, OWNER, users_shared=UsersShared(
        request_id=req.request_id, users=[SharedUser(user_id=NEW, first_name="Анна")])))
    assert "Анна (<code>3</code>)" in out[0].text and "https://t.me/seven_bot?start=marketing" in out[0].text
    assert "Копия инструкции" in out[1].text

    w.blocked.clear()
    out = await w.say("/start marketing", NEW)
    assert any(x.chat_id == NEW and "Вы — маркетолог" in x.text for x in out)
    assert any(x.chat_id == OWNER and "получил инструкцию" in x.text for x in out)
    async with sm() as s:
        assert (await s.get(UserProfile, NEW)).source is None                     # не источник рекламы
    assert not any("Вы — маркетолог" in x.text for x in await w.say("/start", NEW))      # второй раз не присылаем


async def test_marketer_makes_link_with_buttons_and_newcomer_gets_gift(w, sm):
    await appoint(w)
    panel = (await w.say("/marketing", MARK))[0]
    assert "Где вы её разместите" in (await w.press(button(panel, "Новая ссылка").callback_data, MARK))[0].text
    ed = (await w.say("Канал <Ивана>", MARK))[0]
    assert "📍 Канал &lt;Ивана&gt;" in ed.text and "без подарков" in ed.text
    ed = (await w.press(button(ed, "5 + 5").callback_data, MARK, ed))[0]
    assert "5 конспектов и 5 скачиваний на 14 дней" in ed.text and button(ed, "• 🎁 5 + 5")
    plus = plus_for(ed, "Премиум")
    ed = (await w.press(plus.callback_data, MARK, ed))[0]
    assert "⭐ Премиум 1 день" in ed.text and "Канал &lt;Ивана&gt;" in ed.text
    out = await w.press(button(ed, "Создать").callback_data, MARK, ed)
    done = next(x for x in out if isinstance(x, EditMessageText))
    assert "https://t.me/seven_bot?start=c_kanal-ivana" in done.text
    assert button(done, "Скопировать").copy_text.text == "https://t.me/seven_bot?start=c_kanal-ivana"
    told = next(x for x in out if isinstance(x, SendMessage) and x.chat_id == OWNER)
    assert "Новая рекламная ссылка от маркетолога @user2" in told.text and button(told, "Выключить подарки")

    see = await w.press(button(done, "Как увидит").callback_data, MARK, done)
    assert "5 конспектов и 5 скачиваний" in see[1].text and "Премиум уже включён" in see[1].text
    async with sm() as s:
        assert await s.get(Subscription, MARK) is None                            # посмотрел — не получил

    await w.say("/start c_kanal-ivana", NEW)
    async with sm() as s:
        assert (await plans.plan_for(s, ST, NEW)).key == "premium"
        assert (await s.get(UserProfile, NEW)).source == "c_kanal-ivana"
    text = (await w.say("/links", MARK))[0].text
    assert "пришли 1 → пользуются 0 → оплатили 0" in text

    await w.press(button(told, "Выключить подарки").callback_data, OWNER, told)    # владелец остановил акцию
    async with sm() as s:
        assert not (await campaigns.get(s, "kanal-ivana")).active


async def test_marketer_sees_only_own_links_and_nothing_of_owner(w, sm):
    await w.say("/link new secret premium=7 Личная", OWNER)
    await appoint(w)
    assert "Пока ни одной" in (await w.say("/links", MARK))[0].text
    async with sm() as s:
        cid = (await campaigns.get(s, "secret")).id
    assert await w.press(f"mk:off:{cid}", MARK) == []
    assert "Не нашёл" in (await w.say("/link off secret", MARK))[0].text
    async with sm() as s:
        assert (await campaigns.get(s, "secret")).active
    for cmd in ("/admin", "/set free_summaries 99", "/grant 2 30", "/marketer 4", "/stats", "/costs", "/pulse"):
        assert await w.say(cmd, MARK) == [], cmd
    await w.say("/link new mine Моя", MARK)
    text = (await w.say("/links", OWNER))[0].text
    assert "Личная" in text and "Моя" in text and "👤 @user2" in text               # владелец видит всё и чьё это
    assert "👤" not in (await w.say("/links", MARK))[0].text
    for uid in (OTHER,):                                                           # обычный человек — ничего
        assert await w.say("/links", uid) == [] and await w.say("/marketing", uid) == []
        assert await w.press("mk:new", uid) == [] and await w.press("mk:ok:5.5.14.7", uid) == []


async def test_gift_limits_hold_for_buttons_command_and_forged_data(w, sm):
    await appoint(w)
    assert "не больше 30 дней Премиума" in (await w.say("/link new big premium=60", MARK))[0].text
    await w.press("mk:new", MARK)
    ed = (await w.say("Блог", MARK))[0]
    for bad in ("0.0.14.365", "9999.0.14.0", "-5.0.14.0", "1.1.0.0", "1.2", "a.b.c.d", ""):
        await w.press(f"mk:ok:{bad}", MARK, ed)
    async with sm() as s:
        assert await campaigns.all_(s) == []
    for _ in range(20):                                                            # «➕» упирается в предел
        plus = plus_for(ed, "Премиум")
        ed = (await w.press(plus.callback_data, MARK, ed))[0]
    assert "Премиум 30 дней" in ed.text
    await w.say("/set marketer_premium_days 7", OWNER)
    await w.press("mk:ok:0.0.14.14", MARK, ed)
    async with sm() as s:
        assert await campaigns.all_(s) == []
    await w.say("/link new big premium=60 Большая", OWNER)                         # у владельца пределов нет
    async with sm() as s:
        assert (await campaigns.get(s, "big")).premium_days == 60


async def test_changing_mind_does_not_break_the_bot(w):
    """Вместо названия — ссылка на видео, кнопка меню или команда: это не название, бот работает как обычно."""
    await appoint(w)
    for text in ("https://youtu.be/dQw4w9WgXcQ", "📚 Библиотека", "/library"):
        await w.press("mk:new", MARK)
        assert await w.say(text, MARK) == []
        assert w.rest.pop() == text
        await w.say("просто текст", MARK)
        assert w.rest.pop() == "просто текст"                                      # ожидание названия снято
    await w.press("mk:new", MARK)
    assert "Реклама и акции" in (await w.say("/marketing", MARK))[0].text


async def test_utm_and_same_link_for_another_place(w, sm):
    await appoint(w)
    await w.press("mk:new", MARK)
    ed = (await w.say("https://t.me/seven_bot?utm_source=vk&utm_medium=cpc&utm_campaign=%D0%9D%D0%93", MARK))[0]
    assert "📍 vk / cpc / НГ" in ed.text
    await w.press("mk:ok:0.10.30.3", MARK, ed)
    async with sm() as s:
        c = await campaigns.get(s, "vk-cpc-ng")
        assert (c.downloads, c.bonus_days, c.premium_days) == (10, 30, 3)
        assert (await s.get(CampaignAuthor, c.id)).user_id == MARK
    ask = (await w.press(f"mk:same:{c.id}", MARK))[0]
    assert "Подарок будет как у" in ask.text
    ed = (await w.say("vk / cpc / НГ", MARK))[0]
    assert "10 скачиваний на 30 дней · ⭐ Премиум 3 дня" in ed.text
    await w.press(button(ed, "Создать").callback_data, MARK, ed)
    async with sm() as s:
        assert await campaigns.get(s, "vk-cpc-ng-2")                               # то же название — другой код
    assert campaigns.utm_name("utm_source=vk utm_campaign=ny") == "vk / ny" and campaigns.utm_name("Канал") is None


async def test_role_removed(w, sm):
    await appoint(w)
    await w.say("/link new mine premium=3 Моя", MARK)
    assert "снята" in (await w.say("/marketer off 2", OWNER))[0].text
    assert any(isinstance(x, DeleteMyCommands) and x.scope.chat_id == MARK for x in w.sent)
    assert await w.say("/marketing", MARK) == []
    async with sm() as s:
        assert (await campaigns.get(s, "mine")).active                             # ссылка работает дальше
    await appoint(w)
    assert "Моя" in (await w.say("/links", MARK))[0].text
    await w.say("/deny 2", OWNER)
    async with sm() as s:
        assert await runtime.marketer_ids(s) == []


async def test_marketer_can_enter_closed_bot(sm, monkeypatch):
    w = World(sm, monkeypatch, ST.model_copy(update={"access_mode": "allowlist"}))
    assert "закрытом режиме" in (await w.say("/marketing", MARK))[0].text
    await appoint(w)
    assert "Реклама и акции" in (await w.say("/marketing", MARK))[0].text


async def test_guide_is_valid_and_fits(sm):
    class Check(HTMLParser):
        stack: list = []

        def handle_starttag(self, tag, attrs):
            assert tag in ("b", "i", "code", "a")
            self.stack.append(tag)

        def handle_endtag(self, tag):
            assert self.stack.pop() == tag
    async with sm() as s:
        rt = await runtime.load(s, ST)
    text = "📘 <b>Копия инструкции маркетолога</b>\n\n" + texts.marketer_guide("7 идей", rt, campaigns.marketer_caps(rt))
    p = Check()
    p.feed(text)
    assert not p.stack and len(plain(text)) < 4000
    print(plain(text))

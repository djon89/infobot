"""Бот в чужих чатах: inline-режим «@бот ссылка» и гостевой режим (позвали через @ там, где бота нет)."""
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import AnswerInlineQuery
from aiogram.types import (CallbackQuery, Chat, ChosenInlineResult, InlineQuery, InputRichMessageContent,
                           InputTextMessageContent, Message, MessageEntity, User)

from app import library, limits, referrals
from app.bot import inline
from app.bot.middlewares import AccessMiddleware
from app.config import DOWNLOAD_QUEUE, Settings
from app.db import repo
from app.db.models import Job, Video, VideoFile
from app.services.downloader import DownloadedFile
from app.worker import inline_tasks
from tests.fixtures_summary import SUMMARY
from tests.helpers import FakeRouter, make_db

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=2)
VID = "dQw4w9WgXcQ"
LINK = f"https://youtu.be/{VID}"


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def named_bot():
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=User(id=99, is_bot=True, first_name="7 идей", username="seven_ideas_bot"))
    bot.answer_guest_query.return_value = MagicMock(inline_message_id="GUEST1")
    return bot


def person(uid=2):
    return User(id=uid, is_bot=False, first_name="Аня", username=f"user{uid}")


def iq(text: str, bot, uid=2) -> InlineQuery:
    return InlineQuery(id="q1", from_user=person(uid), query=text, offset="").as_(bot)


def answered(bot) -> AnswerInlineQuery:
    calls = [c.args[0] for c in bot.await_args_list if isinstance(c.args[0], AnswerInlineQuery)]
    return calls[-1]


def guest(text: str, bot, reply: str | None = None, entities=None) -> Message:
    chat = Chat(id=-100, type="supergroup", title="Друзья")
    rep = Message(message_id=1, date=int(time.time()), chat=chat, from_user=person(3), text=reply) if reply else None
    return Message(message_id=2, date=int(time.time()), chat=chat, from_user=person(2), text=text, entities=entities,
                   reply_to_message=rep, guest_query_id="GQ").as_(bot)


async def _video(sm, summary=True, file_quality=None):
    async with sm() as s:
        s.add(Video(id=VID, title="Сон и спорт", author="Канал", language="en", is_generated=True,
                    segments=[[0, "hello"], [61, "world"]],
                    summary=json.dumps(SUMMARY, ensure_ascii=False) if summary else None))
        if file_quality:
            s.add(VideoFile(video_id=VID, quality=file_quality, audio="orig", is_audio=False, size=30 * 2**20,
                            file_id="FILEID"))
        await s.commit()


# ---------- что в сообщении ----------

def test_links_and_wishes():
    bot = AsyncMock()
    assert inline.links_in(guest("@seven_ideas_bot", bot, reply=f"глянь {LINK}")) == [VID]       # ответ на ссылку
    ent = [MessageEntity(type="text_link", offset=0, length=3, url=LINK)]
    assert inline.links_in(guest("вот", bot, entities=ent)) == [VID]                              # ссылка под словом
    assert inline.links_in(guest("@seven_ideas_bot привет", bot)) == []
    assert inline.wanted("@seven_ideas_bot конспект пожалуйста") == "s"
    assert inline.wanted("@seven_ideas_bot скачай") == "d" and inline.wanted("кратко о чём видео?") == "s"
    assert inline.wanted(f"@video_bot {LINK}") is None                                            # «видео» в имени — не просьба


# ---------- inline-режим ----------

async def test_inline_query_offers_summary_and_video(sm):
    await _video(sm, summary=False)
    bot = named_bot()
    await inline.inline_query(iq(f"глянь {LINK}", bot), ST, sm, None)
    a = answered(bot)
    assert [r.id for r in a.results] == [f"s:{VID}", f"d:{VID}:360:orig"] and a.is_personal
    assert "Делаю конспект видео «Сон и спорт»" in a.results[0].input_message_content.message_text
    assert a.results[0].reply_markup.inline_keyboard[0][0].callback_data == "noop"   # кнопка нужна, чтобы потом править
    assert a.results[1].title == "⬇️ Видео 360p" and a.button.start_parameter == "inline"


async def test_inline_query_ready_summary_and_file(sm):
    await _video(sm, file_quality="360")
    bot = named_bot()
    await inline.inline_query(iq(LINK, bot), ST, sm, None)
    summary, video = answered(bot).results
    assert summary.id == f"cs:{VID}" and isinstance(summary.input_message_content, InputRichMessageContent)
    blocks = summary.input_message_content.rich_message.blocks
    assert blocks[0].type == "heading" and not any(b.type == "photo" for b in blocks)      # без обложки
    urls = [b.url for row in summary.reply_markup.inline_keyboard for b in row if b.url]
    assert urls == [f"https://t.me/seven_ideas_bot?start=sum_{VID}_{referrals.code_for(2)}"]                     # приглашение от того, кто поделился
    sw = [b.switch_inline_query_current_chat for row in summary.reply_markup.inline_keyboard for b in row]
    assert LINK in sw                                                                       # «Видео сюда» — новым сообщением
    assert video.id == f"cv:{VID}:360:orig" and video.video_file_id == "FILEID" and video.title.startswith("⚡")
    assert f"start={referrals.code_for(2)}" in video.caption and "Сон и спорт" in video.caption


async def test_inline_rich_rejected_falls_back_to_text(sm):
    await _video(sm)
    bot = named_bot()

    async def call(method, *a, **k):
        if isinstance(method, AnswerInlineQuery) and any(
                isinstance(getattr(r, "input_message_content", None), InputRichMessageContent) for r in method.results):
            raise TelegramBadRequest(method=method, message="RICH_MESSAGE_INVALID")
        return True
    bot.side_effect = call
    await inline.inline_query(iq(LINK, bot), ST, sm, None)
    content = answered(bot).results[0].input_message_content
    assert isinstance(content, InputTextMessageContent) and "Сон важнее" in content.message_text


async def test_empty_query_shares_recent_summaries(sm):
    await _video(sm)
    async with sm() as s:
        await library.mark(s, 2, VID, "summary")
        await s.commit()
    bot = named_bot()
    await inline.inline_query(iq("", bot), ST, sm, None)
    assert [r.id for r in answered(bot).results] == [f"cs:{VID}"]
    bot = named_bot()
    await inline.inline_query(iq("", bot, uid=1), ST, sm, None)                            # у другого — своя библиотека
    assert answered(bot).results == []


async def test_inline_limit_reached(sm):
    async with sm() as s:
        for i in range(ST.free_summaries):
            assert await limits.reserve(s, ST, 2, "summary", f"other{i:06d}") is None
            await repo.create_job(s, 2, f"other{i:06d}")
        await s.commit()
    bot = named_bot()
    await inline.inline_query(iq(LINK, bot), ST, sm, None)
    res = answered(bot).results                                                             # конспектов нет, скачать — можно
    assert [r.id for r in res] == [f"lim:s:{VID}", f"d:{VID}:360:orig"]
    assert "Лимит конспектов" in res[0].title and "лимит конспектов" in res[0].input_message_content.message_text


async def test_chosen_results_start_jobs_or_count_use(sm):
    await _video(sm, summary=False)
    bot, arq = named_bot(), AsyncMock()
    r = ChosenInlineResult(result_id=f"s:{VID}", from_user=person(), query=LINK, inline_message_id="IM1").as_(bot)
    await inline.chosen(r, ST, sm, arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "inline_summary" and a.kwargs["inline_message_id"] == "IM1" and a.kwargs["video_id"] == VID
    r = ChosenInlineResult(result_id=f"d:{VID}:360:orig", from_user=person(), query=LINK, inline_message_id="IM2").as_(bot)
    await inline.chosen(r, ST, sm, arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "inline_download" and a.kwargs["_queue_name"] == DOWNLOAD_QUEUE and a.kwargs["quality"] == "360"
    async with sm() as s:
        assert (await limits.usage(s, ST, 2)).used == {"summary": 1, "download": 1, "transcript": 0}

    r = ChosenInlineResult(result_id=f"cs:{'z' * 11}", from_user=person(), query="", inline_message_id=None).as_(bot)
    async with sm() as s:
        s.add(Video(id="z" * 11, title="Z", summary=json.dumps(SUMMARY)))
        await s.commit()
    await inline.chosen(r, ST, sm, arq)                                                     # готовый конспект ушёл в чат
    async with sm() as s:
        assert (await limits.usage(s, ST, 2)).used["summary"] == 2
        assert (await library.marks_for(s, 2, ["z" * 11]))["z" * 11] == {"summary": None}


# ---------- кнопки карточки и гостевой режим ----------

def tap(data: str, bot, uid=2) -> CallbackQuery:
    return CallbackQuery(id="c1", from_user=person(uid), chat_instance="ci", data=data,
                         inline_message_id="IMSG").as_(bot)


async def test_card_buttons_edit_inline_message(sm):
    await _video(sm)
    bot, arq = named_bot(), AsyncMock()
    await inline.inline_button(tap(f"ig:s:{VID}", bot), ST, sm, arq)                       # конспект готов — сразу
    e = bot.edit_message_text.await_args.kwargs
    assert e["inline_message_id"] == "IMSG" and e["rich_message"].blocks[0].type == "heading"
    await inline.inline_button(tap(f"ig:d:{VID}", bot), ST, sm, arq)                       # файла нет — в очередь
    assert "Скачиваю видео «Сон и спорт»" in bot.edit_message_text.await_args.args[0]
    assert arq.enqueue_job.await_args.args[0] == "inline_download"

    async with sm() as s:                                                                    # у нажавшего лимит кончился
        for i in range(ST.free_summaries):
            await limits.reserve(s, ST, 2, "summary", f"other{i:06d}")
            await repo.create_job(s, 2, f"other{i:06d}")
        s.add(Video(id="n" * 11, title="Новое", summary=json.dumps(SUMMARY)))
        await s.commit()
    edits = bot.edit_message_text.await_count
    await inline.inline_button(tap(f"ig:s:{'n' * 11}", bot), ST, sm, arq)
    assert bot.edit_message_text.await_count == edits                                       # общее сообщение не трогаем
    alert = [c.args[0] for c in bot.await_args_list if type(c.args[0]).__name__ == "AnswerCallbackQuery"][-1]
    assert alert.show_alert and "лимит конспектов" in alert.text


async def test_guest_mode(sm):
    await _video(sm)
    bot, arq = named_bot(), AsyncMock()
    await inline.guest_message(guest("@seven_ideas_bot что это?", bot), ST, sm, arq)          # нет ссылки
    assert bot.answer_guest_query.await_args.kwargs["result"].id == "help"

    await inline.guest_message(guest("@seven_ideas_bot", bot, reply=LINK), ST, sm, arq)      # ответом на ссылку — карточка
    r = bot.answer_guest_query.await_args.kwargs["result"]
    assert r.id == f"card:{VID}" and "Сон и спорт" in r.input_message_content.message_text
    assert [b.callback_data for row in r.reply_markup.inline_keyboard for b in row][:2] == [f"ig:s:{VID}", f"ig:d:{VID}"]

    await inline.guest_message(guest(f"@seven_ideas_bot конспект {LINK}", bot), ST, sm, arq)  # готовый конспект — сразу
    r = bot.answer_guest_query.await_args.kwargs["result"]
    assert r.id == f"cs:{VID}" and isinstance(r.input_message_content, InputRichMessageContent)

    await inline.guest_message(guest("@seven_ideas_bot скачай", bot, reply=LINK), ST, sm, arq)   # файла нет — «⏳» и задача
    r = bot.answer_guest_query.await_args.kwargs["result"]
    assert r.id.startswith(f"d:{VID}") and "Скачиваю" in r.input_message_content.message_text
    assert arq.enqueue_job.await_args.kwargs["inline_message_id"] == "GUEST1"


async def test_closed_bot_answers_politely(sm):
    closed = Settings(bot_token="1:x", owner_ids=[1], access_mode="allowlist")
    mw, handler = AccessMiddleware(closed), AsyncMock()
    bot = named_bot()
    q = iq(LINK, bot)
    await mw(handler, q, {"sessionmaker": sm})
    assert not handler.await_count and answered(bot).button.text == "Бот пока в закрытом режиме"
    await mw(handler, guest(f"@seven_ideas_bot {LINK}", bot), {"sessionmaker": sm})
    assert bot.answer_guest_query.await_args.kwargs["result"].id == "closed" and not handler.await_count


# ---------- воркер: подменить «⏳» результатом ----------

class FakeLLM:
    name = "fake"

    async def complete_json(self, system, prompt, schema):
        import copy
        return copy.deepcopy(SUMMARY)


async def test_worker_inline_summary(sm):
    await _video(sm, summary=False)
    bot = named_bot()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": FakeRouter(FakeLLM()), "transcripts": MagicMock()}
    async with sm() as s:
        job = await repo.create_job(s, 2, VID)
        await s.commit()
    await inline_tasks.inline_summary(ctx, job_id=job.id, user_id=2, video_id=VID, inline_message_id="IM")
    last = bot.edit_message_text.await_args.kwargs
    assert last["inline_message_id"] == "IM" and last["rich_message"].blocks[0].text.startswith("Сон важнее")
    async with sm() as s:
        assert (await s.get(Job, job.id)).status == "done"
        assert "summary" in (await library.marks_for(s, 2, [VID]))[VID]


async def test_worker_inline_download(sm, tmp_path):
    await _video(sm)
    p = tmp_path / "v.mp4"

    async def download(video_id, quality, audio, on_progress=None):
        p.write_bytes(b"x" * 1000)
        return DownloadedFile(str(p), False, "Сон и спорт", 60, 640, 360, 1000)
    bot = named_bot()
    calls = []

    async def send_video(chat_id, media, **kw):
        calls.append(chat_id)
        if chat_id == 2:                                                     # человек не запускал бота
            raise TelegramForbiddenError(method=MagicMock(), message="bot can't initiate conversation")
        return MagicMock(video=MagicMock(file_id="NEWFILE"), message_id=555)
    bot.send_video.side_effect = send_video
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "downloader": MagicMock(download=download), "redis": None}
    async with sm() as s:
        job = await repo.create_job(s, 2, f"{VID}:360:orig", kind="youtube_video")
        await s.commit()
    await inline_tasks.inline_download(ctx, job_id=job.id, user_id=2, video_id=VID, quality="360", audio="orig",
                                       inline_message_id="IM")
    assert calls == [2, 1]                                                    # личка человека → владельцу
    assert bot.delete_message.await_args.args == (1, 555)                     # служебное сообщение убрали
    media = bot.edit_message_media.await_args.kwargs
    assert media["inline_message_id"] == "IM" and media["media"].media == "NEWFILE"
    assert f"start={referrals.code_for(2)}" in media["media"].caption
    async with sm() as s:
        assert (await s.get(Job, job.id)).status == "done"
        assert (await repo.find_video_file(s, VID, "360", "orig")).file_id == "NEWFILE"   # в следующий раз — мгновенно

    async with sm() as s:
        job2 = await repo.create_job(s, 2, f"{VID}:360:orig", kind="youtube_video")
        await s.commit()
    await inline_tasks.inline_download(ctx, job_id=job2.id, user_id=2, video_id=VID, quality="360", audio="orig",
                                       inline_message_id="IM2")
    assert calls == [2, 1] and bot.edit_message_media.await_args.kwargs["media"].media == "NEWFILE"


async def test_worker_inline_download_too_big(sm, tmp_path, monkeypatch):
    monkeypatch.setattr(Settings, "max_upload_bytes", property(lambda self: 10))
    p = tmp_path / "v.mp4"

    async def download(video_id, quality, audio, on_progress=None):
        p.write_bytes(b"x" * 1000)
        return DownloadedFile(str(p), False, "Т", 60, 640, 360, 1000)
    bot = named_bot()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "downloader": MagicMock(download=download), "redis": None}
    async with sm() as s:
        job = await repo.create_job(s, 2, f"{VID}:360:orig", kind="youtube_video")
        await s.commit()
    await inline_tasks.inline_download(ctx, job_id=job.id, user_id=2, video_id=VID, quality="360", audio="orig",
                                       inline_message_id="IM")
    assert "в одно сообщение не поместится" in bot.edit_message_text.await_args.args[0]
    async with sm() as s:
        assert (await s.get(Job, job.id)).status == "failed"                  # лимит не потрачен
    assert not (tmp_path / "v.mp4").exists()


async def test_inline_enabled_even_if_guest_mode_is_refused(sm, caplog):
    """Telegram не даёт гостевой режим ботам без имени с Fragment — inline всё равно включаем, тревогу не шлём."""
    import logging
    from aiogram.methods import SetMySettings
    from app.bot import elsewhere
    bot = AsyncMock()

    async def settings_call(**kw):
        if kw.get("supports_guest_queries"):
            raise TelegramBadRequest(method=SetMySettings(**kw),
                                     message="Bad Request: BOT_GUESTCHAT_FRAGMENT_USERNAME_REQUIRED")
        return True
    bot.set_my_settings.side_effect = settings_call
    with caplog.at_level(logging.WARNING):
        inline_ok, guest = await elsewhere.enable(bot, sm)
    calls = [c.kwargs for c in bot.set_my_settings.await_args_list]
    assert calls[0]["supports_inline_queries"] is True and calls[0]["inline_feedback_share_denominator"] == 1
    assert "supports_guest_queries" not in calls[0]                          # отдельными запросами
    assert inline_ok and "FRAGMENT_USERNAME_REQUIRED" in guest
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]      # без «🚨 Ошибка» владельцу

    from types import SimpleNamespace as NS
    from app.bot import admin
    bot.get_me.return_value = NS(supports_inline_queries=True, supports_guest_queries=False)
    async with sm() as s:
        text, _ = await admin.admin_view(s, ST, 1, bot)
    assert "✅ «@бот ссылка» в любом чате работает" in text and "купленным на Fragment" in text


async def test_dispatcher_routes_guest_and_inline_updates(sm):
    """Как в боте: настоящий диспетчер aiogram доставляет гостевые и inline-обновления и запрашивает их у Telegram."""
    await _video(sm)
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.types import SentGuestMessage, Update
    from app.bot import handlers
    from tests.test_hardening import FakeSession

    class Session(FakeSession):
        async def make_request(self, bot, method, timeout=None):
            name = type(method).__name__
            if name == "GetMe":
                self.calls.append((name, method))
                return User(id=99, is_bot=True, first_name="7 идей", username="seven_ideas_bot")
            if name == "AnswerGuestQuery":
                self.calls.append((name, method))
                return SentGuestMessage(inline_message_id="G1")
            return await super().make_request(bot, method, timeout)
    session = Session()
    bot = Bot("1:x", session=session, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(settings=ST, sessionmaker=sm, arq=AsyncMock())
    for observer in (dp.message, dp.callback_query, dp.inline_query, dp.chosen_inline_result, dp.guest_message):
        observer.middleware(AccessMiddleware(ST))
    dp.include_routers(inline.router, handlers.router)
    assert {"guest_message", "inline_query", "chosen_inline_result", "callback_query"} <= set(dp.resolve_used_update_types())

    chat = Chat(id=-100, type="supergroup", title="Друзья")
    msg = Message(message_id=5, date=int(time.time()), chat=chat, from_user=person(), text=f"@seven_ideas_bot {LINK}",
                  guest_query_id="GQ")
    await dp.feed_update(bot, Update(update_id=1, guest_message=msg))
    sent = [m for n, m in session.calls if n == "AnswerGuestQuery"]
    assert sent and sent[0].guest_query_id == "GQ" and sent[0].result.id == f"card:{VID}"
    assert not [n for n, _ in session.calls if n == "SendMessage"]            # в чужой чат напрямую не пишем

    await dp.feed_update(bot, Update(update_id=2, inline_query=InlineQuery(id="q", from_user=person(), query=LINK,
                                                                           offset="")))
    assert [n for n, _ in session.calls].count("AnswerInlineQuery") == 1


async def test_admin_shows_whether_bot_works_in_other_chats(sm):
    from types import SimpleNamespace as NS
    from app.bot import admin
    bot = AsyncMock()
    bot.get_me.return_value = NS(supports_inline_queries=True, supports_guest_queries=False)
    async with sm() as s:
        text, _ = await admin.admin_view(s, ST, 1, bot)
    assert "✅ «@бот ссылка» в любом чате работает" in text
    assert "Вызов через @ там, где бота нет (гостевой режим), недоступен" in text
    bot.get_me.return_value = NS(supports_inline_queries=False, supports_guest_queries=False)
    async with sm() as s:
        text, _ = await admin.admin_view(s, ST, 1, bot)
    assert "«@бот ссылка» в чатах не включено" in text and "/setinline" in text
    bot.get_me.return_value = NS(supports_inline_queries=True, supports_guest_queries=True)
    async with sm() as s:
        text, _ = await admin.admin_view(s, ST, 1, bot)
    assert "✅ Бот в чужих чатах" in text

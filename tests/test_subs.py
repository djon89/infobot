from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, select

from app import digest as dg
from app.config import Settings
from app.db import repo
from app.db import subs_repo as sr
from app.db.models import DigestSettings, GoogleAccount, UserChannel
from app.db.session import init_db, make_engine, make_sessionmaker
from app.services.feeds import ChannelInfo, FeedEntry, extract_channel_ref, parse_channel_page, parse_feed
from app.services.google_yt import Pending
from app.worker import subs_tasks as st

CID = "UC" + "a" * 22
FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
 <title>Videos</title><author><name>Канал Тест</name></author>
 <entry><yt:videoId>vid00000001</yt:videoId><yt:channelId>{CID}</yt:channelId>
  <title>Первое &amp; видео</title><published>2026-11-20T10:00:00+00:00</published></entry>
 <entry><yt:videoId>vid00000002</yt:videoId><yt:channelId>{CID}</yt:channelId>
  <title>Второе</title><published>2026-11-21T10:00:00+00:00</published></entry>
</feed>"""


def test_channel_refs():
    assert extract_channel_ref("смотри https://www.youtube.com/@Veritasium/videos") == "https://www.youtube.com/@Veritasium"
    assert extract_channel_ref(f"youtube.com/channel/{CID}") == f"https://www.youtube.com/channel/{CID}"
    assert extract_channel_ref("https://youtube.com/c/Foo") == "https://www.youtube.com/c/Foo"
    assert extract_channel_ref("https://youtu.be/dQw4w9WgXcQ") is None


def test_parse_feed_and_page():
    es = parse_feed(FEED, CID)
    assert [e.video_id for e in es] == ["vid00000001", "vid00000002"]
    assert es[0].title == "Первое & видео" and es[0].published.tzinfo
    html = f'<meta property="og:title" content="Канал &amp; Ко"><meta itemprop="identifier" content="{CID}">'
    assert parse_channel_page(html) == ChannelInfo(CID, "Канал & Ко")


def _items(n):
    now = datetime.now(timezone.utc)
    return [(MagicMock(video_id=f"v{i:010d}", title=f"Видео <{i}>", published_at=now - timedelta(hours=i)),
             MagicMock(title="Канал")) for i in range(n)]


def test_render_digest_pages():
    text, kb = dg.render(_items(19), 0, 123)
    assert "19 шт." in text and "стр. 1/3" in text and "&lt;0&gt;" in text
    datas = [b.callback_data for row in kb.inline_keyboard for b in row]
    assert datas.count("noop") == 2 and "dg:123:1" in datas  # ◀️ неактивна на первой странице
    assert all(len(d.encode()) <= 64 for d in datas)
    assert sum(d.startswith("s:") for d in datas) == 8
    text3, _ = dg.render(_items(19), 2, 123)
    assert "<b>17.</b>" in text3 and "<b>19.</b>" in text3


class FakeFeeds:
    def __init__(self):
        self.entries = {CID: parse_feed(FEED, CID)}
        self.calls = 0

    async def resolve(self, url):
        return ChannelInfo(CID, "Канал Тест")

    async def uploads(self, cid):
        self.calls += 1
        return self.entries.get(cid, [])


@pytest.fixture
async def ctx():
    engine = make_engine("sqlite+aiosqlite:///:memory:")
    event.listen(engine.sync_engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
    await init_db(engine)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        await repo.upsert_user(s, MagicMock(id=1, username="u", first_name="U", language_code="ru"))
        await s.commit()
    bot = AsyncMock()
    yield {"bot": bot, "sessionmaker": sm, "settings": Settings(bot_token="1:x"), "feeds": FakeFeeds()}
    await engine.dispose()


def _rich(bot):
    """Блоки последнего rich-сообщения и клавиатура."""
    a = bot.send_rich_message.await_args
    return a.kwargs["rich_message"].blocks, a.kwargs["reply_markup"]


def _texts(blocks):
    import json
    return json.dumps([b.model_dump(mode="json", exclude_none=True, fallback=lambda _: None) for b in blocks], ensure_ascii=False)


async def test_follow_then_digest_only_new(ctx):
    await st.follow_channel(ctx, user_id=1, chat_id=1, channel_url="https://www.youtube.com/@x", status_message_id=5)
    assert "Слежу за каналом «Канал Тест»" in ctx["bot"].edit_message_text.await_args.args[0]
    blocks, kb = _rich(ctx["bot"])                   # отдельным постом — последние видео с обложками
    assert [b.type for b in blocks].count("photo") == 2 and "Второе" in _texts(blocks)
    assert "/sum_" in _texts(blocks) and "/dl_" in _texts(blocks)

    # курсор сводки — момент первой настройки: старые видео в сводку не попадут
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=6)
    assert "Новых видео нет" in ctx["bot"].edit_message_text.await_args.args[0]

    # вышло новое видео
    ctx["feeds"].entries[CID].append(FeedEntry("vid00000003", CID, "Свежак", datetime.now(timezone.utc)))
    async with ctx["sessionmaker"]() as s:
        for ch in await sr.user_channels(s, 1):
            ch.checked_at = None  # чтобы сводка перепроверила канал
        await s.commit()
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=7)
    blocks, kb = _rich(ctx["bot"])
    t = _texts(blocks)
    assert "Свежак" in t and "1 видео" in t and "Второе" not in t
    assert "📺 Канал Тест" in t and "/ch_" in t                   # чьё видео — над каждым, и «ещё видео канала»
    assert kb.inline_keyboard[0][0].callback_data == "s:vid00000003"

    # повторно — пусто
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=8)
    assert "Новых видео нет" in ctx["bot"].edit_message_text.await_args.args[0]


async def test_scheduled_digest_respects_hour(ctx):
    async with ctx["sessionmaker"]() as s:
        await sr.follow(s, 1, CID, "Канал Тест")
        ds = await sr.get_digest_settings(s, 1, "Europe/Moscow", 9)
        ds.cursor = datetime(2026, 1, 1, tzinfo=timezone.utc)
        ds.hour = (datetime.now(ZoneInfo("Europe/Moscow")).hour + 1) % 24  # не сейчас
        await s.commit()
    await st.send_due_digests(ctx)
    ctx["bot"].send_rich_message.assert_not_awaited()

    async with ctx["sessionmaker"]() as s:
        (await s.get(DigestSettings, 1)).hour = datetime.now(ZoneInfo("Europe/Moscow")).hour
        await s.commit()
    await st.send_due_digests(ctx)
    assert "2 видео" in _texts(_rich(ctx["bot"])[0])
    await st.send_due_digests(ctx)  # второй раз в тот же день — не шлём
    assert ctx["bot"].send_rich_message.await_count == 1


class FakeGoogle:
    def __init__(self, subs):
        self.subs, self.polls = subs, 0

    async def start_device_flow(self):
        return {"device_code": "dc", "user_code": "ABCD-EFGH", "verification_url": "https://www.google.com/device",
                "expires_in": 60, "interval": 0}

    async def poll_token(self, code):
        self.polls += 1
        if self.polls == 1:
            raise Pending()
        return {"access_token": "at", "refresh_token": "rt"}

    async def refresh(self, rt):
        return "at2"

    async def subscriptions(self, at):
        return self.subs


async def test_import_and_sync_youtube(ctx):
    ctx["settings"] = Settings(bot_token="1:x", google_client_id="id", google_client_secret="sec")
    other = "UC" + "b" * 22
    ctx["google"] = FakeGoogle([(CID, "Канал Тест"), (other, "Другой")])
    await st.import_youtube(ctx, user_id=1, chat_id=1, status_message_id=5)
    texts = [c.args[0] for c in ctx["bot"].edit_message_text.await_args_list]
    assert "ABCD-EFGH" in texts[0] and "новых в боте: 2" in texts[-1]
    async with ctx["sessionmaker"]() as s:
        assert (await s.get(GoogleAccount, 1)).refresh_token == "rt"
        await sr.follow(s, 1, "UC" + "c" * 22, "Ручной")  # добавлен вручную — синхронизация не трогает
        await s.commit()

    ctx["google"].subs = [(CID, "Канал Тест")]  # отписался на YouTube от «Другой»
    await st.sync_youtube_subs(ctx)
    async with ctx["sessionmaker"]() as s:
        ids = set((await s.execute(select(UserChannel.channel_id).where(UserChannel.user_id == 1))).scalars())
    assert ids == {CID, "UC" + "c" * 22}


async def test_import_without_keys(ctx):
    await st.import_youtube(ctx, user_id=1, chat_id=1, status_message_id=5)
    assert "пока недоступно" in ctx["bot"].edit_message_text.await_args.args[0]       # человеку — без «ключей»
    ctx["settings"] = Settings(bot_token="1:x", owner_ids=[1])
    await st.import_youtube(ctx, user_id=1, chat_id=1, status_message_id=5)
    assert "TVs and Limited Input devices" in ctx["bot"].edit_message_text.await_args.args[0]   # владельцу — инструкция


async def test_import_command_and_button_without_keys():
    from app.bot import handlers
    from tests.helpers import cb, make_db, msg
    engine, sm = await make_db(users=(1, 2))
    try:
        arq = AsyncMock()
        m = msg("/import", uid=2)
        await handlers.import_cmd(m, Settings(bot_token="1:x", owner_ids=[1]), sm, arq)
        assert "пока недоступно" in m.answer.await_args.args[0]
        arq.enqueue_job.assert_not_awaited()                                # в очередь не ставим — сразу отвечаем
        c = cb("yti", uid=2)
        keys = Settings(bot_token="1:x", google_client_id="id", google_client_secret="sec")
        await handlers.import_cb(c, keys, sm, arq)
        assert arq.enqueue_job.await_args.args[0] == "import_youtube" and arq.enqueue_job.await_args.kwargs["user_id"] == 2
    finally:
        await engine.dispose()


def test_channels_list_offers_youtube_only_when_possible():
    text, kb = dg.render_channels([], 0)
    assert "Пришлите ссылку на канал" in text and "YouTube —" not in text and kb is None
    text, kb = dg.render_channels([], 0, offer_youtube=True)
    assert "подключите свой YouTube" in text and kb.inline_keyboard[0][0].callback_data == "yti"
    ch = MagicMock(id=CID, title="Канал Тест")
    text, kb = dg.render_channels([ch], 0, offer_youtube=True)
    assert "просто пришлите ссылку" in text and "подключите свой YouTube" in text
    assert kb.inline_keyboard[-1][0].text == "🔗 Подключить YouTube"
    text, kb = dg.render_channels([ch], 0)
    assert "подключите свой YouTube" not in text and all(b.callback_data != "yti" for r in kb.inline_keyboard for b in r)


async def test_digest_suggests_more_channels_and_youtube(ctx):
    ctx["settings"] = Settings(bot_token="1:x", google_client_id="id", google_client_secret="sec")
    async with ctx["sessionmaker"]() as s:
        await sr.follow(s, 1, CID, "Канал Тест")
        (await sr.get_digest_settings(s, 1, "Europe/Moscow", 9)).cursor = datetime(2026, 11, 1, tzinfo=timezone.utc)
        await s.commit()
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=6)
    blocks, kb = _rich(ctx["bot"])
    t = _texts(blocks)
    assert "Хотите больше каналов? Пришлите ссылку" in t and "подключите свой YouTube" in t
    assert kb.inline_keyboard[-1][0].callback_data == "yti"
    async with ctx["sessionmaker"]() as s:                       # YouTube уже подключён — не предлагаем
        s.add(GoogleAccount(user_id=1, refresh_token="r"))
        (await s.get(DigestSettings, 1)).cursor = datetime(2026, 11, 1, tzinfo=timezone.utc)
        await s.commit()
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=7)
    blocks, kb = _rich(ctx["bot"])
    assert "Хотите больше каналов?" in _texts(blocks) and "подключите свой YouTube" not in _texts(blocks)
    assert all(b.callback_data != "yti" for r in kb.inline_keyboard for b in r)


# ---------- «Ещё видео канала» и понятная сводка ----------

async def test_more_videos_of_channel_without_following(ctx, monkeypatch):
    monkeypatch.setattr(st, "channel_url_for_video", AsyncMock(return_value=f"https://www.youtube.com/channel/{CID}"))
    await st.follow_channel(ctx, user_id=1, chat_id=1, video_id="vid00000001", status_message_id=5, follow=False)
    e = ctx["bot"].edit_message_text.await_args                         # «🔎 Ищу канал…» превращается в список
    blocks, kb = e.kwargs["rich_message"].blocks, e.kwargs["reply_markup"]
    t = _texts(blocks)
    assert "📺 Канал Тест" in t and "Второе" in t                       # сразу список видео канала
    assert not any("Слежу" in str(c.args) for c in ctx["bot"].edit_message_text.await_args_list)
    assert any(b.callback_data.startswith("fc:") for row in kb.inline_keyboard for b in row)   # подписаться — по желанию
    async with ctx["sessionmaker"]() as s:
        assert not await sr.is_following(s, 1, CID)


async def test_more_videos_buttons_and_digest_command():
    from app import posts as pst
    from app.bot import handlers
    from app.bot import keyboards as kb
    from app.downloads import DlOption
    from tests.helpers import cb, make_db, msg
    engine, sm = await make_db(users=(1,))
    arq = AsyncMock()
    c = cb("chx:vid00000001")
    await handlers.channel_of_video_cb(c, sm, arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "follow_channel" and a.kwargs["video_id"] == "vid00000001" and a.kwargs["follow"] is False

    from app.db.models import Post
    async with sm() as s:
        post = Post(user_id=1, kind="digest", items=[
            pst.item("vid00000001", "Первое", "Канал Тест", datetime.now(timezone.utc), channel_id=CID),
            pst.item("vid00000002", "Второе", "Другой", datetime.now(timezone.utc))], meta={})
        s.add(post)
        await s.commit()
    await handlers.post_command(msg(f"/ch_{post.id}_1"), Settings(bot_token="1:x"), sm, arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "browse_channel" and a.kwargs["channel_id"] == CID
    await handlers.post_command(msg(f"/ch_{post.id}_2"), Settings(bot_token="1:x"), sm, arq)   # канал узнаём по видео
    assert arq.enqueue_job.await_args.kwargs["follow"] is False

    html = pst.as_html(post)
    assert "Каналы: Канал Тест, Другой" in html and "📺 <b>Канал Тест</b>" in html and "📺 /ch_" in html
    assert html.index("📺 <b>Канал Тест</b>") < html.index("Первое")    # канал — над названием видео

    board = kb.summary_actions("vid00000001", DlOption("720", size=340 * 2**20), share="https://t.me/x")
    rows = [[b.text for b in row] for row in board.inline_keyboard]
    assert ["⬇️ Скачать 720p · ~340 МБ"] in rows                          # на всю ширину: размер не обрезается
    assert any("📺 Ещё видео канала" in row for row in rows) and any("📄 Текст видео" in row for row in rows)
    await engine.dispose()


async def test_channel_title_comes_from_feed_instead_of_id(ctx):
    from app.db.models import Channel
    async with ctx["sessionmaker"]() as s:
        s.add(Channel(id=CID, title=CID))                                  # канал добавили по id — названия не было
        await s.commit()
    assert parse_feed(FEED, CID)[0].channel_title == "Канал Тест"
    await st.poll_channels(ctx, [CID])
    async with ctx["sessionmaker"]() as s:
        assert (await s.get(Channel, CID)).title == "Канал Тест"


async def test_digest_without_new_shows_recent_and_more_button(ctx):
    async with ctx["sessionmaker"]() as s:
        await sr.follow(s, 1, CID, "Канал Тест")
        ds = await sr.get_digest_settings(s, 1, "Europe/Moscow", 9)
        ds.cursor = datetime.now(timezone.utc)                         # всё, что есть, уже было показано
        await s.commit()
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=6)
    assert "Новых видео нет" in ctx["bot"].edit_message_text.await_args.args[0]
    blocks, kb = _rich(ctx["bot"])                                     # …но вот последние видео каналов
    t = _texts(blocks)
    assert "Последние видео ваших каналов" in t and "Второе" in t and "Первое" in t
    assert not any(b.callback_data.startswith("rec:") for row in kb.inline_keyboard for b in row)   # больше нет

    # вышло одно видео — в сводке кнопка «ещё видео с ваших каналов», и там его не повторяем
    ctx["feeds"].entries[CID].append(FeedEntry("vid00000003", CID, "Свежак", datetime.now(timezone.utc)))
    async with ctx["sessionmaker"]() as s:
        for ch in await sr.user_channels(s, 1):
            ch.checked_at = None
        (await s.get(DigestSettings, 1)).cursor = datetime.now(timezone.utc) - timedelta(minutes=1)
        await s.commit()
    await st.make_digest(ctx, user_id=1, chat_id=1, manual=True, status_message_id=7)
    blocks, kb = _rich(ctx["bot"])
    assert "Свежак" in _texts(blocks)
    more = kb.inline_keyboard[-1][0]
    assert more.text == "📺 Ещё видео с ваших каналов" and more.callback_data.startswith("rec:")
    _, pid, offset = more.callback_data.split(":")
    await st.recent_videos(ctx, user_id=1, chat_id=1, exclude_post_id=int(pid), offset=int(offset))
    t = _texts(_rich(ctx["bot"])[0])
    assert "Свежак" not in t and "Второе" in t


async def test_recent_videos_pages_by_ten(ctx):
    from app.db.models import Channel, FeedVideo
    now = datetime.now(timezone.utc)
    async with ctx["sessionmaker"]() as s:
        await sr.follow(s, 1, CID, "Канал Тест")
        s.add(Channel(id="UC" + "b" * 22, title="Чужой"))              # на него не подписаны — его видео не покажем
        await s.flush()
        for i in range(13):
            s.add(FeedVideo(video_id=f"old{i:08d}", channel_id=CID, title=f"Видео {i}", published_at=now - timedelta(days=i)))
        s.add(FeedVideo(video_id="other000001", channel_id="UC" + "b" * 22, title="Чужое", published_at=now))
        (await s.get(Channel, CID)).checked_at = now
        await s.commit()
    await st.recent_videos(ctx, user_id=1, chat_id=1)
    blocks, kb = _rich(ctx["bot"])
    t = _texts(blocks)
    assert "Видео 0" in t and "Видео 9" not in t and "Чужое" not in t     # 10 штук, по 6 на странице
    more = kb.inline_keyboard[-1][0]
    assert more.text == "Ещё 10 видео ▶️" and more.callback_data == "rec:0:10"
    await st.recent_videos(ctx, user_id=1, chat_id=1, offset=10)
    blocks, kb = _rich(ctx["bot"])
    assert "Видео 12" in _texts(blocks) and not any((b.callback_data or "").startswith("rec:")
                                                     for row in kb.inline_keyboard for b in row)

    from app.bot import handlers
    from tests.helpers import cb
    arq = AsyncMock()
    await handlers.recent_videos_cb(cb("rec:7:10"), ctx["sessionmaker"], arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "recent_videos" and (a.kwargs["exclude_post_id"], a.kwargs["offset"]) == (7, 10)

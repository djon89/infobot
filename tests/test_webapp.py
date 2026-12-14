"""Приложение внутри Telegram: вход по подписи Telegram, библиотека, видео, действия, ссылки, каналы, плейлисты."""
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import library
from app.config import Settings
from app.db.models import Channel, FeedVideo, Video, utcnow
from app.web import api as webapi
from app.web.main import build
from tests.fixtures_summary import SUMMARY
from tests.helpers import make_db

TOKEN = "123:TEST"
ST = Settings(bot_token=TOKEN, owner_ids=[1])


def init_data(uid=2, age=0, token=TOKEN):
    fields = {"auth_date": str(int(time.time()) - age), "query_id": "q1",
              "user": json.dumps({"id": uid, "first_name": "Иван", "username": "ivan", "language_code": "ru"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_signature_check():
    assert webapi.check_init_data(init_data(), TOKEN)["id"] == 2
    for bad in (init_data(token="999:OTHER"), init_data(age=8 * 86400), "user=1&hash=00"):
        with pytest.raises(webapi.Unauthorized):
            webapi.check_init_data(bad, TOKEN)


@pytest.fixture
async def env():
    engine, sm = await make_db(users=(1, 2))
    async with sm() as s:
        s.add(Video(id="dQw4w9WgXcQ", title="Сон и спорт", author="Канал", segments=[[0, "текст"]],
                    summary=json.dumps(SUMMARY)))
        s.add(Video(id="otherVideo1", title="Чужое видео", author="Другой", summary=json.dumps(SUMMARY)))
        s.add(Channel(id="UCaaaaaaaaaaaaaaaaaaaaaa", title="Мой канал"))
        await s.flush()
        s.add(FeedVideo(video_id="feedVideo01", channel_id="UCaaaaaaaaaaaaaaaaaaaaaa", title="Свежее видео",
                        published_at=utcnow()))
        await library.mark(s, 2, "dQw4w9WgXcQ", "summary")
        await library.mark(s, 2, "dQw4w9WgXcQ", "download", "720p")
        from app.db import subs_repo as sr
        await sr.follow(s, 2, "UCaaaaaaaaaaaaaaaaaaaaaa", "Мой канал")
        await s.commit()
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username="infobot", first_name="Инфобот"))
    bot.send_message.return_value = MagicMock(message_id=5)
    bot.create_invoice_link.return_value = "https://t.me/$inv"
    arq = AsyncMock()
    arq.get = AsyncMock(return_value=None)
    arq.zcard = AsyncMock(return_value=0)
    client = TestClient(TestServer(build(webapi.Api(ST, sm, arq, bot))))
    await client.start_server()
    yield client, sm, arq, bot
    await client.close()
    await engine.dispose()


def H(uid=2):
    return {"X-Init-Data": init_data(uid)}


async def test_page_and_auth(env):
    client, *_ = env
    r = await client.get("/")
    body = await r.text()
    assert r.status == 200 and "/static/app.js?v=" in body and "{{v}}" not in body
    assert (await client.get("/static/app.js")).status == 200
    assert (await client.get("/api/me")).status == 401                       # без подписи Telegram — нельзя
    me = await (await client.get("/api/me", headers=H())).json()
    assert me["plan"]["key"] == "free" and me["limits"]["summary"]["limit"] == 2
    assert me["invite"].startswith("https://t.me/infobot?start=") and [p["key"] for p in me["prices"]] == ["month", "year"]


async def test_library_video_and_summary(env):
    client, *_ = env
    lib = await (await client.get("/api/library?filter=a", headers=H())).json()
    assert lib["counts"]["a"] == 1 and lib["counts"]["s"] == 1 and lib["counts"]["d"] == 1
    item = lib["items"][0]
    assert item["video_id"] == "dQw4w9WgXcQ" and item["thumb"].endswith("/dQw4w9WgXcQ/mqdefault.jpg")
    assert item["marks"] == {"summary": "", "download": "720p"}
    assert (await (await client.get("/api/library?q=спорт", headers=H())).json())["items"]
    assert not (await (await client.get("/api/library?q=нет такого", headers=H())).json())["items"]

    v = await (await client.get("/api/video/dQw4w9WgXcQ", headers=H())).json()
    assert v["summary"]["headline"] == SUMMARY["headline"] and v["can_summary"]
    locked = {q["key"]: q["locked"] for q in v["qualities"]}
    assert locked["360"] is False and locked["720"] is True and locked["audio"] is False   # бесплатно — до 360p
    other = await (await client.get("/api/video/otherVideo1", headers=H())).json()
    assert other["summary"] is None and other["summary_ready"] is True       # чужой конспект — через «Получить»
    feed = await (await client.get("/api/video/feedVideo01", headers=H())).json()
    assert feed["title"] == "Свежее видео" and feed["author"] == "Мой канал"


async def test_actions_go_to_chat(env):
    client, sm, arq, bot = env
    r = await (await client.post("/api/video/otherVideo1/action", headers=H(), json={"action": "summary"})).json()
    assert r["ok"] and "в чат" in r["message"]
    assert arq.enqueue_job.await_args.args[0] == "process_youtube" and arq.enqueue_job.await_args.kwargs["chat_id"] == 2
    r = await (await client.post("/api/video/otherVideo1/action", headers=H(),
                                 json={"action": "download", "quality": "1080"})).json()
    assert not r["ok"] and r["reason"] == "premium_quality"
    r = await (await client.post("/api/video/otherVideo1/action", headers=H(),
                                 json={"action": "download", "quality": "360"})).json()
    assert r["ok"] and arq.enqueue_job.await_args.args[0] == "download_video"
    assert (await client.post("/api/video/x/action", headers=H(), json={"action": "hack"})).status == 400


async def test_links_channels_playlists(env, monkeypatch):
    client, sm, arq, bot = env
    from app.services import youtube
    monkeypatch.setattr(youtube, "fetch_meta", AsyncMock(return_value=youtube.VideoMeta("abcdefghijk", "Новое", "Автор")))
    r = await (await client.post("/api/link", headers=H(), json={"text": "https://youtu.be/abcdefghijk"})).json()
    assert r == {"kind": "video", "video_id": "abcdefghijk"}
    pid = "PLx0123456789abcdefABCDEF"
    r = await (await client.post("/api/link", headers=H(),
                                 json={"text": f"https://youtube.com/playlist?list={pid}"})).json()
    assert r == {"kind": "playlist", "playlist_id": pid}
    r = await (await client.post("/api/link", headers=H(), json={"text": "https://vk.com/video-1_2"})).json()
    assert r["kind"] == "video" and r["video_id"].startswith(".v")

    ch = await (await client.get("/api/channels", headers=H())).json()
    assert ch["channels"] == [{"id": "UCaaaaaaaaaaaaaaaaaaaaaa", "title": "Мой канал"}]
    assert ch["feed"][0]["video_id"] == "feedVideo01" and ch["feed"][0]["channel"] == "Мой канал"
    assert (await client.delete("/api/channels/UCaaaaaaaaaaaaaaaaaaaaaa", headers=H())).status == 200
    assert (await (await client.get("/api/channels", headers=H())).json())["channels"] == []

    r = await (await client.post("/api/playlists", headers=H(), json={"playlist_id": pid, "mode": "summary"})).json()
    assert r["ok"]
    pls = await (await client.get("/api/playlists", headers=H())).json()
    assert pls["slots"] == 1 and pls["playlists"][0]["mode"] == "summary" and pls["minutes"] == 15
    wid = pls["playlists"][0]["id"]
    assert (await client.post(f"/api/playlists/{wid}", headers=H(), json={"mode": "both"})).status == 200
    assert (await client.post(f"/api/playlists/{wid}", headers=H(1), json={"mode": "both"})).status == 404   # чужой
    assert (await client.delete(f"/api/playlists/{wid}", headers=H())).status == 200
    assert (await (await client.get("/api/playlists", headers=H())).json())["playlists"] == []
    r = await (await client.post("/api/invoice/year", headers=H())).json()
    assert r == {"ok": True, "url": "https://t.me/$inv"}
    r = await (await client.post("/api/invoice/week", headers=H())).json()
    assert r["ok"] is False                                                   # неделя — только по предложению


async def test_closed_bot_hides_app(env):
    client, sm, *_ = env
    from app import runtime
    async with sm() as s:
        await runtime.set_value(s, "access_mode", "allowlist")
        await s.commit()
    assert (await client.get("/api/me", headers=H())).status == 403
    assert (await client.get("/api/me", headers=H(1))).status == 200          # владельцу — можно


async def _downloaded(sm, uid=2, vid="dQw4w9WgXcQ", quality="720", file_id="FILE720", size=85 * 1024 ** 2):
    from app.db.models import DownloadLog, VideoFile
    async with sm() as s:
        s.add(DownloadLog(user_id=uid, video_id=vid, quality=quality, bytes=size, ok=True))
        s.add(VideoFile(video_id=vid, quality=quality, audio="orig", file_id=file_id, size=size))
        await s.commit()


async def test_downloaded_video_goes_to_chat_instantly(env):
    client, sm, arq, bot = env
    await _downloaded(sm)
    v = await (await client.get("/api/video/dQw4w9WgXcQ", headers=H())).json()
    assert v["downloaded"] == {"quality": "720", "label": "720p", "ready": True, "size": 85 * 1024 ** 2, "audio": False}
    assert v["tag"] == "#v001"
    q720 = next(q for q in v["qualities"] if q["key"] == "720")
    assert q720["cached"] and q720["exact"] and q720["size"] == 85 * 1024 ** 2
    assert "<details>" in v["summary_html"] and "▶ 01:15" in v["summary_html"] and v["short_html"].startswith("<h2>⚡")

    jobs_before = arq.enqueue_job.await_count
    r = await (await client.post("/api/video/dQw4w9WgXcQ/resend", headers=H())).json()
    assert r["ok"]
    assert bot.send_video.await_args.args[:2] == (2, "FILE720")              # тот же файл, без скачивания
    assert "#v001" in bot.send_video.await_args.kwargs["caption"]             # с хештегом — всё по видео в чате
    assert arq.enqueue_job.await_count == jobs_before                         # без очереди и без лимита

    r = await (await client.post("/api/video/dQw4w9WgXcQ/resend", headers=H(1))).json()
    assert r == {"ok": False, "reason": "not_downloaded", "message": "Это видео вы ещё не скачивали."}

    from aiogram.exceptions import TelegramBadRequest
    bot.send_video.side_effect = TelegramBadRequest(method=MagicMock(), message="wrong file identifier")
    r = await (await client.post("/api/video/dQw4w9WgXcQ/resend", headers=H())).json()
    assert r["ok"] is False and r["reason"] == "no_file"


async def test_resend_only_own_quality(env):
    """Кто-то скачал 1080p, а этот человек — 360p: «Видео в чат» присылает его 360p, а не чужое HD бесплатно."""
    client, sm, arq, bot = env
    await _downloaded(sm, uid=1, quality="1080", file_id="FILE1080")
    await _downloaded(sm, uid=2, quality="360", file_id="FILE360")
    assert (await (await client.post("/api/video/dQw4w9WgXcQ/resend", headers=H())).json())["ok"]
    assert bot.send_video.await_args.args[1] == "FILE360"


async def test_sizes_are_checked_in_background(env):
    client, sm, arq, bot = env
    v = await (await client.get("/api/video/otherVideo1", headers=H())).json()
    assert v["sizes_pending"] is True and v["downloaded"] is None and v["tag"] is None
    call = arq.enqueue_job.await_args
    assert call.args == ("probe_sizes",) and call.kwargs == {"video_id": "otherVideo1", "_job_id": "app_sizes:otherVideo1"}
    assert (await (await client.get("/api/video/otherVideo1/sizes", headers=H())).json())["pending"] is True

    from app import downloads
    probe = json.dumps({"sizes": {"360": 30 * 1024 ** 2, "720": 90 * 1024 ** 2, "1080": 9 * 1024 ** 3}})
    arq.get = AsyncMock(side_effect=lambda k: probe if k == downloads.probe_key("otherVideo1") else None)
    r = await (await client.get("/api/video/otherVideo1/sizes", headers=H())).json()
    assert r["pending"] is False
    by = {q["key"]: q for q in r["qualities"]}
    assert set(by) == {"360", "720"}                       # 1080p больше предела — бот такое не скачивает
    assert by["360"]["size"] == 30 * 1024 ** 2 and not by["360"]["exact"] and by["360"]["default"]
    assert by["720"]["locked"]

    arq.get = AsyncMock(side_effect=lambda k: "1" if k == downloads.probe_fail_key("otherVideo1") else None)
    assert (await (await client.get("/api/video/otherVideo1/sizes", headers=H())).json())["pending"] is False


async def test_hashtag_to_chat(env):
    client, sm, arq, bot = env
    r = await (await client.post("/api/video/dQw4w9WgXcQ/tag", headers=H())).json()
    assert r["ok"] and r["tag"] == "#v001"
    text = bot.send_message.await_args.args[1]
    assert text.startswith("🔖 #v001") and "Сон и спорт" in text
    assert (await client.post("/api/video/otherVideo1/tag", headers=H())).status == 404   # не в библиотеке


def test_summary_web_is_escaped_and_like_chat():
    from app import render
    from tests.fixtures_summary import SUMMARY
    d = {**SUMMARY, "headline": "<script>alert(1)</script>"}
    h = render.summary_web("dQw4w9WgXcQ", d)
    assert "<script>" not in h and "&lt;script&gt;" in h
    order = [h.index(x) for x in ("<blockquote>", "💡 Ключевые идеи", "<details>", "🎯 Вывод")]
    assert order == sorted(order)
    assert 'href="https://youtu.be/dQw4w9WgXcQ?t=75"' in h


async def test_probe_sizes_task():
    from app import downloads
    from app.services.downloader import DownloadError
    from app.worker import tasks
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    p = MagicMock(sizes={"360": 1}, title="t", author="a", duration=60)
    dl = MagicMock(probe=AsyncMock(return_value=p))
    ctx = {"redis": redis, "downloader": dl}
    import dataclasses
    from unittest.mock import patch
    with patch.object(dataclasses, "asdict", lambda x: {"sizes": x.sizes}):
        await tasks.probe_sizes(ctx, video_id="dQw4w9WgXcQ")
    assert redis.set.await_args.args[0] == downloads.probe_key("dQw4w9WgXcQ")
    dl.probe = AsyncMock(side_effect=DownloadError("недоступно"))
    await tasks.probe_sizes(ctx, video_id="dQw4w9WgXcQ")
    assert redis.set.await_args.args[0] == downloads.probe_fail_key("dQw4w9WgXcQ")


async def test_library_marks_and_archive_in_app(env):
    client, sm, arq, bot = env
    lib = await (await client.get("/api/library", headers=H())).json()
    assert lib["items"][0]["state"] == {"read": False, "watched": False, "archived": False}
    assert lib["counts"]["n"] == 1 and lib["counts"]["z"] == 0

    r = await client.post("/api/library/state", headers=H(), json={"video_ids": ["dQw4w9WgXcQ", "otherVideo1"], "read": True})
    assert (await r.json()) == {"ok": True, "count": 1}                  # чужое (не в библиотеке) не трогаем
    lib = await (await client.get("/api/library?filter=n", headers=H())).json()
    assert lib["items"] == [] and lib["counts"]["a"] == 1

    await client.post("/api/library/state", headers=H(), json={"video_ids": ["dQw4w9WgXcQ"], "archived": True})
    lib = await (await client.get("/api/library", headers=H())).json()
    assert lib["items"] == [] and lib["counts"]["z"] == 1
    arch = await (await client.get("/api/library?filter=z", headers=H())).json()
    assert arch["items"][0]["state"] == {"read": True, "watched": False, "archived": True}
    v = await (await client.get("/api/video/dQw4w9WgXcQ", headers=H())).json()
    assert v["state"]["archived"] and v["summary_info"]["ideas"] == 3 and v["summary_info"]["minutes"] >= 1
    assert (await (await client.get("/api/video/otherVideo1", headers=H())).json())["state"] is None   # не в библиотеке

    for bad in ({"video_ids": [], "read": True}, {"video_ids": ["x"]}, {"video_ids": ["x"], "read": "yes"},
                {"video_ids": ["x" * 40], "read": True}):
        assert (await client.post("/api/library/state", headers=H(), json=bad)).status == 400


async def test_library_title_falls_back_to_description(env):
    """Скачал без конспекта, а название в videos осталось номером видео — показываем название из описания."""
    client, sm, *_ = env
    from app.db.models import VideoExtra
    async with sm() as s:
        s.add(Video(id="onlyDownld1", title="onlyDownld1"))
        s.add(VideoExtra(video_id="onlyDownld1", title="Настоящее название", author="Автор"))
        await s.flush()
        await library.mark(s, 2, "onlyDownld1", "download", "360p")
        await s.commit()
    lib = await (await client.get("/api/library?filter=d", headers=H())).json()
    assert {i["video_id"]: i["title"] for i in lib["items"]}["onlyDownld1"] == "Настоящее название"
    assert (await (await client.get("/api/library?q=настоящее", headers=H())).json())["items"]


async def test_follow_channel_from_app(env):
    client, sm, arq, bot = env
    r = await (await client.post("/api/channels", headers=H(), json={"text": "@veritasium"})).json()
    assert r["ok"]
    call = arq.enqueue_job.await_args
    assert call.args == ("follow_channel",) and call.kwargs["channel_url"] == "https://www.youtube.com/@veritasium"
    assert call.kwargs["chat_id"] == 2 and bot.send_message.await_args.args == (2, "🔎 Ищу канал…")

    await client.post("/api/channels", headers=H(), json={"text": "https://www.youtube.com/channel/UC" + "b" * 22})
    assert arq.enqueue_job.await_args.kwargs["channel_url"].endswith("/channel/UC" + "b" * 22)
    await client.post("/api/channels", headers=H(), json={"text": "https://youtu.be/abcdefghijk"})
    assert arq.enqueue_job.await_args.kwargs["video_id"] == "abcdefghijk"      # канал этого видео

    r = await (await client.post("/api/channels", headers=H(), json={"text": "просто текст"})).json()
    assert r["ok"] is False and r["reason"] == "bad"

    from app.db import subs_repo as sr
    from app.db.models import Channel
    async with sm() as s:
        for i in range(10):
            cid = f"UC{i:022d}"
            s.add(Channel(id=cid, title=f"Канал {i}"))
            await s.flush()
            await sr.follow(s, 2, cid, f"Канал {i}")
        await s.commit()
    jobs = arq.enqueue_job.await_count
    r = await (await client.post("/api/channels", headers=H(), json={"text": "@another"})).json()
    assert r["ok"] is False and r["reason"] == "limit" and "место закончилось" in r["message"]
    assert arq.enqueue_job.await_count == jobs

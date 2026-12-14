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

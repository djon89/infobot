"""«Приведи друга», бонусы и подпись к скачанному видео."""
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import captions, library, limits, referrals, runtime
from app.bot import handlers, invite, onboarding
from app.config import Settings
from app.db import repo
from app.db.models import BonusPack, Job, LibraryItem, Referral, UserProfile, Video
from app.services.downloader import DownloadedFile, chapter_list
from app.worker import tasks
from tests.fixtures_summary import SUMMARY
from tests.helpers import buttons, cb, make_db, msg, tg_user

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=2, free_channels=1)
VID = "dQw4w9WgXcQ"


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def named_bot(username="seven_ideas_bot", name="7 идей"):
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username=username, first_name=name))
    return bot


def url_buttons(markup) -> list[str]:
    return [b.url for row in markup.inline_keyboard for b in row if b.url]


async def _add_video(sm, summary=SUMMARY):
    async with sm() as s:
        s.add(Video(id=VID, title="Тест", author="Канал", language="en", is_generated=True,
                    segments=[[0, "hello"], [700, "bye"]],
                    summary=json.dumps(summary, ensure_ascii=False) if summary else None))
        await s.commit()


async def _start(sm, uid, arg, bot=None, arq=None):
    m = msg(f"/start {arg}", uid=uid)
    m.bot = bot or named_bot()
    await onboarding.start(m, NS(args=arg), ST, sm, arq or AsyncMock())
    return m


# ---------- ссылки ----------

def test_codes_and_start_params():
    for uid in (1, 35, 36, 901138529, 7_000_000_000):
        assert referrals.decode(referrals.code_for(uid)) == uid
    code = referrals.code_for(901138529)
    assert len(code) == 10 and code.isalnum() and "ref" not in referrals.ref_link("b", 901138529)
    assert code != referrals.code_for(901138530)[:9] + code[-1]                 # соседние номера — непохожие коды
    assert referrals.parse_start(code) == ("ref", 901138529, None)
    assert referrals.parse_start("ref_ewiixt") == ("ref", 901138529, None)       # старые ссылки работают
    assert referrals.parse_start(f"sum_{VID}_{code}") == ("share", 901138529, VID)
    assert referrals.parse_start(f"sum_{VID}_ewiixt") == ("share", 901138529, VID)
    assert referrals.parse_start(code[:-1] + ("A" if code[-1] != "A" else "B")) == (code[:-1] + (
        "A" if code[-1] != "A" else "B"), None, None)                              # испорченный код — просто метка
    assert referrals.parse_start(f"sum_{VID}") == ("share", None, VID)
    assert referrals.parse_start("vc_post") == ("vc_post", None, None)           # обычные метки — как раньше
    assert referrals.parse_start("reddit") == ("reddit", None, None)
    assert referrals.parse_start("ref_" + "z" * 11) == ("ref_" + "z" * 11, None, None)   # не номер Telegram
    assert referrals.parse_start("плохо") == (None, None, None) and referrals.parse_start(None) == (None, None, None)
    for link in (referrals.ref_link("b", 7_000_000_000), referrals.summary_link("b", VID, 7_000_000_000)):
        assert len(link.split("start=")[1]) <= 64                                 # предел Telegram для start
    url = referrals.share_url("https://t.me/b?start=ref_1", "Привет & пока")
    assert url.startswith("https://t.me/share/url?url=https%3A%2F%2Ft.me%2Fb%3Fstart%3Dref_1&text=") and "%26" in url


# ---------- бонусы ----------

def _vid(i: int) -> str:
    return f"vid{i:08d}"


async def test_bonus_spent_after_window_and_failed_job_returns_it(sm):
    async with sm() as s:
        await limits.grant(s, 2, "summary", 2, "test", days=30)
        for i in range(ST.free_summaries):                                       # обычный лимит окна
            assert await limits.reserve(s, ST, 2, "summary", _vid(i)) is None
            await repo.create_job(s, 2, _vid(i))
        u = await limits.usage(s, ST, 2)
        assert u.left("summary") == 0 and u.bonus_left("summary") == 2 and u.total_left("summary") == 2
        jobs = []
        for i in (10, 11):                                                       # дальше — бонусы
            assert await limits.reserve(s, ST, 2, "summary", _vid(i)) is None
            jobs.append(await repo.create_job(s, 2, _vid(i)))
            await repo.create_job(s, 2, f"{_vid(i)}:1", kind="deep_dive")        # разбор того же видео — бесплатно
        await s.commit()
    async with sm() as s:
        assert await limits.bonus_left(s, 2, "summary") == 0
        assert (await limits.usage(s, ST, 2)).used["summary"] == 2
        assert await limits.reserve(s, ST, 2, "summary", _vid(12)) is not None   # всё потрачено — отказ
        await repo.finish_job(s, jobs[0].id, False, None, "сбой")               # неудачная задача бонус не тратит
        await s.commit()
    async with sm() as s:
        assert await limits.bonus_left(s, 2, "summary") == 1


async def test_owner_unaffected_by_bonuses(sm):
    async with sm() as s:
        await limits.grant(s, 1, "summary", 3, "test")
        assert (await limits.usage(s, ST, 1)).bonus == {}                       # у владельца лимитов нет вовсе
        assert await limits.reserve(s, ST, 1, "summary", _vid(1)) is None


# ---------- приглашения ----------

async def test_invite_link_gift_and_reward_once(sm):
    code = referrals.code_for(2)
    m = await _start(sm, 3, code)                                       # новый пользователь по ссылке
    assert ("Подарок от друга:</b> ещё 2 конспекта и 2 скачивания сверх бесплатного лимита — действуют 30 дней"
            in m.answer.await_args.args[0])
    async with sm() as s:
        ref = await s.get(Referral, 3)
        assert ref.inviter_id == 2 and ref.activated_at is None
        assert (await s.get(UserProfile, 3)).source == "ref"
        u = await limits.usage(s, ST, 3)
        assert u.bonus == {"summary": 2, "download": 2} and u.bonus_expires["summary"]   # подарок со сроком
        assert await limits.bonus_left(s, 2, "summary") == 0                     # за «Старт» — ещё ничего

    await _start(sm, 3, code)                                           # повторный /start — без второго подарка
    async with sm() as s:
        assert len((await s.execute(BonusPack.__table__.select())).all()) == 2   # конспекты и скачивания

    bot = named_bot()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST}
    await tasks._referral_activated(ctx, 3)                                       # друг сделал первый конспект
    assert bot.send_message.await_args.args[0] == 2
    assert "вам 3 конспекта и 3 скачивания в подарок" in bot.send_message.await_args.args[1]
    assert "действуют 30 дней" in bot.send_message.await_args.args[1]
    assert buttons(bot.send_message.await_args.kwargs["reply_markup"]) == ["inv"]
    await tasks._referral_activated(ctx, 3)                                       # второй раз — ничего
    assert bot.send_message.await_count == 1
    async with sm() as s:
        assert (await limits.bonus_left(s, 2, "summary"), await limits.bonus_left(s, 2, "download")) == (3, 3)
        assert await referrals.stats(s, 2) == (1, 1)


async def test_no_referral_for_old_users_self_or_unknown(sm):
    await _start(sm, 2, referrals.code_for(1))                         # уже был в базе — не новый
    await _start(sm, 4, referrals.code_for(4))                         # сам себя
    m = await _start(sm, 5, "ref_" + referrals.code_for(999))                   # такого пригласившего нет
    assert "Подарок" not in m.answer.await_args.args[0]
    async with sm() as s:
        assert (await s.execute(Referral.__table__.select())).all() == []
        assert (await s.get(UserProfile, 5)).source == "ref_" + referrals.code_for(999)   # осталось меткой


async def test_monthly_cap_and_switch_off(sm):
    async with sm() as s:
        await runtime.set_value(s, "ref_month_cap", "1")
        await s.commit()
    for uid in (3, 4):
        await _start(sm, uid, referrals.code_for(2))
    async with sm() as s:
        rt = await runtime.load(s, ST)
        assert (await referrals.activate(s, ST, rt, 3))[1] is True
        assert (await referrals.activate(s, ST, rt, 4))[1] is False             # больше месячного предела — без бонуса
        assert await limits.bonus_left(s, 2, "summary") == 3
        await runtime.set_value(s, "ref_bonus_summaries", "0")
        assert referrals.enabled(await runtime.load(s, ST))                      # скачивания ещё дарим
        await runtime.set_value(s, "ref_bonus_downloads", "0")
        rt = await runtime.load(s, ST)
        assert not referrals.enabled(rt)
        assert "Или бесплатно" not in __import__("app.texts", fromlist=["x"]).limit_denied(
            limits.Denied("summary", (await limits.usage(s, ST, 3)).plan, 2, 2, None, 7), rt, "Europe/Moscow")


# ---------- конспект, которым поделились ----------

async def test_shared_summary_opens_for_new_user_without_limit(sm):
    await _add_video(sm)
    bot = named_bot()
    m = await _start(sm, 3, f"sum_{VID}_{referrals.code_for(2)}", bot=bot)
    assert bot.send_rich_message.await_count == 1                                # сразу открыли конспект
    share = url_buttons(bot.send_rich_message.await_args.kwargs["reply_markup"])
    assert len(share) == 1 and f"start%3Dsum_dQw4w9WgXcQ_{referrals.code_for(3)}" in share[0]          # «Поделиться» — уже со своей ссылкой
    assert "поделились" in m.answer.await_args.args[0] and "Подарок от друга" in m.answer.await_args.args[0]
    async with sm() as s:
        assert (await s.get(Referral, 3)).via == "share"
        assert (await limits.usage(s, ST, 3)).used["summary"] == 0               # чужой конспект лимит не тратит
        assert len((await s.execute(LibraryItem.__table__.select())).all()) == 1


async def test_shared_link_without_summary_makes_it(sm):
    arq = AsyncMock()
    await _start(sm, 3, f"sum_{VID}_{referrals.code_for(2)}", arq=arq)
    assert arq.enqueue_job.await_args.args[0] == "process_youtube"
    assert arq.enqueue_job.await_args.kwargs["video_id"] == VID


# ---------- /invite и кнопки ----------

async def test_invite_command_and_limit_button(sm):
    m = msg("/invite", uid=2)
    m.bot = named_bot()
    await invite.invite_cmd(m, ST, sm)
    text, markup = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert f"https://t.me/seven_ideas_bot?start={referrals.code_for(2)}" in text and "вам — <b>3 конспекта и 3 скачивания</b>" in text
    assert url_buttons(markup)[0].startswith("https://t.me/share/url?url=https%3A%2F%2Ft.me%2Fseven_ideas_bot")

    c = cb("inv", uid=2)
    c.bot = named_bot()
    await invite.invite_cb(c, ST, sm)
    assert referrals.code_for(2) in c.message.answer.await_args.args[0]

    arq = AsyncMock()
    for i in range(ST.free_downloads):
        await handlers.download_cb(cb(f"dl:{_vid(i)}:360:d", uid=2), ST, sm, arq)
    c = cb(f"dl:{_vid(9)}:360:d", uid=2)
    await handlers.download_cb(c, ST, sm, arq)
    assert buttons(c.message.answer.await_args.kwargs["reply_markup"]) == ["prem", "inv"]


async def test_share_nudge_after_third_summary_not_too_often(sm):
    async with sm() as s:
        for _ in range(3):
            j = await repo.create_job(s, 2, VID)
            await repo.finish_job(s, j.id, True, "m")
        await s.commit()
    bot = named_bot()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST}
    await tasks._share_nudge(ctx, 2, 10, VID, "Тест")
    text, markup = bot.send_message.await_args.args[1], bot.send_message.await_args.kwargs["reply_markup"]
    assert "Отправьте его другу" in text and "вам — 3 конспекта и 3 скачивания" in text
    assert f"start%3Dsum_dQw4w9WgXcQ_{referrals.code_for(2)}" in url_buttons(markup)[0]
    assert [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data] == ["inv"]
    async with sm() as s:                                                         # ещё раз в нужный момент — но рано
        for _ in range(5):
            j = await repo.create_job(s, 2, VID)
            await repo.finish_job(s, j.id, True, "m")
        await s.commit()
    await tasks._share_nudge(ctx, 2, 10, VID, "Тест")
    assert bot.send_message.await_count == 1
    async with sm() as s:                                                         # прошло 3 дня — можно
        prof = await s.get(UserProfile, 2)
        prof.tips = [f"share:{int(time.time()) - 4 * 24 * 3600}"]
        await s.commit()
    await tasks._share_nudge(ctx, 2, 10, VID, "Тест")
    assert bot.send_message.await_count == 2
    await tasks._share_nudge(ctx, 1, 10, VID, "Тест")                            # владельцу не предлагаем
    assert bot.send_message.await_count == 2


# ---------- подпись к видео ----------

def test_caption_fits_and_has_clickable_timecodes():
    chapters = [[i * 75, f"Глава {i} с довольно длинным названием"] for i in range(60)]
    c = captions.video_caption(title="Видео & <тест>", url="https://www.youtube.com/watch?v=x", author="Канал",
                               description="Очень длинное описание. " * 60, chapters=chapters,
                               summary_link="https://t.me/b?start=sum_x_2", bot_link="https://t.me/b?start=ref_2",
                               bot_name="7 идей", promo="конспекты и скачивание")
    assert captions.visible_len(c) <= 1024
    assert "\n00:00 Глава 0" in c and "\n01:15 Глава 1" in c                     # «05:30» — Telegram делает ссылкой
    assert "Видео &amp; &lt;тест&gt;" in c and "Конспект этого видео" in c
    assert c.rstrip().endswith("— конспекты и скачивание") and "start=ref_2" in c
    assert captions.ts(3725) == "1:02:05"
    assert captions.chapters_for_part([[0, "A"], [100, "B"], [700, "C"]], 600, 600) == [(0, "B (продолжение)"), (100, "C")]
    assert captions.short_description("Привет!\nhttps://x.ru\n#тег\n00:00 Интро\nО главном.") == "Привет! О главном."
    assert chapter_list({"chapters": [{"start_time": 0.0, "title": "Старт"}, {"start_time": 61.5, "title": " "}]}) == [[0, "Старт"]]


async def test_download_caption_uses_summary_and_personal_links(sm, tmp_path):
    await _add_video(sm)
    p = tmp_path / "v.mp4"
    p.write_bytes(b"x" * 100)
    downloader = MagicMock()
    downloader.download = AsyncMock(return_value=DownloadedFile(
        str(p), False, "Тест", 600, 640, 360, 100, author="Канал", description="Описание автора", chapters=[]))
    bot = named_bot()
    bot.send_video.return_value = MagicMock(video=MagicMock(file_id="F1"))
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "downloader": downloader}
    async with sm() as s:
        await repo.upsert_user(s, tg_user(3))
        s.add(Referral(invitee_id=3, inviter_id=2, via="ref"))
        j = await repo.create_job(s, 3, "x", kind="youtube_video")
        j2 = await repo.create_job(s, 3, "x", kind="youtube_video")
        await s.commit()
    kw = dict(user_id=3, chat_id=10, video_id=VID, quality="720", audio="orig", status_message_id=5)
    await tasks.download_video(ctx, job_id=j.id, **kw)
    cap = bot.send_video.await_args.kwargs["caption"]
    assert SUMMARY["tldr"][:30] in cap and "Описание автора" not in cap           # суть из конспекта
    first = SUMMARY["sections"][0]
    assert f"{captions.ts(first['start'])} {first['title'][:20]}" in cap         # таймкоды — по разделам конспекта
    assert f"start=sum_dQw4w9WgXcQ_{referrals.code_for(3)}" in cap and f"start={referrals.code_for(3)}" in cap and "7 идей" in cap
    assert "<i>Канал</i> · #v001" in cap                                         # номер видео в библиотеке
    async with sm() as s:
        assert (await library.marks_for(s, 3, [VID]))[VID] == {"download": "720p"}
    assert bot.send_message.await_args.args[0] == 2                              # первое скачивание друга — бонус
    async with sm() as s:
        assert (await s.get(Referral, 3)).rewarded

    await tasks.download_video(ctx, job_id=j2.id, **kw)                          # из кэша — та же подпись
    assert bot.send_video.await_args.args[1] == "F1" and bot.send_video.await_args.kwargs["caption"] == cap
    async with sm() as s:
        assert (await s.get(Job, j2.id)).status == "done"

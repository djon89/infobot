"""Запуск на новых пользователей: онбординг, доступ, лимиты в кнопках, качество по тарифу, модель по тарифу."""
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import limits, plans, runtime, texts
from app.bot import admin, handlers, onboarding
from app.bot.middlewares import AccessMiddleware
from app.config import Settings
from app.db import repo
from app.db import subs_repo as sr
from app.db.models import Job, Payment, UserProfile, Video
from app.services.llm.anthropic_api import AnthropicProvider, supports_fallbacks
from app.services.llm.base import LLMError
from app.services.llm.factory import LLMRouter
from app.services.transcript.base import Segment, Transcript
from app.services.youtube import VideoMeta
from app.stats import build_stats
from app.worker import subs_tasks as st
from app.worker import tasks
from tests.fixtures_summary import DEEP, SUMMARY
from tests.helpers import FakeRouter, buttons, cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], free_summaries=2, free_downloads=2, free_channels=1)
VID = "dQw4w9WgXcQ"


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


async def _add_video(sm, vid=VID, summary=SUMMARY):
    async with sm() as s:
        s.add(Video(id=vid, title="Тест", author="Канал", language="en", is_generated=True,
                    segments=[[0, "hello"], [700, "bye"]],
                    summary=json.dumps(summary, ensure_ascii=False) if summary else None))
        await s.commit()


# ---------- онбординг ----------

def test_clean_source():
    assert onboarding.clean_source("tg_ads-1") == "tg_ads-1"
    assert onboarding.clean_source("") is None and onboarding.clean_source("плохо <b>") is None
    assert onboarding.clean_source("a" * 65) is None


async def test_start_new_user_source_demo_then_welcome_back(sm):
    await _add_video(sm)
    async with sm() as s:
        await runtime.set_value(s, "demo_video_id", VID)
        await s.commit()
    m = msg("/start vc_post", uid=2)
    await onboarding.start(m, NS(args="vc_post"), ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert "Бесплатно каждую неделю: 2 конспекта и 2 скачивания" in text and buttons(kb) == ["demo", "prem"]
    async with sm() as s:
        assert (await s.get(UserProfile, 2)).source == "vc_post"

    m2 = msg("/start other", uid=2)                                  # ещё нет своего конспекта — знакомство повторяем
    await onboarding.start(m2, NS(args="other"), ST, sm)
    assert "Здравствуйте" in m2.answer.await_args.args[0]
    async with sm() as s:
        prof = await s.get(UserProfile, 2)
        assert prof.source == "vc_post"                              # источник — только первое касание
        from app.db.models import utcnow
        prof.first_summary_at = utcnow()
        await s.commit()
    m3 = msg("/start", uid=2)                                        # уже пользовался — короткое «с возвращением»
    await onboarding.start(m3, NS(args=None), ST, sm)
    assert "С возвращением" in m3.answer.await_args.args[0] and "Бесплатный" in m3.answer.await_args.args[0]


async def test_start_without_demo_and_demo_button(sm):
    m = msg("/start", uid=2)
    await onboarding.start(m, NS(args=None), ST, sm)
    assert buttons(m.answer.await_args.kwargs["reply_markup"]) == ["prem"]
    c = cb("demo", uid=2)
    await onboarding.demo_cb(c, ST, sm)                              # демо не задано
    assert c.answer.await_args.kwargs.get("show_alert")

    await _add_video(sm)
    async with sm() as s:
        await runtime.set_value(s, "demo_video_id", VID)
        await s.commit()
    c = cb("demo", uid=2)
    await onboarding.demo_cb(c, ST, sm)
    assert c.bot.send_rich_message.await_args.kwargs["rich_message"].blocks[1].text.startswith("Сон важнее")
    assert c.message.answer.await_args.args[0] == texts.DEMO_INTRO
    async with sm() as s:                                            # пример не тратит лимит
        assert (await limits.usage(s, ST, 2)).used["summary"] == 0


# ---------- доступ и панель владельца ----------

async def test_access_mode_toggle_from_admin(sm):
    closed = Settings(bot_token="1:x", owner_ids=[1], access_mode="allowlist", allowlist_ids=[5])
    mw = AccessMiddleware(closed)
    handler = AsyncMock(return_value="ok")

    async def call(uid):
        ev = msg("hi", uid=uid)
        return await mw(handler, ev, {"sessionmaker": sm}), ev

    res, ev = await call(2)
    assert res is None and "закрытом режиме" in ev.answer.await_args.args[0]
    assert (await call(1))[0] == "ok" and (await call(5))[0] == "ok"   # владелец и список — всегда

    c = cb("adm:access")
    await admin.admin_cb(c, closed, sm, AsyncMock())                   # владелец открыл бота кнопкой
    assert "открыт для всех" in c.message.edit_text.await_args.args[0]
    assert (await call(2))[0] == "ok"

    c = cb("adm:access", uid=2)                                        # чужой нажать не может
    await admin.admin_cb(c, closed, sm, AsyncMock())
    assert (await call(2))[0] == "ok"


async def test_admin_view_set_and_as(sm):
    m = msg("/admin")
    await admin.admin_cmd(m, ST, sm)
    text = m.answer.await_args.args[0]
    assert "❌ Нейросеть для конспектов" in text and "Видео-пример" in text and "/set" in text
    assert "⚠️ Коды Telegram (api_id, api_hash) не введены" in text
    m = msg("/admin", uid=2)
    await admin.admin_cmd(m, ST, sm)
    m.answer.assert_not_awaited()

    m = msg("/set free_summaries 9")
    await admin.set_cmd(m, NS(args="free_summaries 9"), ST, sm)
    assert "<b>9</b>" in m.answer.await_args.args[0]
    m = msg("/set free_quality 4k")
    await admin.set_cmd(m, NS(args="free_quality 4k"), ST, sm)
    assert m.answer.await_args.args[0].startswith("❌")
    m = msg("/set")
    await admin.set_cmd(m, NS(args=None), ST, sm)
    assert "free_summaries</code> = <b>9</b>" in m.answer.await_args.args[0]

    m = msg("/as free")
    await admin.as_cmd(m, NS(args="free"), ST, sm)
    async with sm() as s:
        assert (await plans.plan_for(s, ST, 1)).key == "free"


async def test_demo_command_enqueues_summary_when_missing(sm):
    arq = AsyncMock()
    m = msg("/demo https://youtu.be/" + VID)
    await admin.demo_cmd(m, NS(args="https://youtu.be/" + VID), ST, sm, arq)
    assert arq.enqueue_job.await_args.args[0] == "process_youtube"
    assert arq.enqueue_job.await_args.kwargs["video_id"] == VID
    async with sm() as s:
        assert (await runtime.load(s, ST)).demo_video_id == VID


# ---------- лимиты и качество в кнопках ----------

async def test_summary_limit_sends_message_with_upsell(sm):
    arq = AsyncMock()
    for vid in ("a" * 11, "b" * 11):
        await handlers.summary_cb(cb(f"s:{vid}", uid=2), ST, sm, arq)
    await handlers.transcript_cb(cb(f"tr:{'a' * 11}", uid=2), ST, sm, arq)   # текст видео — свой счётчик
    await handlers.deep_cb(cb(f"dd:{'b' * 11}:0", uid=2), ST, sm, arq)
    assert arq.enqueue_job.await_count == 4
    assert [c.args[0] for c in arq.enqueue_job.await_args_list[2:]] == ["make_transcript", "deep_dive"]
    c = cb(f"s:{VID}", uid=2)                                         # третье новое видео — лимит
    await handlers.summary_cb(c, ST, sm, arq)
    assert arq.enqueue_job.await_count == 4
    a = c.message.answer.await_args
    assert "закончились" in a.args[0] and buttons(a.kwargs["reply_markup"]) == ["prem", "inv"]   # Премиум и «пригласи друга»
    assert "пригласите друга" in a.args[0]
    c = cb(f"dd:{VID}:0", uid=2)                                      # разбор части нового видео — тот же лимит
    await handlers.deep_cb(c, ST, sm, arq)
    assert "Бесплатные конспекты на неделю закончились" in c.message.answer.await_args.args[0]
    await handlers.transcript_cb(cb(f"tr:{VID}", uid=2), ST, sm, arq)  # а текст и скачивание — по своим лимитам
    await handlers.download_cb(cb(f"dl:{VID}:d:d", uid=2), ST, sm, arq)
    assert [c.args[0] for c in arq.enqueue_job.await_args_list[4:]] == ["make_transcript", "download_video"]


async def test_free_download_is_capped_and_explicit_choice_explained(sm):
    arq = AsyncMock()
    c = cb(f"dl:{VID}:d:d", uid=2)                                    # «Скачать» по умолчанию (720p в настройках)
    await handlers.download_cb(c, ST, sm, arq)
    assert arq.enqueue_job.await_args.kwargs["quality"] == "360"
    assert "максимум бесплатного тарифа" in c.message.answer.await_args.args[0]

    c = cb(f"q:{VID}:1080", uid=2)                                    # выбрал качество под замком
    await handlers.quality_cb(c, ST, sm, arq)
    a = c.message.answer.await_args
    assert "Полное качество — в Премиуме" in a.args[0]
    assert buttons(a.kwargs["reply_markup"]) == [f"dl:{VID}:360:d", "prem"]   # сразу предлагаем доступное
    c = cb(f"dl:{VID}:720:ru", uid=2)                                 # старая кнопка с высоким качеством
    await handlers.download_cb(c, ST, sm, arq)
    assert arq.enqueue_job.await_count == 1

    c = cb(f"pick:{VID}", uid=2)
    await handlers.pick_cb(c, ST, sm, arq)
    assert arq.enqueue_job.await_args.kwargs["max_quality"] == "360"
    locked = handlers.kb.quality_picker(VID, {"360": 1, "720": 2, "audio": 1}, 10**9, "360")
    assert [b.text[:1] for row in locked.inline_keyboard for b in row] == ["3", "💎", "🎧"]

    async with sm() as s:
        await plans.grant(s, 2, 30)
        await s.commit()
    c = cb(f"dl:{VID}:1080:orig", uid=2)                              # Премиум — без потолка
    await handlers.download_cb(c, ST, sm, arq)
    assert arq.enqueue_job.await_args.kwargs["quality"] == "1080"


async def test_links_over_max_get_cards_and_a_note(sm, monkeypatch):
    monkeypatch.setattr(handlers, "fetch_meta", AsyncMock(side_effect=lambda vid, proxy=None: VideoMeta(vid, vid)))
    arq = AsyncMock()
    m = msg(" ".join(f"https://youtu.be/{i:011d}" for i in range(12)), uid=2)
    await handlers.on_text(m, ST, sm, arq)
    answers = [c.args[0] for c in m.answer.await_args_list]
    assert "не больше 10 ссылок" in answers[0] and len(answers) == 11
    assert {j.args[0] for j in arq.enqueue_job.await_args_list} == {"card_sizes"}
    assert "Видео на YouTube" in answers[1]                          # названия не узнали — понятная заглушка


async def test_channel_limit(sm):
    async with sm() as s:
        await sr.follow(s, 2, "UC" + "a" * 22, "Первый")
        post_id = None
        from app.db.models import Post
        p = Post(user_id=2, kind="channel", items=[], meta={"channel_id": "UC" + "b" * 22, "channel_title": "Второй"})
        s.add(p)
        await s.commit()
        post_id = p.id
    c = cb(f"fc:{'UC' + 'b' * 22}:{post_id}", uid=2)
    await handlers.follow_from_post_cb(c, ST, sm)
    assert "место закончилось" in c.message.answer.await_args.args[0]
    async with sm() as s:
        assert not await sr.is_following(s, 2, "UC" + "b" * 22)
        added, _, skipped = await st._apply_subscriptions(
            {"sessionmaker": sm, "settings": ST}, 2, [("UC" + "a" * 22, "Первый"), ("UC" + "c" * 22, "Третий")])
    assert (added, skipped) == (0, 1)


# ---------- модель по тарифу ----------

def test_router_models_and_ranks():
    same = LLMRouter(Settings(bot_token="1:x", anthropic_api_key="k"))
    assert same.rank_for("free") == same.rank_for("premium") == 1 and same.rank_for("owner") == 3
    split = LLMRouter(Settings(bot_token="1:x", anthropic_api_key="k", anthropic_model_free="claude-haiku-5-5",
                               anthropic_model_premium="claude-sonnet-5-5"))
    assert (split.rank_for("free"), split.rank_for("premium")) == (1, 2)
    assert split.for_plan("free").name == "anthropic:claude-haiku-5-5"
    assert split.for_plan("premium").name == "anthropic:claude-sonnet-5-5"
    assert split.for_plan("free") is split.for_plan("free")
    assert split.for_plan("owner").name == "claude_cli"
    with pytest.raises(LLMError):
        LLMRouter(Settings(bot_token="1:x", anthropic_api_key=None)).for_plan("free")


class _Stream:
    def __init__(self, text):
        self.text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get_final_message(self):
        return NS(stop_reason="end_turn", content=[NS(type="text", text=self.text)])


async def test_anthropic_request_shape_per_model():
    assert supports_fallbacks("claude-opus-5-5") and supports_fallbacks("claude-sonnet-5-5")
    assert not supports_fallbacks("claude-haiku-5-5")
    for model, beta in (("claude-sonnet-5-5", True), ("claude-haiku-5-5", False)):
        client = MagicMock()
        client.beta.messages.stream.return_value = _Stream('{"ok": true}')
        client.messages.stream.return_value = _Stream('{"ok": true}')
        p = AnthropicProvider("k", model, client=client)
        assert await p.complete_json("s", "p", {"type": "object"}) == {"ok": True}
        used, unused = (client.beta.messages, client.messages) if beta else (client.messages, client.beta.messages)
        unused.stream.assert_not_called()
        kw = used.stream.call_args.kwargs
        assert kw["model"] == model and kw["output_config"]["format"]["type"] == "json_schema"
        assert ("fallbacks" in kw) is beta and "temperature" not in kw and "thinking" not in kw


class _LLM:
    def __init__(self, name, fail=False):
        self.name, self.fail, self.calls = name, fail, 0

    async def complete_json(self, system, prompt, schema):
        import copy
        self.calls += 1
        if self.fail:
            raise LLMError("сбой")
        return copy.deepcopy(DEEP if "Разбери подробно" in prompt else SUMMARY)


@pytest.fixture
async def wctx(sm):
    transcripts = MagicMock()
    transcripts.get = AsyncMock(return_value=Transcript(VID, "en", True, [Segment(0, "hello"), Segment(700, "bye")], "t"))
    free, prem = _LLM("cheap"), _LLM("strong")
    return {"bot": AsyncMock(), "sessionmaker": sm, "settings": ST, "transcripts": transcripts,
            "llm": FakeRouter(by_plan={"free": free, "premium": prem, "owner": prem},
                              ranks={"free": 1, "premium": 2, "owner": 3}),
            "_free": free, "_prem": prem}


async def _job(sm, uid, kind="youtube_summary"):
    async with sm() as s:
        await limits.reserve(s, ST, uid, limits.bucket_of(kind), VID)   # как в боте: сначала лимит (открывает окно), потом задача
        j = await repo.create_job(s, uid, VID, kind=kind)
        await s.commit()
        return j.id


async def test_summary_upgrades_for_premium_and_serves_cache_to_free(wctx, sm, monkeypatch):
    monkeypatch.setattr(tasks, "fetch_meta", AsyncMock(return_value=VideoMeta(VID, "Тест", "Канал")))
    kw = dict(chat_id=10, video_id=VID, status_message_id=5)
    await tasks.process_youtube(wctx, job_id=await _job(sm, 2), user_id=2, **kw)      # бесплатный — дешёвая модель
    async with sm() as s:
        d = json.loads((await s.get(Video, VID)).summary)
        assert (d["rank"], d["model"]) == (1, "cheap")
        await plans.grant(s, 2, 30)
        await s.commit()
    await tasks.process_youtube(wctx, job_id=await _job(sm, 2), user_id=2, **kw)      # стал Премиум — пересоздаём
    async with sm() as s:
        assert json.loads((await s.get(Video, VID)).summary)["rank"] == 2
        await plans.revoke(s, 2)
        await s.commit()
    await tasks.process_youtube(wctx, job_id=await _job(sm, 2), user_id=2, **kw)      # снова бесплатный — из кэша
    assert (wctx["_free"].calls, wctx["_prem"].calls) == (1, 1)

    tips = [c for c in wctx["bot"].send_message.await_args_list if "Первый конспект готов" in c.args[1]]
    assert len(tips) == 1                                                             # подсказка — один раз
    assert "Бесплатных конспектов осталось: 1 из 2" in tips[0].args[1]
    assert buttons(tips[0].kwargs["reply_markup"]) == [f"fv:{VID}"]


async def test_failed_upgrade_falls_back_to_cached_summary(wctx, sm):
    await _add_video(sm, summary={**SUMMARY, "rank": 1})
    async with sm() as s:
        await plans.grant(s, 2, 30)
        await s.commit()
    wctx["_prem"].fail = True
    await tasks.process_youtube(wctx, job_id=await _job(sm, 2), user_id=2, chat_id=10, video_id=VID, status_message_id=5)
    assert wctx["bot"].send_rich_message.await_count == 1                             # отдали имеющийся конспект
    async with sm() as s:
        assert (await s.get(Job, 1)).status == "done"


async def test_legacy_summary_counts_as_owner_quality(wctx, sm):
    await _add_video(sm)                                                              # без поля rank — делал владелец
    async with sm() as s:
        await plans.grant(s, 2, 30)
        await s.commit()
    await tasks.process_youtube(wctx, job_id=await _job(sm, 2), user_id=2, chat_id=10, video_id=VID, status_message_id=5)
    assert wctx["_prem"].calls == 0


async def test_deep_dive_rank(wctx, sm):
    await _add_video(sm)
    kw = dict(chat_id=10, video_id=VID, idx=1, status_message_id=6)
    await tasks.deep_dive(wctx, job_id=await _job(sm, 2, "deep_dive"), user_id=2, **kw)
    async with sm() as s:
        await plans.grant(s, 2, 30)
        await s.commit()
    await tasks.deep_dive(wctx, job_id=await _job(sm, 2, "deep_dive"), user_id=2, **kw)   # Премиум — заново
    await tasks.deep_dive(wctx, job_id=await _job(sm, 2, "deep_dive"), user_id=2, **kw)   # теперь из кэша
    assert (wctx["_free"].calls, wctx["_prem"].calls) == (1, 1)


async def test_self_test_reports_each_model(wctx):
    wctx["llm"] = FakeRouter(by_plan={"owner": _LLM("cli"), "free": _LLM("cheap", fail=True), "premium": _LLM("strong")})

    async def ok(system, prompt, schema):
        return {"ok": True, "word": "работает"}
    wctx["llm"].by_plan["owner"].complete_json = ok
    wctx["llm"].by_plan["premium"].complete_json = ok
    await tasks.self_test(wctx, chat_id=1, status_message_id=2)
    text = wctx["bot"].edit_message_text.await_args.args[0]
    assert "✅ Ваши конспекты" in text and "❌ Бесплатный тариф: сбой" in text and "✅ Премиум" in text


# ---------- статистика по источникам ----------

async def test_stats_sources_funnel(sm):
    async with sm() as s:
        await repo.upsert_user(s, MagicMock(id=3, username="c", first_name="C", language_code="ru"))
        s.add_all([UserProfile(user_id=1, source="tg_ads", tips=[]), UserProfile(user_id=2, source="tg_ads", tips=[]),
                   UserProfile(user_id=3, source=None, tips=[])])
        j = await repo.create_job(s, 2, VID)
        j.status = "done"
        await repo.create_job(s, 2, VID)                                # вторая задача того же человека
        s.add(Payment(user_id=2, currency="XTR", amount=150, payload="p", charge_id="c1"))
        await plans.grant(s, 2, 30)
        await s.commit()
        text = await build_stats(s)
    assert "• tg_ads: 2 → 1 → 1" in text and "• без метки: 1 → 0 → 0" in text
    assert "Премиум сейчас: 1" in text and "Оплат за 30 дн: 1 на 150 ⭐" in text


def test_admin_big_files_line_states():
    from app.bot.admin import _big_files_line
    assert _big_files_line(Settings(bot_token="1:x")).startswith("⚠️")
    half = Settings(bot_token="1:x", telegram_api_id="123", telegram_api_hash="abc")
    assert _big_files_line(half).startswith("❌") and "install.sh" in _big_files_line(half)
    done = Settings(bot_token="1:x", telegram_api_id="123", telegram_api_hash="abc",
                    telegram_api_url="http://telegram-bot-api:8081")
    assert _big_files_line(done).startswith("✅")

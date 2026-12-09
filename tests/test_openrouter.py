"""OpenRouter: модели других компаний в «🧪 Сравнить модели» и экран /models с ценами."""
import copy
import json
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app import llm_usage, runtime
from app.bot import admin
from app.config import Settings
from app.db.models import CompareRun, LlmUsage, Video
from app.services.llm import catalog, factory
from app.services.llm.base import LLMError
from app.services.llm.factory import LLMRouter
from app.services.llm.openrouter import OpenRouterProvider, parse_json
from app.worker import tasks
from tests.fixtures_summary import SUMMARY
from tests.helpers import FakeRouter, buttons, cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])
VID = "dQw4w9WgXcQ"
SCHEMA = {"type": "object", "properties": {"a": {"type": "integer"}}, "required": ["a"], "additionalProperties": False}


def _ok(content: str, cost=0.0021, finish="stop"):
    return httpx.Response(200, json={
        "id": "gen-1", "model": "deepseek/deepseek-v4-flash",
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 12_000, "completion_tokens": 3_000, "cost": cost,
                  "prompt_tokens_details": {"cached_tokens": 2_000}}})


def _provider(handler, calls: list):
    def wrapped(request: httpx.Request):
        calls.append(json.loads(request.content))
        calls[-1]["_auth"] = request.headers.get("authorization")
        return handler(request, len(calls))
    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return OpenRouterProvider("sk-or-test", "deepseek/deepseek-v4-flash", client=client)


async def test_strict_json_and_real_cost_is_recorded():
    calls: list = []
    p = _provider(lambda r, n: _ok('{"a": 1}'), calls)
    with llm_usage.collect() as spent:
        assert await p.complete_json("sys", "text", SCHEMA) == {"a": 1}
    body = calls[0]
    assert body["_auth"] == "Bearer sk-or-test" and body["model"] == "deepseek/deepseek-v4-flash"
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA and body["response_format"]["json_schema"]["strict"]
    assert body["provider"] == {"require_parameters": True} and body["max_tokens"] == 16000
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert spent == [{"model": "deepseek/deepseek-v4-flash", "provider": "openrouter",
                      "input_tokens": 10_000, "output_tokens": 3_000, "cache_read": 2_000, "cache_write": 0,
                      "cost_usd": 0.0021}]


async def test_falls_back_to_json_in_prompt_when_model_has_no_strict_mode():
    calls: list = []

    def handler(r, n):
        if n <= 2:
            return httpx.Response(404, json={"error": {"code": 404, "message":
                                  "No endpoints found that can handle the requested parameters."}})
        return _ok('Вот ответ:\n```json\n{"a": 2}\n```')
    p = _provider(handler, calls)
    assert await p.complete_json("sys", "text", SCHEMA) == {"a": 2}
    assert "response_format" in calls[1] and "max_tokens" not in calls[1]          # сначала — без лимита длины
    assert "response_format" not in calls[2] and "provider" not in calls[2]         # потом — JSON словами
    assert calls[2]["messages"][0]["content"].startswith("sys") and '"required": ["a"]' in calls[2]["messages"][0]["content"]


async def test_gives_up_after_all_attempts():
    calls: list = []
    p = _provider(lambda r, n: httpx.Response(400, json={"error": {"code": 400, "message": "bad model id"}}), calls)
    with pytest.raises(LLMError, match="OpenRouter: bad model id"):
        await p.complete_json("sys", "text", SCHEMA)
    assert len(calls) == 3


async def test_retries_without_max_tokens_when_model_limit_is_lower():  # и 400, и 404 — одинаково
    calls: list = []

    def handler(r, n):
        if n == 1:
            return httpx.Response(400, json={"error": {"code": 400, "message": "max_tokens is too large: 32000"}})
        return _ok('{"a": 3}')
    p = _provider(handler, calls)
    assert await p.complete_json("sys", "text", SCHEMA) == {"a": 3}
    assert "max_tokens" in calls[0] and "max_tokens" not in calls[1] and "response_format" in calls[1]


@pytest.mark.parametrize("status,message,expected", [
    (401, "No auth credentials found", "Ключ OpenRouter не принят"),
    (402, "Insufficient credits", "закончились деньги"),
    (429, "Rate limited", "слишком много запросов"),
    (502, "Provider returned error", "OpenRouter: ошибка 502"),
])
async def test_errors_are_explained(status, message, expected):
    p = _provider(lambda r, n: httpx.Response(status, json={"error": {"code": status, "message": message}}), [])
    with pytest.raises(LLMError, match=expected):
        await p.complete_json("sys", "text", SCHEMA)


async def test_truncated_and_empty_answers():
    p = _provider(lambda r, n: _ok('{"a": ', finish="length"), [])
    with pytest.raises(LLMError, match="не поместился"):
        await p.complete_json("sys", "text", SCHEMA)
    p = _provider(lambda r, n: _ok("", finish="stop"), [])
    with pytest.raises(LLMError, match="пустой"):
        await p.complete("sys", "text")


def test_parse_json_variants():
    assert parse_json('{"a": 1}') == {"a": 1}
    assert parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json('Конечно! {"a": 1} Готово.') == {"a": 1}
    with pytest.raises(LLMError):
        parse_json("нет json")


def test_router_sends_vendor_models_to_openrouter():
    with pytest.raises(LLMError, match="нет ключа OpenRouter"):
        LLMRouter(ST).for_compare("deepseek/deepseek-v4-flash")
    r = LLMRouter(Settings(bot_token="1:x", openrouter_api_key="sk-or-x", llm_provider_owner="claude_cli"))
    p = r.for_compare("qwen/qwen3.7-flash")
    assert isinstance(p, OpenRouterProvider) and p.name == "openrouter:qwen/qwen3.7-flash"
    assert r.for_compare("claude-haiku-5-5").name == "claude_cli"


def test_model_ids_and_titles():
    assert llm_usage.model_id("deepseek/deepseek-r1:free") == "deepseek/deepseek-r1:free"
    assert llm_usage.model_id("anthropic/claude-sonnet-5.5") == "anthropic/claude-sonnet-5.5"   # не путаем с прямым
    assert llm_usage.model_id("anthropic:claude-opus-5-5") == "claude-opus-5-5"
    assert llm_usage.title("claude-haiku-5-5") == "Haiku 5.5" and llm_usage.title("x-ai/grok-5-fast") == "grok-5-fast"
    assert llm_usage.price("google/gemini-3.5-flash", 10_000, 1_000) == 0.0


def test_compare_models_setting():
    assert catalog.parse_models("claude-opus-5-5, deepseek/deepseek-v4-flash claude-opus-5-5") == [
        "claude-opus-5-5", "deepseek/deepseek-v4-flash"]
    with pytest.raises(ValueError, match="Не похоже на модель"):
        catalog.parse_models("gpt")
    with pytest.raises(ValueError, match="Не больше 6"):
        catalog.parse_models(",".join(f"a/m{i}" for i in range(7)))
    assert runtime.parse("compare_models", "-") == catalog.DEFAULT
    assert runtime.parse("compare_models", "Claude-Opus-5-5 ,  google/gemini-3.5-flash") == \
        "claude-opus-5-5, google/gemini-3.5-flash"
    assert catalog.toggle(["a/b", "c/d"], "a/b") == ["c/d"] and catalog.toggle(["a/b"], "c/d") == ["a/b", "c/d"]
    with pytest.raises(ValueError, match="хотя бы одна"):
        catalog.toggle(["a/b"], "a/b")
    with pytest.raises(ValueError, match="сначала уберите"):
        catalog.toggle([f"a/m{i}" for i in range(6)], "c/d")


# ---------- каталог и экран /models ----------

NOW = time.time()


def _m(id_, name, prompt, completion, days_old=30, context=1_000_000, params=("structured_outputs", "response_format")):
    return {"id": id_, "name": name, "created": int(NOW - days_old * 86400), "context_length": context,
            "pricing": {"prompt": str(prompt), "completion": str(completion)}, "supported_parameters": list(params)}


RAW = [
    _m("deepseek/deepseek-v4-flash", "DeepSeek: DeepSeek V4 Flash", 0.0000001, 0.0000004),
    _m("google/gemini-3.5-flash", "Google: Gemini 3.5 Flash", 0.0000015, 0.000009),
    _m("openai/gpt-oss-20b", "OpenAI: gpt-oss-20b", 0.00000001, 0.00000003),
    _m("qwen/qwen3.7-flash:free", "Qwen: Qwen3.7 Flash (free)", 0, 0),
    _m("deepseek/deepseek-chat-v3", "DeepSeek: V3", 0.0000002, 0.0000008, days_old=700),     # старая
    _m("mistralai/tiny", "Mistral: Tiny", 0.0000001, 0.0000001, context=32_000),               # короткий контекст
    _m("x-ai/grok-5", "xAI: Grok 5", 0.000003, 0.000015, params=("tools",)),                   # нет JSON
    _m("someone/cheap", "Someone: Cheap", 0.00000001, 0.00000001),                             # не из списка компаний
    _m("anthropic/claude-opus-5.5", "Anthropic: Claude Opus 5.5", 0.000004, 0.00002),
    {"id": "broken"},
]


@pytest.fixture
def fake_catalog(monkeypatch):
    models = [m for m in map(catalog._parse, RAW) if m]
    monkeypatch.setattr(catalog, "fetch", AsyncMock(return_value=models))
    return models


def test_pick_and_view(fake_catalog, monkeypatch):
    picked = [m.id for m in catalog.pick(fake_catalog, NOW)]
    assert picked == ["deepseek/deepseek-v4-flash", "google/gemini-3.5-flash", "openai/gpt-oss-20b"]  # по компаниям
    text = catalog.view(fake_catalog, ["claude-opus-5-5", "deepseek/deepseek-v4-flash"], (15_000, 6_000),
                        has_key=False, rate=90)
    assert "Сейчас: <b>Opus 5.5, DeepSeek V4 Flash</b>" in text
    assert "• Opus 5.5 — ≈ 16 ₽" in text and "• Haiku 5.5 — ≈ 0,4 ₽" in text   # 15k×$4 + 6k×$20 = $0.18
    assert "• ✅ DeepSeek V4 Flash — ≈ 0,4 ₽ · <code>deepseek/deepseek-v4-flash</code>" in text
    assert "Ещё 1 моделей бесплатны" in text and "Ключ OpenRouter не добавлен" in text
    assert "deploy/setenv.sh OPENROUTER_API_KEY" in text
    assert "Ключ OpenRouter не добавлен" not in catalog.view(fake_catalog, ["claude-opus-5-5"], (15_000, 6_000), True, 90)
    assert "Не удалось получить цены" in catalog.view(None, ["claude-opus-5-5"], (15_000, 6_000), True, 90)
    assert catalog._k(1_048_576) == "1 млн" and catalog._k(2_500_000) == "2,5 млн" and catalog._k(15_000) == "15 тыс."
    many = [catalog.ORModel(f"openai/model-{i}-" + "x" * 150, f"OpenAI: Model {i}", int(NOW), 10**6, 1e-7 * (i + 1),
                            1e-7, frozenset({"structured_outputs"})) for i in range(3)] * 10
    monkeypatch.setattr(catalog, "PER_VENDOR", 30)
    assert len(catalog.view(many, ["claude-opus-5-5"], (15_000, 6_000), False, 90)) <= 4000


async def test_models_command_and_toggle_buttons(fake_catalog):
    engine, sm = await make_db(users=(1, 2))
    try:
        st = Settings(bot_token="1:x", owner_ids=[1], openrouter_api_key="sk-or-x")
        m = msg("/models", uid=2)
        await admin.models_cmd(m, st, sm)
        m.answer.assert_not_awaited()                                         # не владельцу — молчим
        m = msg("/models")
        await admin.models_cmd(m, st, sm)
        markup = m.answer.await_args.kwargs["reply_markup"]
        assert buttons(markup)[:len(catalog.CLAUDE) + 1] == [f"cm:{m}" for m in catalog.CLAUDE] + [
            "cm:deepseek/deepseek-v4-flash"]
        labels = [b.text for row in markup.inline_keyboard for b in row]
        assert labels[:2] == ["➕ Fable 5.2", "✅ Opus 5.5"] and "➕ DeepSeek V4 Flash" in labels
        assert "➕ Haiku 4.5" in labels and "➕ Sonnet 4.6" in labels

        c = cb("cm:deepseek/deepseek-v4-flash")
        await admin.models_cb(c, st, sm)
        assert c.answer.await_args.args[0] == "Добавлено: deepseek-v4-flash"
        assert "✅ DeepSeek V4 Flash" in c.message.edit_text.await_args.args[0]
        c = cb("cm:claude-haiku-5-5")
        await admin.models_cb(c, st, sm)
        async with sm() as s:
            assert (await runtime.load(s, st)).compare_models == \
                "claude-opus-5-5, claude-sonnet-5-5, deepseek/deepseek-v4-flash"
        c = cb("cm:claude-opus-5-5", uid=2)                                    # чужое нажатие ничего не меняет
        await admin.models_cb(c, st, sm)
        async with sm() as s:
            assert "claude-opus-5-5" in (await runtime.load(s, st)).compare_models
    finally:
        await engine.dispose()


async def test_typical_tokens_from_own_measurements():
    engine, sm = await make_db()
    try:
        async with sm() as s:
            assert await catalog.typical_tokens(s) == catalog.TYPICAL
            for _ in range(3):
                s.add(LlmUsage(kind="summary", model="claude-opus-5-5", input_tokens=8_000, cache_read=2_000,
                               output_tokens=4_000, cost_usd=0.1))
            s.add(LlmUsage(kind="deep", model="claude-opus-5-5", input_tokens=90_000, output_tokens=9_000))
            await s.commit()
            assert await catalog.typical_tokens(s) == (10_000, 4_000)
    finally:
        await engine.dispose()


# ---------- сравнение с моделью OpenRouter ----------

class Model:
    def __init__(self, name, cost=None):
        self.name, self.cost = name, cost

    async def complete_json(self, system, prompt, schema):
        llm_usage.report(self.name, 10_000, 3_000, cost_usd=self.cost, provider="test")
        return copy.deepcopy(SUMMARY)


async def test_comparison_includes_openrouter_model():
    engine, sm = await make_db()
    try:
        async with sm() as s:
            s.add(Video(id=VID, title="Сон и спорт", author="Канал", language="ru", is_generated=False,
                        segments=[[0, "привет"], [61, "мир"]]))
            await runtime.set_value(s, "compare_models", "claude-opus-5-5, deepseek/deepseek-v4-flash")
            await s.commit()
        router = FakeRouter(by_plan={"claude-opus-5-5": Model("claude-opus-5-5"),
                                     "deepseek/deepseek-v4-flash": Model("deepseek/deepseek-v4-flash", cost=0.0012)})
        bot = AsyncMock()
        ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": router, "transcripts": MagicMock()}
        await tasks.compare_summaries(ctx, user_id=1, chat_id=10, video_id=VID, status_message_id=5)
        badges = sorted(c.kwargs["rich_message"].blocks[0].text[0].text for c in bot.send_rich_message.await_args_list)
        assert badges == ["🧪 Opus 5.5", "🧪 deepseek-v4-flash"]
        final = bot.send_message.await_args.args[1]
        assert "✅ <b>Opus 5.5</b>" in final and "по API $0.100 ≈ 9,0 ₽" in final
        assert "✅ <b>deepseek-v4-flash</b>" in final and "OpenRouter $0.0012 ≈ 0,1 ₽" in final
        assert "списана с вашего счёта OpenRouter" in final and "/models" in final
        async with sm() as s:
            run = await s.get(CompareRun, 1)
            assert set(run.results) == {"claude-opus-5-5", "deepseek/deepseek-v4-flash"}
            costs = {r.model: r.cost_usd for r in (await s.execute(LlmUsage.__table__.select())).all()}
            assert costs["deepseek/deepseek-v4-flash"] == 0.0012
    finally:
        await engine.dispose()


async def test_self_test_checks_openrouter_key():
    engine, sm = await make_db()
    try:
        async with sm() as s:
            await runtime.set_value(s, "compare_models", "claude-opus-5-5, deepseek/deepseek-v4-flash")
            await s.commit()

        class Ok:
            def __init__(self, name):
                self.name = name

            async def complete_json(self, system, prompt, schema):
                return {"ok": True, "word": "работает"}
        router = FakeRouter(llm=Ok("claude_cli"), by_plan={"deepseek/deepseek-v4-flash": Ok("openrouter:deepseek")})
        bot = AsyncMock()
        st = Settings(bot_token="1:x", owner_ids=[1], openrouter_api_key="sk-or-x")
        await tasks.self_test({"bot": bot, "sessionmaker": sm, "settings": st, "llm": router},
                              chat_id=1, status_message_id=2)
        text = bot.edit_message_text.await_args.args[0]
        assert "✅ OpenRouter (deepseek-v4-flash): <code>openrouter:deepseek</code>" in text
        assert "бот его не видит" not in text
        bot = AsyncMock()
        await tasks.self_test({"bot": bot, "sessionmaker": sm, "settings": ST, "llm": router},
                              chat_id=1, status_message_id=2)
        assert "Ключ OpenRouter: бот его не видит" in bot.edit_message_text.await_args.args[0]
    finally:
        await engine.dispose()


# ---------- конспекты пользователей через OpenRouter ----------

TIERED = dict(bot_token="1:x", owner_ids=[1], anthropic_model_free="claude-haiku-5-5",
              anthropic_model_premium="claude-sonnet-5-5")


def test_user_summaries_go_through_openrouter_without_claude_key():
    assert factory.openrouter_id("claude-sonnet-5-5") == "anthropic/claude-sonnet-5.5"
    assert factory.openrouter_id("claude-haiku-4-5-20251001") == "anthropic/claude-haiku-4.5"
    assert factory.openrouter_id("deepseek/deepseek-v4-flash") == "deepseek/deepseek-v4-flash"

    nothing = Settings(**TIERED)
    assert not factory.public_ready(nothing)
    with pytest.raises(LLMError, match="нет ключа Claude API или OpenRouter"):
        LLMRouter(nothing).for_plan("free")

    only_or = Settings(**TIERED, openrouter_api_key="sk-or-x")
    r = LLMRouter(only_or)
    assert factory.public_ready(only_or)
    assert r.for_plan("free").name == "openrouter:anthropic/claude-haiku-5.5"
    assert r.for_plan("premium").name == "openrouter:anthropic/claude-sonnet-5.5"
    assert r.rank_for("premium") == 2 and r.rank_for("free") == 1

    both = Settings(**TIERED, openrouter_api_key="sk-or-x", anthropic_api_key="sk-ant-x")
    r = LLMRouter(both)
    assert r.for_plan("free").name == "anthropic:claude-haiku-5-5"            # ключ Claude есть — напрямую
    r.use_runtime(runtime.Runtime({"model_free": "deepseek/deepseek-v4-flash", "model_premium": ""}))
    assert r.for_plan("free").name == "openrouter:deepseek/deepseek-v4-flash"
    assert r.for_plan("premium").name == "anthropic:claude-sonnet-5-5"

    only_claude = Settings(**TIERED, anthropic_api_key="sk-ant-x")
    assert factory.public_ready(only_claude)
    assert not factory.public_ready(only_claude, {"free": "deepseek/deepseek-v4-flash"})   # нужен ключ OpenRouter


def test_tier_model_setting():
    assert runtime.parse("model_free", "-") == "" and runtime.parse("model_premium", "") == ""
    assert runtime.parse("model_free", "DeepSeek/DeepSeek-V4-Flash") == "deepseek/deepseek-v4-flash"
    assert runtime.parse("model_premium", "claude-opus-5-5") == "claude-opus-5-5"
    with pytest.raises(ValueError, match="одна модель"):
        runtime.parse("model_premium", "claude-opus-5-5, claude-haiku-5-5")
    with pytest.raises(ValueError, match="Не похоже на модель"):
        runtime.parse("model_free", "gpt")


async def test_tier_models_chosen_in_bot_are_used_and_shown(fake_catalog):
    engine, sm = await make_db(users=(1, 2))
    try:
        st = Settings(**TIERED, openrouter_api_key="sk-or-x")
        router = LLMRouter(st)
        async with sm() as s:
            await runtime.set_value(s, "model_free", "deepseek/deepseek-v4-flash")
            await s.commit()
        assert await tasks._plan_key({"sessionmaker": sm, "settings": st, "llm": router}, 2) == "free"
        assert router.for_plan("free").name == "openrouter:deepseek/deepseek-v4-flash"

        async with sm() as s:
            text, _ = await admin.admin_view(s, st, 1)
        assert "✅ Нейросеть для конспектов" in text
        assert "бесплатный — <b>DeepSeek V4 Flash</b> через OpenRouter" not in text   # в /admin — короткое имя
        assert "бесплатный — <b>deepseek-v4-flash</b> через OpenRouter" in text
        assert "Премиум — <b>Sonnet 5.5</b> через OpenRouter" in text

        m = msg("/models")
        await admin.models_cmd(m, st, sm)
        text = m.answer.await_args.args[0]
        assert "👥 <b>Конспекты пользователей</b>" in text
        assert "• Бесплатный — DeepSeek V4 Flash ≈ 0,4 ₽" in text
        assert "• Премиум — Sonnet 5.5 (через OpenRouter) ≈" in text
        assert "/set model_free" in text
    finally:
        await engine.dispose()



def test_pick_skips_models_unfit_for_summaries():
    """Новинки «не для текста» (картинки, :batch, :tee, юристы, код, слишком дорогие) не занимают места компании —
    иначе её обычные модели (например, GPT) в список не попадали."""
    def m(id_, name, prompt, completion, days_old, outputs=("text",)):
        return {**_m(id_, name, prompt, completion, days_old=days_old), "architecture": {"output_modalities": list(outputs)}}
    raw = [
        m("openai/gpt-6", "OpenAI: GPT-6", 0.00000125, 0.00001, 60),
        m("openai/gpt-6-mini", "OpenAI: GPT-6 mini", 0.00000025, 0.000002, 60),
        m("openai/gpt-6-pro", "OpenAI: GPT-6 Pro", 0.000015, 0.00012, 10),              # ≈ 85 ₽ за конспект
        m("openai/gpt-image-2", "OpenAI: GPT Image 2", 0.000005, 0.00004, 5, ("image", "text")),
        m("openai/gpt-6-codex", "OpenAI: GPT-6 Codex", 0.00000125, 0.00001, 3),
        m("openai/gpt-6:batch", "OpenAI: GPT-6 (batch)", 0.0000006, 0.000005, 2),
        m("google/gemini-nano-banana-3", "Google: Nano Banana 3", 0.000002, 0.00003, 1, ("image", "text")),
        m("google/gemini-4-flash", "Google: Gemini 4 Flash", 0.0000003, 0.0000025, 30),
        m("deepseek/deepseek-v5:tee", "DeepSeek: V5 (TEE)", 0.000002, 0.000008, 1),
        m("z-ai/glm-6-legal", "Z.ai: GLM 6 Legal", 0.000001, 0.000004, 1),
        m("mistralai/devstral-3", "Mistral: Devstral 3", 0.0000004, 0.000002, 1),
        m("z-ai/glm-6", "Z.ai: GLM 6", 0.000001, 0.000004, 20),
    ]
    picked = [x.id for x in catalog.pick([y for y in map(catalog._parse, raw) if y], NOW)]
    assert sorted(picked) == sorted(["openai/gpt-6", "openai/gpt-6-mini", "google/gemini-4-flash", "z-ai/glm-6"])
    assert catalog._parse(raw[3]).outputs == frozenset({"image", "text"}) and catalog._parse(raw[0]).text_only



def test_mini_models_are_listed_next_to_newest():
    """У компании выходит много новинок — облегчённые модели (mini) старше, но в список всё равно попадают."""
    raw = [_m(f"openai/sol-{i}", f"OpenAI: Sol {i}", 0.000002, 0.00001, days_old=10 + i) for i in range(4)] + [
        _m("openai/gpt-6-mini", "OpenAI: GPT-6 mini", 0.0000002, 0.000001, days_old=200),
        _m("openai/gpt-6-nano", "OpenAI: GPT-6 nano", 0.00000005, 0.0000004, days_old=210),
        _m("openai/gpt-5-mini", "OpenAI: GPT-5 mini", 0.0000003, 0.000002, days_old=300)]
    picked = [m.id for m in catalog.pick([x for x in map(catalog._parse, raw) if x], NOW)]
    assert picked == ["openai/gpt-6-nano", "openai/gpt-6-mini", "openai/sol-0", "openai/sol-1", "openai/sol-2"]
    text = catalog.view([x for x in map(catalog._parse, raw) if x], ["claude-opus-5-5"], (15_000, 6_000), True, 90)
    assert "<b>OpenAI</b>" in text and "GPT-6 mini" in text and "• Fable 5.2 — ≈ 32 ₽" in text


def test_claude_model_names_do_not_mix():
    assert [llm_usage.model_id(x) for x in ("claude-opus-5", "claude-opus-5-5", "claude-haiku-4-5-20251001")] == [
        "claude-opus-5", "claude-opus-5-5", "claude-haiku-4-5"]
    assert llm_usage.title("claude-sonnet-4-6") == "Sonnet 4.6" and catalog.parse_models("claude-fable-5-2") == [
        "claude-fable-5-2"]

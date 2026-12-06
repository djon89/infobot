"""/costs: токены нейросети (оценка и точные записи), трафик, расходы на человека."""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import costs, llm_usage
from app.bot import admin
from app.config import Settings
from app.db import repo
from app.db.models import DownloadLog, LlmUsage, Video
from app.services.llm.anthropic_api import AnthropicProvider
from app.services.llm.claude_cli import ClaudeCliProvider
from tests.fixtures_summary import SUMMARY
from tests.helpers import make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def test_prices_and_model_names():
    assert llm_usage.model_id("opus") == "claude-opus-5-5"
    assert llm_usage.model_id("anthropic:claude-sonnet-5-5") == "claude-sonnet-5-5"
    assert llm_usage.model_id("claude-opus-5-5[1m]") == "claude-opus-5-5"
    assert llm_usage.price("claude-opus-5-5", 1_000_000, 0) == 4.0
    assert llm_usage.price("claude-opus-5-5", 0, 1_000_000) == 20.0
    assert round(llm_usage.price("claude-haiku-5-5", 10_000, 7_000), 4) == 0.0045


def test_estimate_uses_language_and_summary_size():
    segs = [[i * 5, "обычная русская речь в видео про сон и спорт"] for i in range(300)]   # ~25 минут
    ru = Video(id="r" * 11, title="Т", language="ru", segments=segs, summary="я" * 10_000)
    en = Video(id="e" * 11, title="T", language="en", segments=segs, summary="я" * 10_000)
    (ri, ro), (ei, eo) = costs.estimate_summary(ru), costs.estimate_summary(en)
    assert 7_000 < ri < 9_000 and ei < ri and ro == eo                    # русский текст дробится на больше токенов
    assert 6_500 < ro < 7_000                                             # конспект + размышления модели


async def test_cli_and_api_report_usage():
    cli = ClaudeCliProvider()
    with llm_usage.collect() as spent:
        cli._report({"usage": {"input_tokens": 9000, "output_tokens": 5000, "cache_read_input_tokens": 100},
                     "modelUsage": {"claude-opus-5-5": {}}, "total_cost_usd": 0.137})
    assert spent == [{"model": "claude-opus-5-5", "provider": "claude_cli", "input_tokens": 9000, "output_tokens": 5000,
                      "cache_read": 100, "cache_write": 0, "cost_usd": 0.137}]
    cli._report({"usage": {"input_tokens": 1}})                            # вне collect() — ничего не ломается

    msg_ = MagicMock(stop_reason="end_turn", model="claude-sonnet-5-5",
                     usage=MagicMock(input_tokens=1000, output_tokens=500, cache_read_input_tokens=0,
                                     cache_creation_input_tokens=0),
                     content=[MagicMock(type="text", text='{"ok": true}')])
    api = AnthropicProvider("k", "claude-sonnet-5-5")
    api._call = AsyncMock(return_value=msg_)
    with llm_usage.collect() as spent:
        assert await api.complete_json("s", "p", {"type": "object"}) == {"ok": True}
    assert spent[0]["model"] == "claude-sonnet-5-5" and spent[0]["cost_usd"] == pytest.approx(0.007)


async def test_costs_report(sm):
    segs = [[i * 5, "обычная русская речь в видео про сон и спорт"] for i in range(300)]
    async with sm() as s:
        s.add(Video(id="v" * 11, title="Т", language="ru", segments=segs, summary=json.dumps(SUMMARY, ensure_ascii=False)))
        for uid, provider in ((1, "claude_cli"), (2, "anthropic:claude-opus-5-5"), (2, None)):
            j = await repo.create_job(s, uid, "v" * 11)
            await repo.finish_job(s, j.id, True, provider)
        s.add(DownloadLog(user_id=2, video_id="v" * 11, quality="720", bytes=300 * 2**20))
        s.add(DownloadLog(user_id=2, video_id="v" * 11, quality="720", bytes=300 * 2**20, cached=True))
        await s.commit()
        text = await costs.build_costs(s, [1])
    assert "Конспектов: 3 (написала модель: 2" in text and "Opus 5.5 $" in text and "Haiku 5.5 $" in text
    assert "Скачано с YouTube: 1 видео, 300 МБ" in text and "1 отправлены из кэша" in text
    assert "Трафик сервера ≈ 600 МБ" in text and "Активных пользователей (кроме вас): 1" in text
    assert "Точные цифры от модели бот записывает с версии 1.18" in text

    with llm_usage.collect() as spent:
        llm_usage.report("opus", 9000, 6000, cost_usd=0.156)
    async with sm() as s:
        await llm_usage.save(s, spent, "summary", 2, "v" * 11)
        await s.commit()
        assert (await s.get(LlmUsage, 1)).cost_usd == 0.156
        text = await costs.build_costs(s, [1])
    assert "✅ Точно, по данным самой модели" in text and "$0.156" in text

    m = msg("/costs")
    await admin.costs_cmd(m, ST, sm)
    assert "Расходы бота за 30 дней" in m.answer.await_args.args[0]
    m = msg("/costs", uid=2)                                               # только владельцу
    await admin.costs_cmd(m, ST, sm)
    m.answer.assert_not_awaited()

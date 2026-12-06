"""«🧪 Конспект ×3» у владельца: один конспект от трёх моделей для сравнения."""
import copy
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import llm_usage
from app.bot import handlers
from app.bot import keyboards as kb
from app.config import Settings
from app.db.models import LlmUsage, Video
from app.downloads import DlOption
from app.services.llm.base import LLMError
from app.services.llm.claude_cli import ClaudeCliProvider
from app.services.llm.factory import LLMRouter
from app.worker import tasks
from tests.fixtures_summary import SUMMARY
from tests.helpers import FakeRouter, cb, make_db

ST = Settings(bot_token="1:x", owner_ids=[1])
VID = "dQw4w9WgXcQ"


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    async with sm() as s:
        s.add(Video(id=VID, title="Сон и спорт", author="Канал", language="ru", is_generated=False,
                    segments=[[0, "привет"], [61, "мир"], [700, "пока"]]))
        await s.commit()
    yield sm
    await engine.dispose()


def test_router_gives_each_model_through_owner_subscription():
    r = LLMRouter(Settings(bot_token="1:x", llm_provider_owner="claude_cli"))
    p = r.for_compare("claude-haiku-5-5")
    assert isinstance(p, ClaudeCliProvider) and p._model == "claude-haiku-5-5"
    assert r.for_compare("claude-opus-5-5") is not p and r.for_compare("claude-haiku-5-5") is p


def test_button_only_for_owner():
    def datas(board):
        return [b.callback_data for row in board.inline_keyboard for b in row]
    assert f"s3:{VID}" in datas(kb.video_card(VID, DlOption("720"), compare=True))
    assert f"s3:{VID}" not in datas(kb.video_card(VID, DlOption("720")))
    assert f"s3:{VID}" in datas(kb.summary_actions(VID, DlOption("720"), compare=True))
    assert f"s3:{VID}" not in datas(kb.summary_actions(VID, DlOption("720")))


async def test_callback_only_for_owner(sm):
    arq = AsyncMock()
    await handlers.compare_cb(cb(f"s3:{VID}", uid=2), ST, sm, arq)
    arq.enqueue_job.assert_not_awaited()
    await handlers.compare_cb(cb(f"s3:{VID}", uid=1), ST, sm, arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "compare_summaries" and a.kwargs["video_id"] == VID and a.kwargs["user_id"] == 1


class Model:
    def __init__(self, name, fail=False, tokens=(10_000, 7_000)):
        self.name, self.fail, self.tokens = name, fail, tokens

    async def complete_json(self, system, prompt, schema):
        if self.fail:
            raise LLMError("лимит подписки")
        llm_usage.report(self.name, *self.tokens, provider="claude_cli")
        return copy.deepcopy(SUMMARY)


async def test_three_summaries_and_comparison(sm):
    router = FakeRouter(by_plan={"claude-opus-5-5": Model("claude-opus-5-5"),
                                 "claude-sonnet-5-5": Model("claude-sonnet-5-5"),
                                 "claude-haiku-5-5": Model("claude-haiku-5-5", fail=True)})
    bot = AsyncMock()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": router, "transcripts": MagicMock()}
    await tasks.compare_summaries(ctx, user_id=1, chat_id=10, video_id=VID, status_message_id=5)
    articles = [c.kwargs["rich_message"].blocks for c in bot.send_rich_message.await_args_list]
    badges = sorted(b[0].text[0].text for b in articles)
    assert badges == ["🧪 Opus 5.5", "🧪 Sonnet 5.5"]                   # каждый конспект подписан своей моделью
    assert all(b[1].text.startswith("Сон важнее") for b in articles)
    final = bot.send_message.await_args.args[1]
    assert "Сравнение моделей" in final and "✅ <b>Opus 5.5</b>" in final and "по API $0.180" in final
    assert "10,0 тыс. → 7,0 тыс. токенов" in final and "❌ <b>Haiku 5.5</b> — лимит подписки" in final
    async with sm() as s:
        rows = (await s.execute(LlmUsage.__table__.select())).all()
        assert {r.kind for r in rows} == {"compare"} and len(rows) == 2
        assert (await s.get(Video, VID)).summary is None                 # общий кэш конспектов не тронут

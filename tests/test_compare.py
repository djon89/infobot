"""«🧪 Конспект ×3» у владельца: один конспект от трёх моделей для сравнения."""
import copy
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import llm_usage
from app.bot import handlers
from app.bot import keyboards as kb
from app.config import Settings
from app.db import repo
from app.db.models import LlmUsage, Video
from app.downloads import DlOption
from app.services.llm.base import LLMError
from app.services.llm.claude_cli import ClaudeCliProvider
from app.services.llm.factory import LLMRouter
from app.services import judge
from app.services.transcript.base import Segment, Transcript
from app.services.youtube import VideoMeta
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


# ---------- «⚖️ Сравнить их»: Opus оценивает конспекты вслепую ----------

class Judge:
    name = "claude_cli"

    def __init__(self):
        self.prompt = None

    async def complete_json(self, system, prompt, schema):
        self.prompt = prompt
        llm_usage.report("claude-opus-5-5", 30_000, 4_000, provider="claude_cli")
        good = {"accuracy": 9, "completeness": 9, "usefulness": 8, "clarity": 9, "timecodes": 8,
                "fabrications": [], "omissions": [], "strengths": ["Точные цифры из исследований"], "enough": True}
        weak = {"accuracy": 5, "completeness": 6, "usefulness": 6, "clarity": 7, "timecodes": 4,
                "fabrications": [{"claim": "Кофе полезен перед сном", "why": "в видео сказано обратное", "t": 61}],
                "omissions": ["Роль режима"], "strengths": [], "enough": False}
        return {"main_ideas": ["Сон важнее"], "verdict": "Разница заметна: один из конспектов искажает вывод.",
                "summaries": [{"label": "A", **weak}, {"label": "B", **good}]}


async def test_judge_flow(sm, monkeypatch):
    router = FakeRouter(by_plan={"claude-opus-5-5": Model("claude-opus-5-5"),
                                 "claude-sonnet-5-5": Model("claude-sonnet-5-5"),
                                 "claude-haiku-5-5": Model("claude-haiku-5-5", fail=True)})
    bot = AsyncMock()
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": router, "transcripts": MagicMock()}
    await tasks.compare_summaries(ctx, user_id=1, chat_id=10, video_id=VID, status_message_id=5)
    button = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "⚖️ Сравнить их — оценит Opus 5.5" and button.callback_data == "cj:1"

    arq = AsyncMock()
    await handlers.judge_cb(cb("cj:1", uid=2), ST, sm, arq)                 # чужому — нет
    arq.enqueue_job.assert_not_awaited()
    await handlers.judge_cb(cb("cj:1", uid=1), ST, sm, arq)
    assert arq.enqueue_job.await_args.args[0] == "judge_summaries" and arq.enqueue_job.await_args.kwargs["run_id"] == 1

    judge_llm = Judge()
    ctx["llm"] = FakeRouter(by_plan={"claude-opus-5-5": judge_llm})
    monkeypatch.setattr(tasks.judge, "blind", lambda models, rng=None: {"A": "claude-sonnet-5-5", "B": "claude-opus-5-5"})
    async with sm() as s:                                                      # текст видео — из базы
        await repo.save_transcript(s, VideoMeta(VID, "Сон и спорт", "Канал"),
                                   Transcript(VID, "ru", False, [Segment(0, "привет"), Segment(61, "мир")], "t"))
        await s.commit()
    await tasks.judge_summaries(ctx, run_id=1, chat_id=10, status_message_id=9)
    p = judge_llm.prompt
    assert "<transcript>" in p and '<summary label="A">' in p and '<summary label="B">' in p
    assert not any(w in p for w in ("Opus", "Sonnet", "Haiku", "claude-"))  # модели скрыты
    text = bot.send_message.await_args.args[1]
    assert text.index("🥇 <b>Opus 5.5</b> — 8,7 из 10") < text.index("🥈 <b>Sonnet 5.5</b> — 5,7 из 10")
    assert "❗ Выдумка (01:01): Кофе полезен перед сном" in text and "✔️ Выдумок не найдено" in text
    assert "➖ Упустил: Роль режима" in text and "⚠️ читателю не хватит" in text
    assert "📊 За все сравнения (1 видео): Opus 5.5 8,7 · Sonnet 5.5 5,7" in text
    async with sm() as s:
        from app.db.models import CompareRun
        run = await s.get(CompareRun, 1)
        assert run.judge["mapping"] == {"A": "claude-sonnet-5-5", "B": "claude-opus-5-5"}
        kinds = {r.kind for r in (await s.execute(LlmUsage.__table__.select())).all()}
        assert "judge" in kinds


def test_blind_labels_are_shuffled():
    import random
    seen = {tuple(judge.blind(["o", "s", "h"], random.Random(i)).values()) for i in range(20)}
    assert len(seen) > 1 and all(sorted(x) == ["h", "o", "s"] for x in seen)
    assert judge.score({"accuracy": 10, "completeness": 10, "usefulness": 10, "clarity": 10, "timecodes": 10}) == 10.0
    assert judge.score({"accuracy": 99, "completeness": 0, "usefulness": 5, "clarity": 5, "timecodes": 5}) == 5.5   # 99 → 10, 0 → 1

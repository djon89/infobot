"""/bench: проверка моделей сразу на нескольких видео — план, прогон, оценка вслепую, сводка и файл."""
import copy
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import bench, llm_usage
from app.bot import admin
from app.config import Settings
from app.db.models import BotMeta, CompareRun, Video
from app.services import judge
from app.services.llm import catalog
from app.services.transcript.base import TranscriptError
from app.worker import tasks
from tests.fixtures_summary import SUMMARY
from tests.helpers import buttons, cb, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], llm_provider_owner="claude_cli")


def video(i: int, minutes: int) -> Video:
    segs = [[s * 60, f"фраза {s}"] for s in range(minutes + 1)]
    return Video(id=f"video{i:06d}", title=f"Видео {i}", author="Канал", language="ru", is_generated=False,
                 segments=segs)


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    async with sm() as s:
        for i, minutes in enumerate((3, 8, 15, 25, 40, 60, 95), 1):
            s.add(video(i, minutes))
        s.add(Video(id="nosegments1", title="Без текста", segments=None))
        await s.commit()
    yield sm
    await engine.dispose()


async def test_picks_videos_of_different_length(sm):
    async with sm() as s:
        picked = await bench.pick_videos(s)
    durations = [bench.duration(v) for v in picked]
    assert len(picked) == 5 and durations[0] == 180 and durations[-1] == 95 * 60 and durations == sorted(durations)


async def test_plan_then_start(sm, monkeypatch):
    monkeypatch.setattr(catalog, "fetch", AsyncMock(side_effect=catalog.CatalogError("нет")))
    m = msg("/bench", uid=2)
    await admin.bench_cmd(m, MagicMock(args=None), ST, sm)
    m.answer.assert_not_awaited()                                          # не владельцу — молчим
    m = msg("/bench")
    await admin.bench_cmd(m, MagicMock(args=None), ST, sm)
    text, kb = m.answer.await_args.args[0], m.answer.await_args.kwargs["reply_markup"]
    assert "Видео (5)" in text and "Opus 5.5, Sonnet 5.5, Haiku 5.5" in text and "по вашей подписке" in text
    assert buttons(kb) == ["bench:go", "bench:no"]

    m = msg("/bench https://youtu.be/video000002 https://youtu.be/AAAAAAAAAAA")   # свои ссылки
    await admin.bench_cmd(m, MagicMock(args="https://youtu.be/video000002 https://youtu.be/AAAAAAAAAAA"), ST, sm)
    assert "Видео (2)" in m.answer.await_args.args[0] and "Видео 2" in m.answer.await_args.args[0]
    arq = AsyncMock()
    await admin.bench_cb(cb("bench:go"), ST, sm, arq)
    a = arq.enqueue_job.await_args
    assert a.args[0] == "bench_models" and a.kwargs["video_ids"] == ["video000002", "AAAAAAAAAAA"]
    async with sm() as s:
        assert await s.get(BotMeta, admin.BENCH_KEY + "1") is None              # план использован
    arq = AsyncMock()
    await admin.bench_cb(cb("bench:go"), ST, sm, arq)                          # второй раз — устарел
    arq.enqueue_job.assert_not_awaited()


class Smart:
    """Пишет конспект или, если это судья, оценивает: лучше всех — конспект под буквой A."""

    def __init__(self, name, fail=False):
        self.name, self.fail = name, fail

    async def complete_json(self, system, prompt, schema):
        if system == judge.SYSTEM:
            llm_usage.report("claude-opus-5-5", 30_000, 3_000, provider="claude_cli")
            labels = [lab for lab in judge.LABELS if f'<summary label="{lab}">' in prompt]
            items = [{"label": lab, "accuracy": 9 - i, "completeness": 8, "usefulness": 8, "clarity": 8, "timecodes": 7,
                      "fabrications": [{"claim": "лишнее", "why": "нет в видео", "t": 60}] if i else [],
                      "omissions": ["мысль"] if i else [], "strengths": ["конкретика"], "enough": i == 0}
                     for i, lab in enumerate(labels)]
            return {"main_ideas": ["главное"], "verdict": "Разница небольшая.", "summaries": items}
        if self.fail:
            from app.services.llm.base import LLMError
            raise LLMError("модель недоступна")
        llm_usage.report(self.name, 10_000, 3_000, provider="claude_cli")
        return copy.deepcopy(SUMMARY)


class Router:
    def __init__(self, failing=()):
        self.models = {}
        self.failing = set(failing)

    def for_compare(self, model):
        return self.models.setdefault(model, Smart(model, fail=model in self.failing))


async def test_bench_runs_judges_and_reports(sm):
    bot = AsyncMock()
    transcripts = MagicMock(get=AsyncMock(side_effect=TranscriptError("нет субтитров")))
    ctx = {"bot": bot, "sessionmaker": sm, "settings": ST, "llm": Router(failing={"claude-haiku-5-5"}),
           "transcripts": transcripts}
    ids = ["video000001", "video000005", "AAAAAAAAAAA"]
    await tasks.bench_models(ctx, user_id=1, chat_id=10, video_ids=ids, status_message_id=5)
    text = "\n".join(c.args[1] for c in bot.send_message.await_args_list)
    assert "Итоги проверки моделей</b> · 3 видео, оценено 2" in text
    assert "🥇" in text and "Opus 5.5" in text and "Sonnet 5.5" in text
    assert "Haiku 5.5</b> — не оценена: ошибки на всех видео" in text
    assert "⚠️ не получилось получить текст видео" in text and "Видео 5 (40 мин)" in text
    doc = bot.send_document.await_args
    md = doc.args[1].data.decode()
    assert doc.args[1].filename.startswith("Проверка моделей") and "| Модель | Балл |" in md
    assert "### Haiku 5.5 — ошибка" in md and "модель недоступна" in md and "Итог судьи:** Разница небольшая." in md
    async with sm() as s:
        runs = (await s.execute(CompareRun.__table__.select())).all()
        assert len(runs) == 2 and all(r.judge for r in runs)


def test_aggregate_counts_wins_errors_and_criteria():
    runs = [
        {"results": {"a": {"summary": {}, "sec": 10, "cost": 0.01}, "b": {"summary": {}, "sec": 20, "cost": 0.02},
                     "c": {"error": "сбой"}},
         "ranked": [{"model": "a", "score": 8.5, "accuracy": 9, "enough": True, "fabrications": []},
                    {"model": "b", "score": 7.0, "accuracy": 7, "enough": False, "fabrications": [{}, {}]}]},
        {"results": {"a": {"summary": {}, "sec": 30, "cost": 0.01}, "b": {"summary": {}, "sec": 10, "cost": 0.02}},
         "ranked": [{"model": "b", "score": 9.0, "accuracy": 9, "enough": True, "fabrications": []},
                    {"model": "a", "score": 8.0, "accuracy": 8, "enough": True, "fabrications": []}]},
    ]
    stats = {st.model: st for st in bench.aggregate(runs, ["a", "b", "c"])}
    assert round(stats["a"].avg, 2) == 8.25 and stats["a"].wins == 1 and stats["a"].enough == 2
    assert stats["b"].fabrications == 2 and stats["b"].wins == 1 and stats["c"].errors == ["сбой"]
    assert [st.model for st in bench.aggregate(runs, ["a", "b", "c"])] == ["a", "b", "c"]

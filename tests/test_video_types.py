"""Тип видео: модель определяет его первым и пишет конспект по правилам типа; читатель видит тип в начале."""
import copy

from app import render
from app.services import summarizer, video_types
from app.services.transcript.base import Segment, Transcript
from app.services.youtube import VideoMeta
from tests.fixtures_summary import SUMMARY

META = VideoMeta("dQw4w9WgXcQ", "Как Notion строил продукт", "Канал")
TR = Transcript("dQw4w9WgXcQ", "ru", False, [Segment(0, "привет"), Segment(600, "пока")], "t")


class LLM:
    name = "fake"

    def __init__(self, extra):
        self.extra, self.system, self.schema = extra, None, None

    async def complete_json(self, system, prompt, schema):
        self.system, self.schema = system, schema
        return {**copy.deepcopy(SUMMARY), **self.extra}


def test_prompt_and_schema_know_every_type():
    for slug, t in video_types.TYPES.items():
        assert f"• {slug} — {t.label}" in summarizer.SYSTEM
    props = summarizer.SUMMARY_SCHEMA["properties"]
    assert list(props)[:3] == ["video_type", "type_note", "participants"]   # тип — до конспекта
    assert props["video_type"]["enum"] == list(video_types.TYPES)
    assert {"video_type", "type_note", "participants"} <= set(summarizer.SUMMARY_SCHEMA["required"])
    assert "Не давай собственных финансовых советов" in summarizer.SYSTEM and "не принимай ничью сторону" in summarizer.SYSTEM


async def test_interview_summary_shows_type_people_and_note():
    llm = LLM({"video_type": "interview", "type_note": "Интервью с основателем Notion — в центре его взгляды.",
               "participants": [{"name": "Иван Жао", "role": "гость, основатель Notion"}, {"name": "", "role": "x"},
                                "мусор", {"name": "Ведущий", "role": ""}]})
    d = await summarizer.summarize(llm, META, TR)
    assert d["participants"] == [{"name": "Иван Жао", "role": "гость, основатель Notion"}, {"name": "Ведущий", "role": ""}]
    blocks = render.summary_blocks(META, d)
    badge = blocks[2].text
    assert badge[0].text == "🎙 Интервью" and badge[2] == "Иван Жао — гость, основатель Notion; Ведущий"
    assert blocks[3].text.text.startswith("Интервью с основателем Notion")
    assert blocks[4].type == "blockquote"                                    # дальше — как обычно
    html = render.summary_html(META, d)
    assert "<b>🎙 Интервью</b> · Иван Жао — гость, основатель Notion; Ведущий" in html and "<i>Интервью с основателем" in html
    md = render.summary_markdown(META, d)
    assert "**🎙 Интервью** · Иван Жао — гость, основатель Notion; Ведущий" in md
    short = render.short_blocks(META, d)
    assert short[2].text[0].text == "🎙 Интервью" and short[3].type == "blockquote"   # в короткой — без заметки
    prompt = summarizer.deep_dive_prompt(META, d, 0, TR)
    assert "Тип видео: Интервью (Иван Жао — гость, основатель Notion; Ведущий). Поэтому передай взгляды" in prompt


async def test_unknown_or_missing_type():
    d = await summarizer.summarize(LLM({"video_type": "podcast??", "participants": []}), META, TR)
    assert d["video_type"] == "other" and render.summary_blocks(META, d)[2].type == "blockquote"   # «Другое» без значка
    old = copy.deepcopy(SUMMARY)                                              # старые конспекты — как раньше
    assert video_types.badge(old) == ("", "", "")
    assert render.summary_blocks(META, old)[2].type == "blockquote"
    assert "Тип видео" not in summarizer.deep_dive_prompt(META, old, 0, TR)

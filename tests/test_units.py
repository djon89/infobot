import json
import stat
from types import SimpleNamespace as NS

import pytest

from app.services.llm.claude_cli import ClaudeCliProvider
from app.services.llm.base import LLMError
from app.services.transcript.base import Segment, Transcript
from app.services.transcript.yta import pick_transcript
from app.services.youtube import extract_video_ids
from app.telegram_format import md_to_tg_html, safe_filename, split_message


def test_extract_ids():
    text = ("смотри https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10 и https://youtu.be/abcdefghijk?si=x "
            "и youtube.com/shorts/ZZZZZZZZZZZ и m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ "
            "и https://www.youtube.com/live/LLLLLLLLLLL")
    assert extract_video_ids(text) == ["dQw4w9WgXcQ", "abcdefghijk", "ZZZZZZZZZZZ", "LLLLLLLLLLL"]
    assert extract_video_ids("https://example.com/watch?v=dQw4w9WgXcQ") == []


def t(lang, gen):
    return NS(language_code=lang, is_generated=gen)


def test_pick_transcript():
    # ручные на языке оригинала важнее ручных на ru
    assert pick_transcript([t("ru", False), t("en", False), t("en", True)], ["ru"]).language_code == "en"
    # нет ручных на оригинале → ручные на предпочитаемом языке
    assert pick_transcript([t("ru", False), t("de", True)], ["ru"]).language_code == "ru"
    # только авто
    assert pick_transcript([t("de", True)], ["ru"]).is_generated
    assert pick_transcript([], ["ru"]) is None


def test_timestamps():
    tr = Transcript("x", "ru", True, [Segment(5.2, "привет"), Segment(3725, "мир")], "t")
    assert tr.as_timestamped() == "[00:05] привет\n[1:02:05] мир"


def test_md_to_html():
    out = md_to_tg_html("**О чём** <b>видео</b>\n- пункт *важно*\n# Заголовок")
    assert out == "<b>О чём</b> &lt;b&gt;видео&lt;/b&gt;\n• пункт <i>важно</i>\n<b>Заголовок</b>"


def test_split():
    parts = split_message("\n".join(["x" * 100] * 100), limit=1000)
    assert all(len(p) <= 1000 for p in parts) and "".join(parts).count("x") == 10000
    assert split_message("a" * 2500, limit=1000) == ["a" * 1000, "a" * 1000, "a" * 500]


def test_filename():
    assert safe_filename('Как: "учить" / Python?', "конспект.md") == "Как учить Python — конспект.md"


def _fake_claude(tmp_path, payload: dict, code=0):
    p = tmp_path / "claude"
    p.write_text(f"#!/bin/sh\ncat > {tmp_path}/stdin.txt\necho \"$@\" > {tmp_path}/args.txt\n"
                 f"echo '{json.dumps(payload)}'\nexit {code}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


async def test_claude_cli_ok(tmp_path):
    prov = ClaudeCliProvider(binary=_fake_claude(tmp_path, {"is_error": False, "result": "конспект"}))
    assert await prov.complete("sys", "текст") == "конспект"
    assert (tmp_path / "stdin.txt").read_text() == "текст"
    assert "--tools" in (tmp_path / "args.txt").read_text()


async def test_claude_cli_error(tmp_path):
    prov = ClaudeCliProvider(binary=_fake_claude(tmp_path, {"is_error": True, "result": "limit"}))
    with pytest.raises(LLMError):
        await prov.complete("sys", "текст")


def test_summary_clean_and_load():
    import copy
    import json
    from app.services.summarizer import _clean, load_summary
    from tests.fixtures_summary import SUMMARY
    d = copy.deepcopy(SUMMARY)
    d["ideas"][0]["t"] = 99999               # таймкод за пределами видео
    d["ideas"][0]["evidence"][0]["t"] = -5
    d["sections"].reverse()                  # перепутанный порядок
    d["table"] = {"caption": "x", "columns": [], "rows": []}
    out = _clean(d, 600)
    assert out["ideas"][0]["t"] is None and out["ideas"][0]["evidence"][0]["t"] is None
    assert [s["start"] for s in out["sections"]] == [0, 240]
    assert out["table"] is None
    assert load_summary(json.dumps(out)) == out
    assert load_summary("**markdown**") is None and load_summary(json.dumps({"v": 3})) is None


def test_length_plan_scales_with_duration():
    from app.services.summarizer import length_plan
    assert "ideas: 3–4" in length_plan(12 * 60)
    assert "ideas: 4–6" in length_plan(30 * 60)
    assert "ideas: 6–8" in length_plan(80 * 60)
    assert "ideas: 8–10" in length_plan(150 * 60)


def test_timecode_at_end_and_ideas_collapsible():
    from app import render
    from app.services.youtube import VideoMeta
    from tests.fixtures_summary import SUMMARY
    blocks = render.summary_blocks(VideoMeta("dQw4w9WgXcQ", "T", None), SUMMARY)
    details = [b for b in blocks if b.type == "details"]
    first = details[0]
    assert first.summary[0].text == "1. Недосып опасен для сердца." and first.summary[2].startswith("Меньше 6 часов")
    assert [b.type for b in first.blocks] == ["list"]                                  # всё внутри — один список
    items = [it.blocks[0].text for it in first.blocks[0].items]
    assert items[0][0] == "Исследование 4000 взрослых показало связь." and items[0][-1].text == "▶ 01:15"
    assert items[1][0] == "4000 участников"                                            # пояснение — первый пункт
    titles = [d.summary.text if hasattr(d.summary, "text") else "" for d in details]
    assert any("Критический взгляд" in t for t in titles) and any("Содержание видео" in t for t in titles)


def test_html_fallback_and_markdown_escape():
    from app import render
    from app.services.youtube import VideoMeta
    from tests.fixtures_summary import SUMMARY
    meta = VideoMeta("dQw4w9WgXcQ", "A <b> & B", None)
    h = render.summary_html(meta, SUMMARY)
    assert "A &lt;b&gt; &amp; B" in h and "▶ 01:15" in h
    assert render.ts(3725) == "1:02:05"


def test_idea_title_punctuation():
    from app.render import idea_title
    assert idea_title("Точка спокойствия исчезла") == "Точка спокойствия исчезла."
    assert idea_title("Что дальше?") == "Что дальше?" and idea_title(" Итог. ") == "Итог."


@pytest.mark.parametrize("reason, subs, kind, text", [
    ("Sign in to confirm you’re not a bot", [], "blocked", ""),                    # проверка «не бот» — пробуем звук
    ("Войдите, чтобы подтвердить, что вы не бот", [], "blocked", ""),
    ("Video unavailable", ["The uploader has not made this video available in your country"], "blocked", ""),
    (None, [], "blocked", ""),                                                     # причина не указана
    ("This video is private", [], "error", "приватное"),
    ("Join this channel to get access to members-only content like this video", [], "error", "спонсоров"),
    ("This live event will begin in 3 hours.", [], "error", "ещё не началась"),
    ("Премьера состоится 20 декабря", [], "error", "ещё не началась"),
    ("This video requires payment to watch", [], "error", "платное"),
])
async def test_unplayable_video_reasons(monkeypatch, caplog, reason, subs, kind, text):
    """«Видео нельзя воспроизвести»: понятная причина человеку, без тревоги владельцу; временное — распознаём речь."""
    import logging
    from youtube_transcript_api import VideoUnplayable
    from app.services.transcript import yta
    from app.services.transcript.base import Blocked, TranscriptError
    from app.services.transcript.chain import TranscriptChain

    class Api:
        def __init__(self, proxy_config=None):
            pass

        def list(self, video_id):
            raise VideoUnplayable(video_id, reason, subs)
    monkeypatch.setattr(yta, "YouTubeTranscriptApi", Api)
    chain = TranscriptChain([yta.YTATranscriptProvider(["ru"])])
    with caplog.at_level(logging.INFO), pytest.raises(TranscriptError) as e:
        await chain.get("D5g7EId3bvc")
    assert isinstance(e.value, Blocked) is (kind == "blocked") and text in str(e.value)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]           # тревоги владельцу нет

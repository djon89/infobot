"""Конспект видео: промпт, JSON-схема ответа и разбор отдельной части видео подробно.

Модель возвращает структуру (а не готовый текст), поэтому одно и то же содержимое
рендерится в «статью» Telegram, в короткую версию, в .md-файл и в кнопки по разделам.
"""
import json

from app.services import video_types
from app.services.llm.base import LLMError, LLMProvider
from app.services.transcript.base import Transcript
from app.services.youtube import VideoMeta

SCHEMA_VERSION = 4  # поля типа видео (video_type, type_note, participants) необязательны для старых конспектов

# секунда видео или null (anyOf — самая переносимая запись «число или пусто» для строгих JSON-схем)
_SEC = {"anyOf": [{"type": "integer"}, {"type": "null"}]}

_POINT = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "t": _SEC,
    },
    "required": ["text", "t"],
    "additionalProperties": False,
}

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        # тип видео — первым: модель пишет поля по порядку, и правила типа должны действовать на весь конспект
        "video_type": {"type": "string", "enum": list(video_types.TYPES)},
        "type_note": {"type": "string"},
        "participants": {"type": "array", "items": {
            "type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}},
            "required": ["name", "role"], "additionalProperties": False}},
        "headline": {"type": "string"},
        "tldr": {"type": "string"},
        "short": {
            "type": "object",
            "properties": {
                "lead": {"type": "string"},
                "points": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"title": {"type": "string"}, "text": {"type": "string"}},
                    "required": ["title", "text"], "additionalProperties": False}},
                "bottom_line": {"type": "string"},
            },
            "required": ["lead", "points", "bottom_line"],
            "additionalProperties": False,
        },
        "ideas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "essence": {"type": "string"},
                    "details": {"type": "string"},
                    "evidence": {"type": "array", "items": _POINT},
                    "t": _SEC,
                },
                "required": ["title", "essence", "details", "evidence", "t"],
                "additionalProperties": False,
            },
        },
        "table": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "caption": {"type": "string"},
                        "columns": {"type": "array", "items": {"type": "string"}},
                        "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
                    },
                    "required": ["caption", "columns", "rows"],
                    "additionalProperties": False,
                },
            ]
        },
        "quotes": {"type": "array", "items": _POINT},
        "takeaways": {"type": "array", "items": {"type": "string"}},
        "critique": {"type": "array", "items": {"type": "string"}},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "start": {"type": "integer"},
                    "end": {"type": "integer"},
                    "summary": {"type": "string"},
                },
                "required": ["title", "start", "end", "summary"],
                "additionalProperties": False,
            },
        },
        "conclusion": {"type": "string"},
        "watch_advice": {"type": "string"},
    },
    "required": ["video_type", "type_note", "participants", "headline", "tldr", "short", "ideas", "table", "quotes",
                 "takeaways", "critique", "sections", "conclusion", "watch_advice"],
    "additionalProperties": False,
}

SYSTEM = """Ты — редактор, который превращает расшифровку видео в конспект. Читатель хочет быстро \
понять, какие идеи в видео и что из них следует, — а не пересказ «что было на какой минуте».

Главный принцип: конспект строится вокруг СМЫСЛОВ. Выдели ключевые идеи всего видео, собери \
каждую из всех мест, где она звучит, и упорядочь по важности, а не по времени. Таймкоды — только \
ссылка-источник, а не основа структуры. Пиши так, чтобы идею можно было понять и пересказать, \
не смотря видео.

Язык — всегда русский, даже если видео на другом языке. Имена и термины — как в оригинале, \
при первом упоминании пояснение в скобках. Расшифровка может быть автоматической: исправляй \
очевидные ошибки по смыслу, ничего не выдумывай. Конкретика из видео (цифры, имена, примеры, шаги) \
лучше общих слов. Без воды и фраз вроде «в этом видео автор рассказывает». Без Markdown внутри полей.

""" + video_types.prompt_block() + """

Поля ответа:
• headline — главная мысль видео одной фразой до 80 символов (не копия названия; кликбейт — расшифруй).
• tldr — 1–2 предложения: о чём видео и к какому выводу оно приходит.
• short — самостоятельная короткая версия всего видео (для тех, у кого есть минута). Прочитав только её, \
человек должен понять видео целиком: какой вопрос в нём разбирается, как автор рассуждает, к чему приходит. \
Это не первые пункты из ideas и не оглавление, а связный пересказ смысла:
  lead — 2–3 предложения: контекст и главный вопрос видео, ответ на него;
  points — главные мысли, покрывающие всё видео: title — 1–4 слова, text — 1–2 предложения с конкретикой;
  bottom_line — одно предложение: что из этого следует для читателя.
• ideas — ключевые идеи видео по убыванию важности. Для каждой:
  title — 2–6 слов, суть идеи; essence — одно ёмкое предложение: сама мысль (видна сразу);
  details — пояснение: почему так, как работает, что из этого следует (скрыто под спойлером);
  evidence — 1–4 конкретных довода, примера или цифры из видео, каждый с t;
  t — секунда, где идея раскрывается лучше всего.
• table — только если в видео есть то, что естественно ложится в таблицу (сравнение, цифры, \
плюсы/минусы, шаги): 2–5 колонок, до 10 строк, короткие ячейки. Иначе null.
• quotes — самые точные или яркие реальные высказывания (в переводе), с t. Можно пустой список.
• takeaways — практические выводы: что читателю сделать. Пусто, если видео не про практику.
• critique — трезвый взгляд: реклама и интеграции, спорные или не подкреплённые утверждения, \
о чём умолчали. Пусто, если сказать нечего; не придирайся.
• sections — краткое оглавление видео по порядку, без пропусков: title (2–5 слов), start/end в секундах, \
summary — одно предложение. Нужно для навигации, поэтому коротко.
• conclusion — итог в 2–3 предложения: главный вывод и что он значит для читателя.
• watch_advice — одно предложение: стоит ли смотреть целиком, кому, или какой отрезок (с [мм:сс]).

Соблюдай объём из блока <объём> — он зависит от длины видео."""


def length_plan(duration_s: int) -> str:
    """Объём конспекта по длине видео: короткое видео — коротко, подкаст — подробнее."""
    m = duration_s / 60
    if m <= 15:
        return ("Видео короткое. ideas: 3–4; details: 1–2 предложения; evidence: 1–2. short.points: 3. "
                "sections: 2–4. quotes: 0–1. takeaways и critique: до 3.")
    if m <= 45:
        return ("Видео среднее. ideas: 4–6; details: 2–3 предложения; evidence: 1–3. short.points: 3–4. "
                "sections: 3–6. quotes: 0–2. takeaways и critique: до 4.")
    if m <= 100:
        return ("Видео длинное. ideas: 6–8; details: 3–4 предложения; evidence: 2–4. short.points: 4–5. "
                "sections: 5–8. quotes: 1–3. takeaways и critique: до 5.")
    return ("Видео очень длинное (подкаст/лекция). ideas: 8–10; details: 3–5 предложений; evidence: 2–4. "
            "short.points: 5. sections: 6–10. quotes: 2–3. takeaways и critique: до 5.")


def build_prompt(meta: VideoMeta, t: Transcript) -> str:
    kind = "автоматические субтитры" if t.is_generated else "субтитры автора"
    duration = int(t.segments[-1].start) if t.segments else 0
    return (
        f"Видео: {meta.title}\n"
        + (f"Канал: {meta.author}\n" if meta.author else "")
        + f"Длительность: ~{duration // 60} мин\n"
        f"Язык расшифровки: {t.language} ({kind})\n"
        f"<объём>{length_plan(duration)}</объём>\n\n"
        f"<transcript>\n{t.as_timestamped()}\n</transcript>"
    )


def _clean(d: dict, duration: int) -> dict:
    """Подстраховка от мусора: таймкоды в пределах видео, оглавление по порядку."""
    def ok_t(v):
        return v if isinstance(v, int) and 0 <= v <= max(duration, 1) + 5 else None
    for idea in d.get("ideas") or []:
        idea["t"] = ok_t(idea.get("t"))
        for p in idea.get("evidence") or []:
            p["t"] = ok_t(p.get("t"))
    for p in d.get("quotes") or []:
        p["t"] = ok_t(p.get("t"))
    secs = [s for s in d.get("sections") or [] if isinstance(s.get("start"), int)]
    secs.sort(key=lambda s: s["start"])
    for s in secs:
        s["start"] = max(0, min(s["start"], duration))
        s["end"] = max(s["start"], min(s.get("end") or duration, duration or s["start"]))
    d["sections"] = secs
    tbl = d.get("table")
    if tbl and (not tbl.get("columns") or not tbl.get("rows")):
        d["table"] = None
    d["v"] = SCHEMA_VERSION
    return video_types.clean(d)


async def summarize(llm: LLMProvider, meta: VideoMeta, t: Transcript) -> dict:
    duration = int(t.segments[-1].start) if t.segments else 0
    d = await llm.complete_json(SYSTEM, build_prompt(meta, t), SUMMARY_SCHEMA)
    if not d.get("ideas") or not (d.get("short") or {}).get("points"):
        raise LLMError("Модель вернула пустой конспект.")
    return _clean(d, duration)


# ---------- конспект текста: статья, пост, документ ----------

TEXT_SYSTEM = """Ты — редактор, который превращает текст (статью, пост, документ) в конспект. Читатель хочет \
быстро понять, какие идеи в тексте и что из них следует, — а не пересказ по абзацам.

Главный принцип: конспект строится вокруг СМЫСЛОВ. Выдели ключевые идеи всего текста, собери каждую из всех мест, \
где она звучит, и упорядочь по важности. Пиши так, чтобы идею можно было понять и пересказать, не читая оригинал.

Язык — всегда русский, даже если текст на другом языке. Имена и термины — как в оригинале, при первом упоминании \
пояснение в скобках. Ничего не выдумывай: только то, что есть в тексте. Конкретика (цифры, имена, примеры, шаги) \
лучше общих слов. Без воды и фраз вроде «в этой статье автор рассказывает». Без Markdown внутри полей.

Текст разбит на абзацы с номерами [1], [2]… Таймкодов в тексте нет: во всех полях t ставь null.

""" + video_types.prompt_block().replace("Сначала определи тип видео", "Сначала определи тип текста (типы описаны "
                                         "для видео — выбери ближайший по смыслу: статья-объяснение — lecture, "
                                         "инструкция — tutorial, интервью — interview, обзор — review, новость, "
                                         "колонка или мнение — news)") + """

Поля ответа:
• headline — главная мысль текста одной фразой до 80 символов (не копия заголовка; кликбейт — расшифруй).
• tldr — 1–2 предложения: о чём текст и к какому выводу он приходит.
• short — самостоятельная короткая версия всего текста (для тех, у кого есть минута): lead — 2–3 предложения, \
контекст и главный вопрос, ответ на него; points — главные мысли: title — 1–4 слова, text — 1–2 предложения \
с конкретикой; bottom_line — одно предложение: что из этого следует для читателя.
• ideas — ключевые идеи по убыванию важности: title — 2–6 слов; essence — одно ёмкое предложение (видна сразу); \
details — пояснение: почему так, как работает, что следует (под спойлером); evidence — 1–4 конкретных довода, \
примера или цифры из текста; t — null.
• table — только если в тексте есть то, что естественно ложится в таблицу (сравнение, цифры, плюсы/минусы, шаги): \
2–5 колонок, до 10 строк. Иначе null.
• quotes — самые точные или яркие фразы текста (в переводе), t — null. Можно пустой список.
• takeaways — практические выводы: что читателю сделать. Пусто, если текст не про практику.
• critique — трезвый взгляд: реклама, спорные или не подкреплённые утверждения, о чём умолчали. Пусто, если \
сказать нечего; не придирайся.
• sections — краткое оглавление текста по порядку: title (2–5 слов), start/end — номера первого и последнего \
абзаца части, summary — одно предложение. Для короткого поста — 1–3 части.
• conclusion — итог в 2–3 предложения: главный вывод и что он значит для читателя.
• watch_advice — одно предложение: стоит ли читать оригинал целиком, кому и какую часть.

Соблюдай объём из блока <объём> — он зависит от длины текста."""


def text_plan(words: int) -> str:
    if words <= 1200:
        return ("Текст короткий (пост или заметка). ideas: 2–4; details: 1–2 предложения; evidence: 1–2. "
                "short.points: 2–3. sections: 1–3. quotes: 0–1. takeaways и critique: до 3.")
    if words <= 5000:
        return ("Текст средний (статья). ideas: 4–6; details: 2–3 предложения; evidence: 1–3. short.points: 3–4. "
                "sections: 3–6. quotes: 0–2. takeaways и critique: до 4.")
    if words <= 20000:
        return ("Текст длинный (большая статья, отчёт). ideas: 6–8; details: 3–4 предложения; evidence: 2–4. "
                "short.points: 4–5. sections: 5–8. quotes: 1–3. takeaways и critique: до 5.")
    return ("Текст очень длинный (книга, исследование). ideas: 8–10; details: 3–5 предложений; evidence: 2–4. "
            "short.points: 5. sections: 6–10. quotes: 2–3. takeaways и critique: до 5.")


def build_text_prompt(meta: VideoMeta, t: Transcript, truncated: bool = False) -> str:
    words = sum(len(s.text.split()) for s in t.segments)
    numbered = "\n".join(f"[{i + 1}] {s.text}" for i, s in enumerate(t.segments))
    return (f"Текст: {meta.title}\n"
            + (f"Автор или источник: {meta.author}\n" if meta.author else "")
            + f"Объём: ~{words} слов" + (" (дано только начало — текст очень длинный)" if truncated else "") + "\n"
            f"Язык: {t.language}\n"
            f"<объём>{text_plan(words)}</объём>\n\n<text>\n{numbered}\n</text>")


def is_text(t: Transcript | None) -> bool:
    """Это текст (статья, пост, документ), а не речь из видео."""
    return bool(t) and str(t.source or "").startswith("text")


async def summarize_text(llm: LLMProvider, meta: VideoMeta, t: Transcript) -> dict:
    d = await llm.complete_json(TEXT_SYSTEM, build_text_prompt(meta, t), SUMMARY_SCHEMA)
    if not d.get("ideas") or not (d.get("short") or {}).get("points"):
        raise LLMError("Модель вернула пустой конспект.")
    for idea in d.get("ideas") or []:          # таймкодов у текста нет
        idea["t"] = None
        for p in idea.get("evidence") or []:
            p["t"] = None
    for p in d.get("quotes") or []:
        p["t"] = None
    secs = [s for s in d.get("sections") or [] if isinstance(s, dict) and s.get("title")]
    secs.sort(key=lambda s: s["start"] if isinstance(s.get("start"), int) else 0)
    for s in secs:
        s["start"] = s["end"] = None
    d["sections"] = secs
    tbl = d.get("table")
    if tbl and (not tbl.get("columns") or not tbl.get("rows")):
        d["table"] = None
    d["v"], d["kind"] = SCHEMA_VERSION, "text"
    return video_types.clean(d)


def load_summary(raw: str | None) -> dict | None:
    """Конспект из БД. Конспекты старых форматов — None, чтобы пересоздать в новом."""
    if not raw or not raw.lstrip().startswith("{"):
        return None
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return d if d.get("v") == SCHEMA_VERSION else None


# ---------- подробный разбор одной части ----------

DEEP_SCHEMA = {
    "type": "object",
    "properties": {
        "intro": {"type": "string"},
        "blocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "t": _SEC,
                    "paragraphs": {"type": "array", "items": {"type": "string"}},
                    "points": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["title", "t", "paragraphs", "points"],
                "additionalProperties": False,
            },
        },
        "terms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"term": {"type": "string"}, "meaning": {"type": "string"}},
                "required": ["term", "meaning"],
                "additionalProperties": False,
            },
        },
        "bottom_line": {"type": "string"},
    },
    "required": ["intro", "blocks", "terms", "bottom_line"],
    "additionalProperties": False,
}

DEEP_SYSTEM = """Ты подробно разбираешь один фрагмент видео по его расшифровке — так, чтобы \
смотреть этот фрагмент стало не нужно. Пиши по-русски, плотно и конкретно, без воды.

Сохрани всю логику рассуждения спикера: аргументы, примеры, цифры, шаги, оговорки, \
ответы на возражения. Ничего не выдумывай — только то, что есть в расшифровке; очевидные ошибки \
автоматических субтитров исправляй по смыслу.

Поля ответа:
• intro — 1–2 предложения: о чём этот фрагмент и как он связан с видео в целом.
• blocks — 2–6 последовательных смысловых блоков фрагмента. title — 2–6 слов; t — секунда начала блока; \
paragraphs — 1–3 абзаца связного объяснения; points — 0–6 конкретных деталей (цифры, шаги, примеры).
• terms — 0–6 терминов или имён из фрагмента, которые стоит пояснить читателю.
• bottom_line — главный вывод фрагмента в 1–2 предложения.
Не используй Markdown-разметку внутри полей."""


def deep_dive_prompt(meta: VideoMeta, summary: dict, idx: int, t: Transcript) -> str:
    sec = summary["sections"][idx]
    start, end = sec["start"], sec["end"]
    pad = 20
    seg = [s for s in t.segments if start - pad <= s.start <= end + pad]
    part = Transcript(t.video_id, t.language, t.is_generated, seg, t.source)
    outline = "\n".join(f"{i + 1}. {s['title']}" for i, s in enumerate(summary["sections"]))
    kind = video_types.get(summary.get("video_type"))
    label, people, _ = video_types.badge(summary)
    kind_line = (f"Тип видео: {kind.label}" + (f" ({people})" if people else "") + f". Поэтому {kind.deep}.\n"
                 if kind and kind.deep else (f"Участники: {people}\n" if people else ""))
    return (
        f"Видео: {meta.title}\nГлавная мысль видео: {summary.get('headline', '')}\n{kind_line}"
        f"План видео:\n{outline}\n\n"
        f"Разбери подробно часть {idx + 1} «{sec['title']}» ({start}–{end} с).\n\n"
        f"<transcript>\n{part.as_timestamped()}\n</transcript>"
    )


async def deep_dive(llm: LLMProvider, meta: VideoMeta, summary: dict, idx: int, t: Transcript) -> dict:
    d = await llm.complete_json(DEEP_SYSTEM, deep_dive_prompt(meta, summary, idx, t), DEEP_SCHEMA)
    if not d.get("blocks"):
        raise LLMError("Модель вернула пустой разбор.")
    return d

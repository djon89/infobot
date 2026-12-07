"""Оценка конспектов разных моделей (кнопка «⚖️ Сравнить их» у владельца).

Сильная модель читает расшифровку — источник истины — и несколько конспектов одного видео, скрытых под буквами
A, B, C в случайном порядке: так она не узнает свой текст и не будет ему подыгрывать. Оценивает каждый по пяти
критериям от 1 до 10, выписывает выдумки (с таймкодом) и упущенные главные мысли и отвечает, хватит ли конспекта
читателю. Итоговый балл считаем сами — по весам ниже, одинаково для всех сравнений.
"""
import random

from app.render import summary_markdown
from app.services.transcript.base import Transcript
from app.services.youtube import VideoMeta

# критерий → (название для человека, вес в итоговом балле)
CRITERIA = {
    "accuracy": ("Точность", 0.30),
    "completeness": ("Полнота", 0.25),
    "usefulness": ("Польза", 0.20),
    "clarity": ("Язык", 0.15),
    "timecodes": ("Таймкоды", 0.10),
}
LABELS = "ABCDEFGH"   # до 6 моделей в сравнении — с запасом

SYSTEM = """Ты — строгий редактор и фактчекер. Тебе дают расшифровку видео (это единственный источник истины) \
и несколько конспектов этого видео, написанных разными нейросетями. Нейросети скрыты под буквами — не пытайся \
угадать, какая где, оценивай только текст.

Оцени каждый конспект по пяти критериям, целым числом от 1 до 10 (10 — лучше не сделать, 7 — хорошо с мелкими \
недочётами, 5 — заметные проблемы, 3 и ниже — плохо):
- accuracy — точность: нет ли выдумок. Выдумка — утверждение, цифра, имя, цитата или вывод, которых нет в \
расшифровке или которые ей противоречат. Пересказ своими словами и разумное обобщение — не выдумка. Цитаты \
в кавычках сверяй дословно. Одна серьёзная выдумка — не выше 6.
- completeness — полнота: есть ли главные мысли видео. Сначала сам выдели 5–8 главных мыслей по расшифровке, \
потом проверь каждый конспект.
- usefulness — польза: конкретика (цифры, примеры, доводы, что применить) против общих слов; поймёт ли \
читатель видео за 2 минуты.
- clarity — язык: понятный русский, логичная структура, нет повторов, воды и канцелярита.
- timecodes — таймкоды: ведут ли к нужному месту (допуск ±30 секунд). Проверь 3–5 штук.

В fabrications выпиши каждую выдумку или серьёзную неточность: само утверждение, почему это неверно и таймкод \
места в видео (секунды), если оно есть. Не выдумывай недостатков: если ошибок нет, оставь список пустым. \
В omissions — главные мысли видео, которых нет в конспекте. В strengths — 1–3 конкретных достоинства.
В enough ответь, хватит ли этого конспекта читателю, который хочет быстро и без искажений понять видео.
В verdict — 2–4 предложения: насколько конспекты различаются по качеству и заметна ли разница для читателя.
Пиши по-русски, коротко и конкретно."""

_ITEM = {"type": "object", "properties": {"claim": {"type": "string"}, "why": {"type": "string"},
                                          "t": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
         "required": ["claim", "why", "t"], "additionalProperties": False}

SCHEMA = {
    "type": "object",
    "properties": {
        "main_ideas": {"type": "array", "items": {"type": "string"}},
        "summaries": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                **{k: {"type": "integer"} for k in CRITERIA},
                "fabrications": {"type": "array", "items": _ITEM},
                "omissions": {"type": "array", "items": {"type": "string"}},
                "strengths": {"type": "array", "items": {"type": "string"}},
                "enough": {"type": "boolean"},
            },
            "required": ["label", *CRITERIA, "fabrications", "omissions", "strengths", "enough"],
            "additionalProperties": False}},
        "verdict": {"type": "string"},
    },
    "required": ["main_ideas", "summaries", "verdict"],
    "additionalProperties": False,
}


def blind(models: list[str], rng: random.Random | None = None) -> dict[str, str]:
    """Случайно раздать моделям буквы: {буква: модель}."""
    order = list(models)
    (rng or random.SystemRandom()).shuffle(order)
    return {LABELS[i]: m for i, m in enumerate(order)}


def build_prompt(meta: VideoMeta, transcript: Transcript, labeled: dict[str, dict]) -> str:
    """labeled: {буква: конспект}. Конспекты отдаём текстом, как их видит читатель, — без названий моделей."""
    parts = [f"Видео: {meta.title}" + (f" — {meta.author}" if meta.author else ""),
             f"<transcript>\n{transcript.as_timestamped()}\n</transcript>"]
    for label, d in labeled.items():
        parts.append(f"<summary label=\"{label}\">\n{summary_markdown(meta, d)}\n</summary>")
    parts.append("Оцени конспекты " + ", ".join(labeled) + " по инструкции.")
    return "\n\n".join(parts)


def score(item: dict) -> float:
    """Итоговый балл 1–10 по весам критериев (оценки за пределами 1–10 обрезаем)."""
    return round(sum(max(1, min(10, int(item.get(k) or 0))) * w for k, (_, w) in CRITERIA.items()), 1)


def reveal(result: dict, mapping: dict[str, str]) -> list[dict]:
    """Ответ судьи с буквами → список по моделям, от лучшего к худшему: {model, score, ...}."""
    out = []
    for item in result.get("summaries") or []:
        model = mapping.get(str(item.get("label", "")).strip().upper()[:1])
        if model:
            out.append({**item, "model": model, "score": score(item)})
    return sorted(out, key=lambda x: -x["score"])

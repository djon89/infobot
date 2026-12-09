"""Проверка моделей на нескольких видео сразу (/bench у владельца).

Для каждого видео каждая модель из /models пишет конспект, затем Opus вслепую оценивает их по тексту видео
(те же «🧪 Сравнить модели» и «⚖️ Сравнить их», только подряд и без лишних сообщений). В конце — сводка по моделям:
средний балл, победы, выдумки, ошибки, время и цена, — и файл с подробностями по каждому видео.

Видео — присланные ссылки или 5 уже разобранных ботом видео разной длины (их текст уже в базе — YouTube не нужен).
"""
import html
from dataclasses import dataclass, field

from sqlalchemy import select

from app.db.models import Video
from app.services import judge
from app.services.llm import catalog

DEFAULT_VIDEOS = 5
MAX_VIDEOS = 8
PROMPT_TOKENS = 1500           # инструкция и схема ответа сверх самого текста видео
OUT_TOKENS = 5000              # примерно столько пишет модель
CHARS_PER_TOKEN = 3.2          # русский текст


def duration(v: Video) -> int:
    segs = v.segments or []
    try:
        return int(segs[-1][0]) if segs else 0
    except (TypeError, ValueError, IndexError):
        return 0


def text_chars(v: Video) -> int:
    return sum(len(str(s[1])) for s in v.segments or [] if len(s) > 1)


def fmt_duration(sec: int) -> str:
    h, m = divmod(sec // 60, 60)
    return f"{h} ч {m} мин" if h else f"{max(1, m)} мин"


async def pick_videos(s, n: int = DEFAULT_VIDEOS) -> list[Video]:
    """n уже разобранных видео разной длины: самое короткое, самое длинное и между ними поровну."""
    rows = (await s.execute(select(Video).where(Video.segments.is_not(None))
                            .order_by(Video.created_at.desc()).limit(200))).scalars().all()
    rows = sorted((v for v in rows if duration(v) >= 60 and v.title and v.title != v.id), key=duration)
    if len(rows) <= n:
        return rows
    idx = sorted({round(i * (len(rows) - 1) / (n - 1)) for i in range(n)})
    return [rows[i] for i in idx]


def tokens_for(v: Video) -> tuple[int, int]:
    return int(text_chars(v) / CHARS_PER_TOKEN) + PROMPT_TOKENS, OUT_TOKENS


def plan_text(videos: list[Video], models: list[str], prices: dict[str, float | None], claude_free: bool,
              rate: float) -> str:
    """Что будет проверено и сколько это примерно стоит (prices — $ за все видео по модели; None — неизвестно)."""
    lines = ["🧪 <b>Проверка моделей</b>", "",
             f"<b>Видео ({len(videos)}):</b>"]
    for i, v in enumerate(videos, 1):
        lines.append(f"{i}. {html.escape(v.title[:80])} · {fmt_duration(duration(v))}")
    lines += ["", f"<b>Модели ({len(models)}):</b> " + ", ".join(catalog.title(m) for m in models), ""]
    paid = [m for m in models if catalog.is_openrouter(m) or not claude_free]
    known = [prices[m] for m in paid if prices.get(m) is not None]
    total = sum(known)
    cost = f"≈ {catalog.rub(total, rate)}" if known else "неизвестно"
    lines.append(f"💰 Платно (OpenRouter{'' if claude_free else ' и Claude API'}): {cost}"
                 + (" — для части моделей цена неизвестна" if len(known) < len(paid) else ""))
    if claude_free:
        lines.append("Claude и оценка Opus — по вашей подписке Claude.")
    lines += ["", f"Займёт примерно {max(5, len(videos) * 4)}–{max(10, len(videos) * 8)} минут. "
                  "Модели — как в /models (до 6). Свои видео: <code>/bench ссылка ссылка …</code>"]
    return "\n".join(lines)


# ---------- итоги ----------

@dataclass
class ModelStats:
    model: str
    scores: list[float] = field(default_factory=list)
    places: list[int] = field(default_factory=list)
    criteria: dict[str, list[int]] = field(default_factory=dict)
    fabrications: int = 0
    enough: int = 0
    errors: list[str] = field(default_factory=list)
    secs: list[float] = field(default_factory=list)
    costs: list[float] = field(default_factory=list)

    @property
    def avg(self) -> float:
        return sum(self.scores) / len(self.scores) if self.scores else 0.0

    @property
    def wins(self) -> int:
        return self.places.count(1)


def aggregate(runs: list[dict], models: list[str]) -> list[ModelStats]:
    """runs: [{"results": {модель: {...}}, "ranked": [...] | None}] → статистика по моделям, лучшие первыми."""
    stats = {m: ModelStats(m) for m in models}
    for run in runs:
        for m, r in (run.get("results") or {}).items():
            st = stats.setdefault(m, ModelStats(m))
            if r.get("error"):
                st.errors.append(str(r["error"])[:120])
                continue
            st.secs.append(float(r.get("sec") or 0))
            st.costs.append(float(r.get("cost") or 0))
        for place, item in enumerate(run.get("ranked") or [], 1):
            st = stats.setdefault(item["model"], ModelStats(item["model"]))
            st.scores.append(item["score"])
            st.places.append(place)
            st.fabrications += len(item.get("fabrications") or [])
            st.enough += 1 if item.get("enough") else 0
            for k in judge.CRITERIA:
                st.criteria.setdefault(k, []).append(max(1, min(10, int(item.get(k) or 0))))
    return sorted(stats.values(), key=lambda st: (-st.avg, -st.wins, len(st.errors)))


def _n(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def report_text(videos: list[dict], stats: list[ModelStats], rate: float, claude_free: bool) -> str:
    """Короткая сводка в Telegram. videos: [{"title", "duration", "ranked", "error"}]."""
    judged = sum(1 for v in videos if v.get("ranked"))
    lines = [f"📊 <b>Итоги проверки моделей</b> · {len(videos)} видео, оценено {judged}",
             f"<i>Оценивал {catalog.title(catalog.JUDGE)} вслепую: модели были скрыты под буквами.</i>", ""]
    medals = ("🥇", "🥈", "🥉")
    for i, st in enumerate(stats):
        mark = medals[i] if i < len(medals) and st.scores else "•"
        if not st.scores:
            lines.append(f"{mark} <b>{catalog.title(st.model)}</b> — не оценена: ошибки на всех видео")
            continue
        cost = sum(st.costs) / len(st.costs) if st.costs else 0
        free = claude_free and not catalog.is_openrouter(st.model)
        lines.append(f"{mark} <b>{catalog.title(st.model)}</b> — {_n(st.avg)} из 10 · побед {st.wins} · "
                     f"выдумок {st.fabrications} · ≈ {catalog.rub(cost, rate)}{' (подписка)' if free else ''} · "
                     f"{round(sum(st.secs) / max(1, len(st.secs)))} с"
                     + (f" · ❌ ошибок {len(st.errors)}" if st.errors else ""))
    names = " / ".join(name.lower() for name, _ in judge.CRITERIA.values())
    lines += ["", f"<b>По критериям</b> ({names}):"]
    for st in stats:
        if st.criteria:
            lines.append(f"{catalog.title(st.model)}: " + " · ".join(
                _n(sum(v) / len(v)) for v in (st.criteria.get(k, [0]) for k in judge.CRITERIA)))
    lines += ["", "<b>По видео:</b>"]
    for i, v in enumerate(videos, 1):
        head = f"{i}. {html.escape(v['title'][:60])} ({fmt_duration(v['duration'])})"
        if v.get("ranked"):
            head += ": " + " · ".join(f"{catalog.title(r['model'])} {_n(r['score'])}" for r in v["ranked"])
        else:
            head += f": ⚠️ {html.escape(v.get('error') or 'не оценено')}"
        lines.append(head)
    lines += ["", "<i>Подробности — в файле ниже: что каждая модель упустила и где ошиблась. Его удобно переслать "
                  "для разбора.</i>"]
    return "\n".join(lines)


def report_markdown(videos: list[dict], stats: list[ModelStats], rate: float) -> str:
    """Подробный отчёт файлом: по каждому видео — оценки, выдумки, упущения, время, цена, ошибки."""
    out = ["# Проверка моделей", "", "## Сводка", "",
           "| Модель | Балл | Побед | Выдумок | Хватит читателю | Ошибок | Время, с | Цена, ₽ |",
           "|---|---|---|---|---|---|---|---|"]
    for st in stats:
        cost = sum(st.costs) / len(st.costs) * rate if st.costs else 0
        out.append(f"| {catalog.title(st.model)} | {_n(st.avg)} | {st.wins} | {st.fabrications} | "
                   f"{st.enough} из {len(st.scores)} | {len(st.errors)} | "
                   f"{round(sum(st.secs) / max(1, len(st.secs)))} | {cost:.2f} |")
    out += ["", "Критерии: " + ", ".join(f"{name} ({int(w * 100)}%)" for name, w in judge.CRITERIA.values()), ""]
    for i, v in enumerate(videos, 1):
        out += [f"## {i}. {v['title']}", "", f"https://youtu.be/{v['id']} · {fmt_duration(v['duration'])}", ""]
        if v.get("error"):
            out += [f"Не оценено: {v['error']}", ""]
        res = v.get("results") or {}
        for r in v.get("ranked") or []:
            m = r["model"]
            info = res.get(m, {})
            out.append(f"### {catalog.title(m)} — {_n(r['score'])} из 10")
            out.append(", ".join(f"{name} {int(r.get(k) or 0)}" for k, (name, _) in judge.CRITERIA.items())
                       + f"; хватит читателю: {'да' if r.get('enough') else 'нет'}; "
                         f"{round(info.get('sec') or 0)} с; {float(info.get('cost') or 0) * rate:.2f} ₽")
            for s_ in r.get("strengths") or []:
                out.append(f"- 👍 {s_}")
            for f in r.get("fabrications") or []:
                out.append(f"- ❗ выдумка ({f.get('t')} с): {f.get('claim', '')} — {f.get('why', '')}")
            for o in r.get("omissions") or []:
                out.append(f"- ➖ упустил: {o}")
            out.append("")
        for m, info in res.items():
            if info.get("error"):
                out += [f"### {catalog.title(m)} — ошибка", str(info["error"]), ""]
        if v.get("verdict"):
            out += [f"**Итог судьи:** {v['verdict']}", ""]
    return "\n".join(out)

"""Учёт токенов нейросети: сколько ушло на каждый конспект и сколько это стоило бы по API.

Провайдеры (Claude Code на подписке и официальный API) после каждого запроса сообщают сюда usage.
Задача воркера собирает их через collect() и записывает в llm_usage с пометкой, на что ушло:
summary — конспект, deep — подробный разбор части, blurbs — строки «что внутри» для сводки.

Цена — по прейскуранту Claude API (за 1 млн токенов). Claude Code сам присылает свою оценку цены
(total_cost_usd) — её сохраняем как есть; для официального API считаем по таблице ниже.
"""
import re
from contextlib import contextmanager
from contextvars import ContextVar

# $ за 1 млн токенов: (вход, выход, чтение кэша). Источник — прейскурант Claude API (декабрь 2026).
PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
           "fable": "claude-fable-5-2"}
TITLES = {"claude-fable-5-2": "Fable 5.2", "claude-opus-5-5": "Opus 5.5", "claude-opus-5": "Opus 5",
          "claude-opus-4-8": "Opus 4.8", "claude-sonnet-5-5": "Sonnet 5.5", "claude-sonnet-5": "Sonnet 5",
          "claude-sonnet-4-6": "Sonnet 4.6", "claude-haiku-5-5": "Haiku 5.5", "claude-haiku-4-5": "Haiku 4.5"}
_DATED = re.compile(r"-\d{8}$")   # версия с датой: claude-haiku-4-5-20251001


def title(model: str | None) -> str:
    """Название для человека: «Opus 5.5»; у моделей OpenRouter — часть после «/»."""
    mid = model_id(model)
    return TITLES.get(mid) or mid.split("/", 1)[-1]


_bucket: ContextVar[list | None] = ContextVar("llm_usage_bucket", default=None)


def model_id(name: str | None) -> str:
    """«opus», «anthropic:claude-opus-5-5», «claude-opus-5-5[1m]» → «claude-opus-5-5».
    Модели OpenRouter («компания/модель», в том числе «anthropic/claude-…») оставляем как есть."""
    raw = (name or "").strip()
    if "/" in raw:
        return raw.removeprefix("openrouter:")[:64]
    name = raw.split(":")[-1].split("[")[0].strip()
    if name in ALIASES:
        return ALIASES[name]
    base = _DATED.sub("", name)
    if base in PRICES:            # точное совпадение: «claude-opus-5» и «claude-opus-5-5» — разные модели
        return base
    for alias, known in ALIASES.items():
        if alias in name:
            return known
    return name or "claude-opus-5-5"


def price(model: str, input_tokens: int, output_tokens: int, cache_read: int = 0, cache_write: int = 0) -> float:
    """Стоимость по API в долларах. Запись в кэш стоит в 1,25 раза дороже обычного входа.
    Модели OpenRouter сами присылают цену запроса — по таблице их не считаем."""
    mid = model_id(model)
    if mid not in PRICES and "/" in mid:
        return 0.0
    inp, out, read = PRICES.get(mid, PRICES["claude-opus-5-5"])
    return (input_tokens * inp + cache_write * inp * 1.25 + cache_read * read + output_tokens * out) / 1_000_000


@contextmanager
def collect():
    """Собрать usage всех запросов к модели внутри блока (в пределах одной задачи)."""
    bucket: list[dict] = []
    token = _bucket.set(bucket)
    try:
        yield bucket
    finally:
        _bucket.reset(token)


def report(model: str, input_tokens: int = 0, output_tokens: int = 0, cache_read: int = 0, cache_write: int = 0,
           cost_usd: float | None = None, provider: str = "") -> None:
    """Вызывают провайдеры после каждого запроса. Вне collect() ничего не делает."""
    bucket = _bucket.get()
    if bucket is None:
        return
    mid = model_id(model)
    bucket.append({
        "model": mid, "provider": provider[:32], "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0), "cache_read": int(cache_read or 0),
        "cache_write": int(cache_write or 0),
        "cost_usd": float(cost_usd) if cost_usd is not None else price(mid, input_tokens, output_tokens,
                                                                         cache_read, cache_write)})


async def save(s, bucket: list[dict], kind: str, user_id: int | None = None, video_id: str | None = None) -> None:
    from app.db.models import LlmUsage
    for u in bucket:
        s.add(LlmUsage(kind=kind, user_id=user_id, video_id=video_id, **u))
    if bucket:
        await s.flush()


async def save_now(sessionmaker, bucket: list[dict], kind: str, user_id: int | None = None,
                   video_id: str | None = None) -> None:
    """Записать отдельной транзакцией; учёт не должен ломать выдачу результата."""
    if not bucket:
        return
    try:
        async with sessionmaker() as s:
            await save(s, bucket, kind, user_id, video_id)
            await s.commit()
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("llm usage save failed")

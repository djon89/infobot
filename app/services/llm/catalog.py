"""Какие модели сравнивать у владельца и сколько стоит конспект у каждой (команда /models).

Список для «🧪 Сравнить модели» — настройка compare_models (кнопки в /models или /set): модели Claude
(«claude-…») идут через вашего провайдера, остальные («компания/модель») — через OpenRouter.
Каталог и цены OpenRouter берём из его открытого списка моделей (ключ не нужен) и держим в памяти 15 минут.
"""
import re
import time
from dataclasses import dataclass
from datetime import timedelta

import httpx
from sqlalchemy import func, select

from app import llm_usage

# Модели Claude для выбора (идут через вашего провайдера — обычно подписку Claude Code), от сильных к лёгким
CLAUDE = ("claude-fable-5-2", "claude-opus-5-5", "claude-opus-5", "claude-opus-4-8", "claude-sonnet-5-5",
          "claude-sonnet-5", "claude-sonnet-4-6", "claude-haiku-5-5", "claude-haiku-4-5")
DEFAULT_MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
DEFAULT = ", ".join(DEFAULT_MODELS)
JUDGE = "claude-opus-5-5"            # оценивает всегда сильнейшая модель Claude
MAX_MODELS = 6
TYPICAL = (15_000, 6_000)            # токенов на входе и выходе у обычного конспекта, пока своих замеров мало
MODELS_URL = "https://openrouter.ai/api/v1/models"
CACHE_SEC = 900
# Компании, чьи модели показываем в /models (у OpenRouter их сотни — берём тех, кто делает сильные модели)
VENDORS = ("deepseek", "google", "openai", "qwen", "moonshotai", "z-ai", "x-ai", "mistralai", "meta-llama", "minimax")
PER_VENDOR = 3                       # самые новые модели каждой компании…
PER_VENDOR_CHEAP = 2                 # …и самые дешёвые (облегчённые «mini», «flash» — их часто нет среди новейших)
LIST_MAX = 60
VENDOR_TITLES = {"openai": "OpenAI", "google": "Google", "deepseek": "DeepSeek", "qwen": "Qwen",
                 "moonshotai": "Kimi (Moonshot)", "z-ai": "GLM (Z.ai)", "x-ai": "Grok (xAI)", "mistralai": "Mistral",
                 "meta-llama": "Llama (Meta)", "minimax": "MiniMax"}
MAX_COST = 0.25                      # $ за обычный конспект: дороже (≈ 22 ₽) — для бота бессмысленно, не показываем
# Не для конспектов: отложенная обработка (:batch — ответ не сразу), защищённая среда (:tee — то же, но дороже),
# узкие специализации (юристы, код, картинки, голос, поиск), служебные модели.
_JUNK = re.compile(r":(batch|tee|free)\b|legal|coder|codex|codestral|devstral|\bcode\b|image|nano-banana|vision|\bvl\b|-vl-|audio|tts|"
                   r"realtime|speech|transcribe|embed|guard|moderation|search|deep-research|ocr|prover|math", re.I)
FRESH_DAYS = 365
MIN_CONTEXT = 100_000                # длинные видео — длинный текст: модель должна его вместить
FEE = "5,5%"                         # комиссия OpenRouter при пополнении счёта (криптовалютой — 5%)

_ID_RE = re.compile(r"claude-[a-z0-9.\-]+|[a-z0-9][a-z0-9._\-]*/[a-z0-9][a-z0-9._\-]*(?::[a-z0-9._\-]+)?")


def is_openrouter(model: str) -> bool:
    return "/" in model


def title(model: str) -> str:
    return llm_usage.title(model)


def parse_models(raw: str) -> list[str]:
    """«claude-opus-5-5, deepseek/deepseek-v4» → список без повторов. ValueError — если что-то не так."""
    out: list[str] = []
    for x in re.split(r"[,\s]+", (raw or "").strip().lower()):
        if not x:
            continue
        if not _ID_RE.fullmatch(x):
            raise ValueError(f"Не похоже на модель: {x}. Claude — claude-…, OpenRouter — компания/модель "
                             "(список — /models).")
        if x not in out:
            out.append(x)
    if not out:
        raise ValueError("Нужна хотя бы одна модель.")
    if len(out) > MAX_MODELS:
        raise ValueError(f"Не больше {MAX_MODELS} моделей за раз.")
    return out


def models_of(rt) -> list[str]:
    try:
        return parse_models(rt.compare_models)
    except (ValueError, AttributeError):
        return list(DEFAULT_MODELS)


def toggle(current: list[str], model: str) -> list[str]:
    if model in current:
        if len(current) == 1:
            raise ValueError("Нужна хотя бы одна модель.")
        return [m for m in current if m != model]
    if len(current) >= MAX_MODELS:
        raise ValueError(f"Уже {MAX_MODELS} моделей — сначала уберите одну.")
    return [*current, model]


# ---------- каталог OpenRouter ----------

class CatalogError(Exception):
    pass


@dataclass(frozen=True)
class ORModel:
    id: str
    name: str
    created: int
    context: int
    prompt: float            # $ за токен на входе
    completion: float        # $ за токен на выходе
    params: frozenset
    outputs: frozenset = frozenset({"text"})   # что модель выдаёт: text, image, audio…
    inputs: frozenset = frozenset({"text"})    # что принимает: text, image, audio… (звук — для распознавания речи)

    @property
    def vendor(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def free(self) -> bool:
        return self.id.endswith(":free") or (self.prompt == 0 and self.completion == 0)

    @property
    def json_ok(self) -> bool:
        return "structured_outputs" in self.params or "response_format" in self.params

    @property
    def text_only(self) -> bool:
        return self.outputs <= {"text"}

    @property
    def junk(self) -> bool:
        return bool(_JUNK.search(self.id) or _JUNK.search(self.name)) or not self.text_only

    @property
    def short(self) -> str:
        return self.name.split(": ", 1)[1] if ": " in self.name else self.id.split("/", 1)[-1]

    def cost(self, tokens: tuple[int, int]) -> float:
        return self.prompt * tokens[0] + self.completion * tokens[1]


def _parse(d) -> ORModel | None:
    try:
        p = d.get("pricing") or {}
        arch = d.get("architecture") or {}
        outputs = arch.get("output_modalities") or ["text"]
        inputs = arch.get("input_modalities") or ["text"]
        return ORModel(str(d["id"]), str(d.get("name") or d["id"]), int(d.get("created") or 0),
                       int(d.get("context_length") or 0), float(p.get("prompt") or 0),
                       float(p.get("completion") or 0), frozenset(d.get("supported_parameters") or ()),
                       frozenset(str(x).lower() for x in outputs), frozenset(str(x).lower() for x in inputs))
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


_cache: tuple[float, list[ORModel]] | None = None


async def fetch(client: httpx.AsyncClient | None = None) -> list[ORModel]:
    global _cache
    if _cache and time.monotonic() - _cache[0] < CACHE_SEC:
        return _cache[1]
    try:
        if client is not None:
            r = await client.get(MODELS_URL)
        else:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.get(MODELS_URL)
        r.raise_for_status()
        raw = r.json().get("data") or []
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        raise CatalogError("Не удалось получить список моделей OpenRouter.") from e
    models = [m for m in map(_parse, raw) if m]
    _cache = (time.monotonic(), models)
    return models


def pick(models: list[ORModel], now: float | None = None) -> list[ORModel]:
    """Что предложить: по 3 самых новых модели от каждой сильной компании, умеющие отвечать JSON, — по цене.
    Сначала отсеиваем то, что для конспектов не годится (картинки, голос, код, юристы, :batch, :tee, слишком дорогое),
    иначе такие новинки занимают места компании и её обычные текстовые модели в список не попадают."""
    now = now or time.time()
    fresh = [m for m in models if m.vendor in VENDORS and not m.free and m.prompt >= 0 and m.completion >= 0
             and m.json_ok and m.context >= MIN_CONTEXT and now - m.created <= FRESH_DAYS * 86400
             and not m.junk and m.cost(TYPICAL) <= MAX_COST]
    by_vendor: dict[str, list[ORModel]] = {}
    for m in fresh:
        by_vendor.setdefault(m.vendor, []).append(m)
    out: list[ORModel] = []
    for vendor in VENDORS:                 # компании — в постоянном порядке, внутри — по цене
        ms = by_vendor.get(vendor) or []
        chosen = {m.id: m for m in sorted(ms, key=lambda m: -m.created)[:PER_VENDOR]}
        chosen.update({m.id: m for m in sorted(ms, key=lambda m: m.cost(TYPICAL))[:PER_VENDOR_CHEAP]})
        out += sorted(chosen.values(), key=lambda m: m.cost(TYPICAL))
    return out[:LIST_MAX]


async def typical_tokens(s, days: int = 30) -> tuple[int, int]:
    """Сколько токенов уходит на обычный конспект — по своим замерам за 30 дней (иначе — TYPICAL)."""
    from app.db.models import LlmUsage, utcnow
    n, inp, out = (await s.execute(select(
        func.count(), func.avg(LlmUsage.input_tokens + LlmUsage.cache_read + LlmUsage.cache_write),
        func.avg(LlmUsage.output_tokens)).where(
        LlmUsage.kind == "summary", LlmUsage.created_at >= utcnow() - timedelta(days=days)))).one()
    if (n or 0) < 3 or not inp:
        return TYPICAL
    return int(inp), int(out or 0)


# ---------- экран /models ----------

def rub(usd: float, rate: float) -> str:
    r = usd * rate
    if r >= 10:
        return f"{r:.0f} ₽"
    if r >= 0.1:
        return f"{r:.1f} ₽".replace(".", ",")
    if r >= 0.01:
        return f"{r:.2f} ₽".replace(".", ",")
    return "меньше 0,01 ₽"


def _k(n: int) -> str:
    return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " млн" if n >= 1_000_000 \
        else f"{n // 1000} тыс."


def _names(models: list[ORModel] | None) -> dict[str, str]:
    return {m.id: m.short for m in models or []}


def label(model: str, models: list[ORModel] | None = None) -> str:
    return _names(models).get(model) or title(model)


def tier_price(model: str, models: list[ORModel] | None, tokens: tuple[int, int]) -> float | None:
    """Сколько стоит обычный конспект у модели тарифа; None — цена неизвестна (каталог недоступен)."""
    if "/" not in model:
        return llm_usage.price(model, *tokens)
    return next((m.cost(tokens) for m in models or [] if m.id == model), None)


def tiers_view(tiers: list[tuple[str, str, bool]], models: list[ORModel] | None, tokens: tuple[int, int],
               rate: float) -> list[str]:
    """Строки «модели пользователей»: tiers — (тариф, модель, через OpenRouter?)."""
    lines = ["👥 <b>Конспекты пользователей</b>"]
    for name, model, via_or in tiers:
        cost = tier_price(model, models, tokens)
        lines.append(f"• {name} — {label(model, models)}" + (" (через OpenRouter)" if via_or and "/" not in model else "")
                     + ("" if cost is None else f" ≈ {rub(cost, rate)}"))
    lines += ["Сменить: <code>/set model_free claude-haiku-5-5</code> или <code>/set model_premium компания/модель</code> "
              "(id — из списка ниже; <code>-</code> — вернуть как было)", ""]
    return lines


def view(models: list[ORModel] | None, current: list[str], tokens: tuple[int, int], has_key: bool,
         rate: float, tiers: list[tuple[str, str, bool]] | None = None) -> str:
    names = ", ".join(label(m, models) for m in current)
    costs: dict[int, float] = {}       # номер строки модели OpenRouter → цена (чтобы урезать самые дорогие)
    lines = [*(tiers_view(tiers, models, tokens, rate) if tiers else []),
             "🤖 <b>Модели для «🧪 Сравнить модели»</b>",
             f"Сейчас: <b>{names}</b> · оценивает вслепую {title(JUDGE)}",
             f"Нажмите модель ниже: ➕ — добавить, ✅ — убрать (до {MAX_MODELS}).", "",
             f"<b>Цена одного конспекта</b> (обычный конспект — {_k(tokens[0])} токенов на входе, "
             f"{_k(tokens[1])} на выходе)", "<i>Claude напрямую:</i>"]
    for m in CLAUDE:
        lines.append(f"• {title(m)} — ≈ {rub(llm_usage.price(m, *tokens), rate)}")
    if models is None:
        lines += ["", "⚠️ Не удалось получить цены OpenRouter — попробуйте позже."]
    else:
        lines += ["", f"<i>Через OpenRouter</i> — цены компаний без наценки, плюс {FEE} при пополнении счёта "
                      "(сам Claude там стоит столько же, сколько напрямую):"]
        vendor = None
        for m in pick(models):
            if m.vendor != vendor:
                vendor = m.vendor
                lines.append(f"<b>{VENDOR_TITLES.get(vendor, vendor)}</b>")
            mark = "✅ " if m.id in current else ""
            costs[len(lines)] = m.cost(tokens)
            lines.append(f"• {mark}{m.short} — ≈ {rub(m.cost(tokens), rate)} · <code>{m.id}</code>")
        free = sum(1 for m in models if m.free and m.json_ok and m.context >= MIN_CONTEXT)
        if free:
            lines.append(f"Ещё {free} моделей бесплатны, но с жёсткими лимитами на число запросов — "
                         "для проб годятся, для бота нет.")
    lines += ["", f"<i>Курс для расчёта — {rate:g} ₽ за $. Модель не из списка: "
                  "<code>/set compare_models claude-opus-5-5, компания/модель</code></i>"]
    if not has_key:
        lines += ["", "⚠️ <b>Ключ OpenRouter не добавлен</b> — модели OpenRouter пока выдадут ошибку. "
                  "С ним конспекты пользователям пойдут и без ключа Claude API (те же модели Claude через OpenRouter).",
                  "1. Зайдите на openrouter.ai, войдите (через Google) → Credits → пополните на $5–10 "
                  "(российские карты не принимают — можно криптовалютой).",
                  "2. Keys → Create Key → скопируйте ключ (начинается с sk-or-).",
                  "3. На сервере выполните команду <b>как есть</b>, ключ в неё не вставляйте: "
                  "<code>cd /opt/infobot && bash deploy/setenv.sh OPENROUTER_API_KEY</code>",
                  "4. Скрипт спросит «Значение для OPENROUTER_API_KEY» — вставьте ключ (на экране он не появится) "
                  "и нажмите Enter. Бот перезапустится сам."]
    while len("\n".join(lines)) > 4000 and costs:   # предел сообщения Telegram — убираем самые дорогие строки
        worst = max(costs, key=costs.get)
        lines[worst] = None
        del costs[worst]
        if len("\n".join(x for x in lines if x is not None)) <= 4000:
            break
    kept = [x for x in lines if x is not None]
    kept = [x for i, x in enumerate(kept)           # заголовок компании без единой оставшейся модели — убираем
            if not (x.startswith("<b>") and x.endswith("</b>") and x[3:-4] in VENDOR_TITLES.values()
                    and (i + 1 >= len(kept) or not kept[i + 1].startswith("• ")))]
    return "\n".join(kept)


def buttons(models: list[ORModel] | None, current: list[str]) -> list[tuple[str, str]]:
    """(надпись, callback_data): модели Claude, выбранные и предложенные модели OpenRouter."""
    names = _names(models)
    ids = [*CLAUDE, *(m for m in current if m not in CLAUDE), *(m.id for m in pick(models or []))]
    out, seen = [], set()
    for mid in ids:
        data = f"cm:{mid}"
        if mid in seen or len(data.encode()) > 64:
            continue
        seen.add(mid)
        name = names.get(mid) or title(mid)
        out.append((("✅ " if mid in current else "➕ ") + (name if len(name) <= 28 else name[:27] + "…"), data))
    return out

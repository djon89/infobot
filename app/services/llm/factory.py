import re

from app.config import Settings

from .anthropic_api import AnthropicProvider
from .base import LLMError, LLMProvider
from .claude_cli import ClaudeCliProvider
from .openrouter import OpenRouterProvider

# Чем выше ранг, тем сильнее модель, которой сделан конспект. Конспект в кэше отдаётся всем,
# но если его делала модель слабее, чем положена тарифу, — он пересоздаётся.
RANK_FREE, RANK_PREMIUM, RANK_OWNER = 1, 2, 3
TIERS = ("free", "premium")


def openrouter_id(model: str) -> str:
    """Как модель Claude называется в OpenRouter: claude-sonnet-5-5 → anthropic/claude-sonnet-5.5."""
    if "/" in model:
        return model
    base = re.sub(r"-\d{8}$", "", model)          # claude-haiku-4-5-20251001 → claude-haiku-4-5
    return "anthropic/" + re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", base)


def tier_overrides(rt) -> dict[str, str]:
    """Модели тарифов, выбранные владельцем в боте (/set model_free …); пусто — как в .env."""
    return {k: getattr(rt, f"model_{k}", "") or "" for k in TIERS}


def tier_model(s: Settings, plan_key: str, overrides: dict | None = None) -> str:
    if (overrides or {}).get(plan_key):
        return overrides[plan_key]
    if plan_key == "premium":
        return s.anthropic_model_premium or s.anthropic_model
    return s.anthropic_model_free or s.anthropic_model


def public_route(s: Settings, model: str) -> tuple[str, str]:
    """Через кого делать конспект модели тарифа: «компания/модель» — OpenRouter; Claude — по ключу Claude API,
    а если его нет, но есть ключ OpenRouter — та же модель Claude через OpenRouter."""
    if "/" in model:
        return "openrouter", model
    if s.llm_provider_public != "anthropic":
        return s.llm_provider_public, model
    if not s.anthropic_api_key and s.openrouter_api_key:
        return "openrouter", openrouter_id(model)
    return "anthropic", model


def use_tiers(router, rt) -> None:
    """Модели тарифов, выбранные владельцем в боте (/set model_free …), — роутеру перед запросом к модели."""
    use = getattr(router, "use_runtime", None)
    if callable(use):
        use(rt)


def _has_key(s: Settings, provider: str) -> bool:
    return {"anthropic": bool(s.anthropic_api_key), "openrouter": bool(s.openrouter_api_key)}.get(provider, True)


def public_ready(s: Settings, overrides: dict | None = None) -> bool:
    """Получат ли конспекты обычные пользователи (на обоих тарифах есть чем их делать)."""
    return all(_has_key(s, public_route(s, tier_model(s, k, overrides))[0]) for k in TIERS)


def build_provider(name: str, s: Settings, model: str | None = None) -> LLMProvider:
    if name == "anthropic":
        if not s.anthropic_api_key:
            raise LLMError("конспекты для этого пользователя пока не настроены (нет ключа Claude API или OpenRouter).",
                           retry=None)
        return AnthropicProvider(s.anthropic_api_key, model or s.anthropic_model, s.anthropic_effort)
    if name == "claude_cli":
        return ClaudeCliProvider(model or s.claude_cli_model, s.claude_cli_timeout)
    if name == "openrouter":
        if not s.openrouter_api_key:
            raise LLMError("нет ключа OpenRouter — как добавить, написано в /models.", retry=None)
        return OpenRouterProvider(s.openrouter_api_key, model)
    raise ValueError(f"Неизвестный LLM-провайдер: {name}")


class LLMRouter:
    """Владелец → свой провайдер (например, подписка Claude Code); остальные → модель своего тарифа
    (в .env или /set model_free · model_premium) через Claude API или OpenRouter — см. public_route.
    Провайдеры создаются лениво: без API-ключа бот работает, пока им пользуется только владелец."""

    def __init__(self, s: Settings):
        self._s = s
        self._cache: dict[tuple[str, str | None], LLMProvider] = {}
        self._tiers: dict[str, str] = {}

    def use_runtime(self, rt) -> None:
        """Подхватить модели тарифов, которые владелец выбрал в боте (вызывать перед конспектом)."""
        self._tiers = tier_overrides(rt)

    def _get(self, name: str, model: str | None = None) -> LLMProvider:
        key = (name, model)
        if key not in self._cache:
            self._cache[key] = build_provider(name, self._s, model)
        return self._cache[key]

    def model_for(self, plan_key: str) -> str:
        return tier_model(self._s, plan_key, self._tiers)

    def rank_for(self, plan_key: str) -> int:
        if plan_key == "owner":
            return RANK_OWNER
        if plan_key == "premium" and self.model_for("premium") != self.model_for("free"):
            return RANK_PREMIUM
        return RANK_FREE

    def for_compare(self, model: str) -> LLMProvider:
        """Конкретная модель для сравнения у владельца. «компания/модель» — через OpenRouter; Claude — через
        провайдера владельца (обычно подписка Claude Code, где доступны Opus, Sonnet и Haiku), иначе через API."""
        if "/" in model:
            return self._get("openrouter", model)
        name = self._s.llm_provider_owner
        return self._get(name if name in ("claude_cli", "anthropic") else "anthropic", model)

    def for_plan(self, plan_key: str) -> LLMProvider:
        if plan_key == "owner":
            return self._get(self._s.llm_provider_owner)
        name, model = public_route(self._s, self.model_for(plan_key))
        if name in ("anthropic", "openrouter"):
            return self._get(name, model)
        return self._get(name)  # claude_cli — со своей моделью из .env

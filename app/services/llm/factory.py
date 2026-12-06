from app.config import Settings

from .anthropic_api import AnthropicProvider
from .base import LLMError, LLMProvider
from .claude_cli import ClaudeCliProvider

# Чем выше ранг, тем сильнее модель, которой сделан конспект. Конспект в кэше отдаётся всем,
# но если его делала модель слабее, чем положена тарифу, — он пересоздаётся.
RANK_FREE, RANK_PREMIUM, RANK_OWNER = 1, 2, 3
# Модели для сравнения у владельца («🧪 Конспект ×3»): (id, название)
COMPARE_MODELS = (("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5"), ("claude-haiku-5-5", "Haiku 5.5"))


def build_provider(name: str, s: Settings, model: str | None = None) -> LLMProvider:
    if name == "anthropic":
        if not s.anthropic_api_key:
            raise LLMError("конспекты для этого пользователя пока не настроены (нет ключа API).")
        return AnthropicProvider(s.anthropic_api_key, model or s.anthropic_model, s.anthropic_effort)
    if name == "claude_cli":
        return ClaudeCliProvider(model or s.claude_cli_model, s.claude_cli_timeout)
    raise ValueError(f"Неизвестный LLM-провайдер: {name}")


class LLMRouter:
    """Владелец → свой провайдер (например, подписка Claude Code); остальные → публичный,
    причём модель можно задать отдельно для бесплатного тарифа и для Премиума.
    Провайдеры создаются лениво: без API-ключа бот работает, пока им пользуется только владелец."""

    def __init__(self, s: Settings):
        self._s = s
        self._cache: dict[tuple[str, str | None], LLMProvider] = {}

    def _get(self, name: str, model: str | None = None) -> LLMProvider:
        key = (name, model)
        if key not in self._cache:
            self._cache[key] = build_provider(name, self._s, model)
        return self._cache[key]

    def model_for(self, plan_key: str) -> str:
        s = self._s
        if plan_key == "premium":
            return s.anthropic_model_premium or s.anthropic_model
        return s.anthropic_model_free or s.anthropic_model

    def rank_for(self, plan_key: str) -> int:
        if plan_key == "owner":
            return RANK_OWNER
        if plan_key == "premium" and self.model_for("premium") != self.model_for("free"):
            return RANK_PREMIUM
        return RANK_FREE

    def for_compare(self, model: str) -> LLMProvider:
        """Конкретная модель для сравнения у владельца — через его провайдера (обычно подписка Claude Code,
        где доступны Opus, Sonnet и Haiku), иначе через официальный API."""
        name = self._s.llm_provider_owner
        return self._get(name if name in ("claude_cli", "anthropic") else "anthropic", model)

    def for_plan(self, plan_key: str) -> LLMProvider:
        if plan_key == "owner":
            return self._get(self._s.llm_provider_owner)
        if self._s.llm_provider_public == "anthropic":
            return self._get("anthropic", self.model_for(plan_key))
        return self._get(self._s.llm_provider_public)

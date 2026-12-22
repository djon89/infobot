"""Официальный Claude API — для публичных пользователей."""
import json
import logging

import anthropic

log = logging.getLogger(__name__)

from app import llm_usage

from .base import LLMError

# Серверный запасной вариант при отказе защитных фильтров есть не у всех моделей
# (у Haiku его нет — параметр fallbacks туда не отправляем).
FALLBACK_BETA = "server-side-fallback-2026-07-01"
_NO_SERVER_FALLBACK = ("claude-haiku",)


def supports_fallbacks(model: str) -> bool:
    return not model.startswith(_NO_SERVER_FALLBACK)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str, model: str, effort: str = "medium", client=None):
        self._client = client or anthropic.AsyncAnthropic(api_key=api_key)
        self._model = model
        self._effort = effort
        self.name = f"anthropic:{model}"

    async def complete(self, system: str, prompt: str) -> str:
        return await self._run(system, prompt, {"effort": self._effort})

    async def complete_json(self, system: str, prompt: str, schema: dict) -> dict:
        text = await self._run(system, prompt, {"effort": self._effort,
                                                "format": {"type": "json_schema", "schema": schema}})
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError("Модель вернула неполный ответ.") from e

    def _stream(self, system: str, prompt: str, output_config: dict, with_fallbacks: bool):
        kwargs = dict(model=self._model, max_tokens=32000, system=system,
                      messages=[{"role": "user", "content": prompt}], output_config=output_config)
        if with_fallbacks:
            return self._client.beta.messages.stream(**kwargs, betas=[FALLBACK_BETA], fallbacks="default")
        return self._client.messages.stream(**kwargs)

    async def _call(self, system: str, prompt: str, output_config: dict):
        with_fallbacks = supports_fallbacks(self._model)
        try:
            async with self._stream(system, prompt, output_config, with_fallbacks) as stream:
                return await stream.get_final_message()
        except anthropic.BadRequestError as e:
            if not with_fallbacks:
                raise
            # запасной режим — бета-возможность; если API её не принял, обычный запрос всё равно должен пройти
            log.warning("anthropic rejected the fallback request (%s), retrying without it", getattr(e, "message", e))
        async with self._stream(system, prompt, output_config, False) as stream:
            return await stream.get_final_message()

    async def _run(self, system: str, prompt: str, output_config: dict) -> str:
        try:
            msg = await self._call(system, prompt, output_config)
        except anthropic.AuthenticationError as e:
            raise LLMError("Ключ API не принят (проверьте ANTHROPIC_API_KEY).") from e
        except anthropic.PermissionDeniedError as e:
            raise LLMError("Нет доступа к модели (403).") from e
        except anthropic.NotFoundError as e:
            raise LLMError(f"Модель {self._model} не найдена.") from e
        except anthropic.RateLimitError as e:
            raise LLMError("Лимит запросов к модели, попробуйте позже.") from e
        except anthropic.APIStatusError as e:
            # подробности — владельцу (ошибки из лога приходят ему в Telegram), пользователю — коротко
            log.error("anthropic %s for %s: %s", e.status_code, self._model, str(getattr(e, "message", e))[:500])
            raise LLMError(f"Ошибка модели: {e.status_code}") from e
        except anthropic.APIConnectionError as e:
            raise LLMError("Нет связи с моделью.") from e
        u = getattr(msg, "usage", None)
        if u is not None:
            llm_usage.report(getattr(msg, "model", None) or self._model, getattr(u, "input_tokens", 0) or 0,
                             getattr(u, "output_tokens", 0) or 0, getattr(u, "cache_read_input_tokens", 0) or 0,
                             getattr(u, "cache_creation_input_tokens", 0) or 0, provider=self.name)
        if msg.stop_reason == "max_tokens":
            raise LLMError("Ответ модели не поместился в лимит.", retry=None)
        if msg.stop_reason == "refusal":
            raise LLMError("Модель отказалась обрабатывать этот текст.", retry=None)
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        if not text:
            raise LLMError("Модель вернула пустой ответ.")
        return text

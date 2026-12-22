"""OpenRouter — один ключ к моделям разных компаний: DeepSeek, Google, OpenAI, Qwen, Kimi, GLM и других.

Пока нужен только для сравнения моделей у владельца («🧪 Сравнить модели»). Запрос в формате OpenAI
(chat/completions): ответ строго по JSON-схеме, а настоящая цена запроса приходит в самом ответе (usage.cost) —
её и записываем в llm_usage. Если площадки модели не умеют строгий JSON или такой длинный ответ, OpenRouter
отвечает «нет подходящих» — тогда снимаем ограничение длины, а потом просим JSON словами и проверяем сами.
Ключ — OPENROUTER_API_KEY в .env на сервере.
"""
import json
import logging
import re

import httpx

from app import llm_usage

from .base import LLMError

log = logging.getLogger(__name__)

BASE_URL = "https://openrouter.ai/api/v1"
MAX_TOKENS = 16000          # конспект с размышлениями обычно укладывается в 6–10 тыс.
TIMEOUT = httpx.Timeout(600, connect=20)
JSON_HINT = ("\n\nОтветь одним JSON-объектом строго по этой JSON-схеме — без пояснений, без markdown и без ```:\n")


class Unsupported(LLMError):
    """Модель не приняла запрос в таком виде (нет строгого JSON-режима, неверное имя и т. п.)."""
    retry = None


def parse_json(text: str) -> dict:
    """JSON из ответа: без строгого режима модели иногда оборачивают его в ```json … ``` или пишут текст вокруг."""
    t = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if fence:
        t = fence.group(1).strip()
    try:
        d = json.loads(t)
    except json.JSONDecodeError:
        a, b = t.find("{"), t.rfind("}")
        if a < 0 or b <= a:
            raise LLMError("Модель вернула ответ не в формате JSON.") from None
        try:
            d = json.loads(t[a:b + 1])
        except json.JSONDecodeError as e:
            raise LLMError("Модель вернула неполный ответ.") from e
    if not isinstance(d, dict):
        raise LLMError("Модель вернула ответ не в формате JSON.")
    return d


def _error(status: int, body) -> LLMError:
    err = body.get("error") if isinstance(body, dict) else None
    err = err if isinstance(err, dict) else {}
    msg = str(err.get("message") or "")[:300]
    if isinstance(err.get("code"), int):          # ошибка может прийти и в ответе со статусом 200
        status = err["code"]
    if status == 401:
        return LLMError("Ключ OpenRouter не принят (проверьте OPENROUTER_API_KEY).")
    if status == 402:
        return LLMError("На счёте OpenRouter закончились деньги — пополните баланс на openrouter.ai.")
    if status == 403:
        return LLMError("OpenRouter отклонил запрос (фильтр модели или ограничения по стране).")
    if status == 429:
        return LLMError("OpenRouter: слишком много запросов, попробуйте позже.")
    if status in (400, 404, 422):
        if "data policy" in msg.lower():
            return LLMError("OpenRouter: модель недоступна при ваших настройках приватности "
                            "(openrouter.ai → Settings → Privacy).")
        return Unsupported(f"OpenRouter: {msg or f'ошибка {status}'}")
    if status == 408:
        return LLMError("OpenRouter не дождался ответа модели.")
    log.error("openrouter %s: %s", status, msg)
    return LLMError(f"OpenRouter: ошибка {status}" + (f" — {msg[:120]}" if msg else ""))


class OpenRouterProvider:
    name = "openrouter"

    def __init__(self, api_key: str, model: str, client: httpx.AsyncClient | None = None):
        self._key, self._model, self._client = api_key, model, client
        self.name = f"openrouter:{model}"

    async def complete(self, system: str, prompt: str) -> str:
        return self._text(await self._post(self._body(system, prompt)))

    async def complete_json(self, system: str, prompt: str, schema: dict) -> dict:
        strict = {"response_format": {"type": "json_schema",
                                      "json_schema": {"name": "answer", "strict": True, "schema": schema}},
                  # только площадки, где модель действительно умеет отвечать по схеме (и такой длины ответа)
                  "provider": {"require_parameters": True}}
        attempts = [{**self._body(system, prompt), **strict},
                    {**self._body(system, prompt, limit=False), **strict},
                    self._body(system + JSON_HINT + json.dumps(schema, ensure_ascii=False), prompt, limit=False)]
        for i, body in enumerate(attempts):
            try:
                data = await self._post(body)
                break
            except Unsupported as e:
                if i == len(attempts) - 1:
                    raise
                log.info("openrouter %s: attempt %d not accepted (%s)", self._model, i + 1, e)
        return parse_json(self._text(data))

    def _body(self, system: str, prompt: str, limit: bool = True) -> dict:
        return {"model": self._model, **({"max_tokens": MAX_TOKENS} if limit else {}),
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}

    async def _send(self, body: dict) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._key}"}
        url = f"{BASE_URL}/chat/completions"
        try:
            if self._client is not None:
                return await self._client.post(url, json=body, headers=headers)
            async with httpx.AsyncClient(timeout=TIMEOUT) as c:
                return await c.post(url, json=body, headers=headers)
        except httpx.TimeoutException as e:
            raise LLMError("OpenRouter не ответил вовремя.") from e
        except httpx.HTTPError as e:
            raise LLMError("Нет связи с OpenRouter.") from e

    async def _post(self, body: dict) -> dict:
        r = await self._send(body)
        try:
            data = r.json()
        except ValueError:
            data = None
        if r.status_code >= 400 or not isinstance(data, dict) or data.get("error"):
            raise _error(r.status_code, data)
        u = data.get("usage") or {}
        cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
        llm_usage.report(self._model, max(0, int(u.get("prompt_tokens") or 0) - cached),
                         int(u.get("completion_tokens") or 0), cached, 0, float(u.get("cost") or 0.0),
                         provider="openrouter")
        return data

    def _text(self, data: dict) -> str:
        choice = (data.get("choices") or [{}])[0] or {}
        if choice.get("error"):
            raise _error(200, {"error": choice["error"]})
        reason = choice.get("finish_reason")
        if reason == "length":
            raise LLMError("Ответ модели не поместился в лимит.", retry=None)
        if reason == "content_filter":
            raise LLMError("Модель отказалась обрабатывать этот текст.", retry=None)
        content = (choice.get("message") or {}).get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        text = (content or "").strip()
        if not text:
            raise LLMError("Модель вернула пустой ответ.")
        return text

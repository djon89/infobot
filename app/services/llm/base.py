from typing import Protocol

from app.services.errors import TEMP, Retryable


class LLMError(Retryable):
    """Модель не ответила как надо. Обычно это временно (перегрузка, сеть, лимит); окончательное — retry=None."""
    retry = TEMP


class LLMProvider(Protocol):
    name: str

    async def complete(self, system: str, prompt: str) -> str: ...

    async def complete_json(self, system: str, prompt: str, schema: dict) -> dict:
        """Ответ строго по JSON-схеме."""
        ...

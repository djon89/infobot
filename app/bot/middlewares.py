from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message

from app import plans, runtime
from app.config import Settings
from app.db.models import Subscription

PAY_COMMANDS = ("/paysupport", "/terms", "/premium")


def _about_payment(event) -> bool:
    if isinstance(event, Message):
        return (event.text or "").startswith(PAY_COMMANDS)
    return (getattr(event, "data", None) or "").startswith("prem")


class AccessMiddleware(BaseMiddleware):
    """Закрытый режим: бот отвечает только владельцам, списку ALLOWLIST_IDS и тем, кого владелец добавил /allow.
    Режим переключается в /admin (хранится в базе), поэтому читается на каждое сообщение.

    Деньги важнее режима: сообщение об оплате проходит всегда (звёзды уже списаны — Премиум нужно выдать),
    действующие подписчики пользуются ботом и в закрытом режиме, а бывшие — могут открыть /premium,
    /terms и /paysupport, чтобы отключить продление или попросить возврат."""

    def __init__(self, settings: Settings):
        self.s = settings

    async def __call__(self, handler: Callable[[Any, dict], Awaitable[Any]], event: Message | CallbackQuery, data: dict):
        u = event.from_user
        if u is None:
            return None
        if u.id in self.s.owner_ids:
            return await handler(event, data)
        if isinstance(event, Message) and (event.successful_payment or event.refunded_payment):
            return await handler(event, data)
        mode = self.s.access_mode
        allowed = u.id in self.s.allowlist_ids
        sessionmaker = data.get("sessionmaker")
        sub = active = None
        if sessionmaker is not None:
            async with sessionmaker() as s:
                mode = (await runtime.load(s, self.s)).access_mode
                if mode == "allowlist":
                    allowed = await runtime.is_allowed(s, self.s, u.id)
                    if not allowed:
                        sub = await s.get(Subscription, u.id)
                        active = await plans.active_subscription(s, u.id)
        if mode == "allowlist" and not allowed:
            if not active and not (sub and _about_payment(event)):
                await event.answer(f"Бот пока работает в закрытом режиме. Загляните позже.\nВаш ID: {u.id}")
                return None
        return await handler(event, data)

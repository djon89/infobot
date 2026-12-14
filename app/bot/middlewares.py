from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import (CallbackQuery, ChosenInlineResult, InlineQuery, InlineQueryResultArticle,
                           InlineQueryResultsButton, InputTextMessageContent, Message)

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

    async def __call__(self, handler: Callable[[Any, dict], Awaitable[Any]], event, data: dict):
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
                await _closed(event, u.id)
                if sessionmaker is not None and not isinstance(event, (InlineQuery, ChosenInlineResult, CallbackQuery)) \
                        and not getattr(event, "guest_query_id", None):
                    await _tell_owners(event, sessionmaker, self.s.owner_ids)
                return None
        return await handler(event, data)


CLOSED = "Бот пока работает в закрытом режиме. Загляните позже."
NOTICE_KEY = "closed_notice"           # BotMeta: когда последний раз писали владельцу, что закрытый бот кому-то отказал
NOTICE_EVERY = 6 * 3600


async def _tell_owners(event: Message, sessionmaker, owner_ids) -> None:
    """Бот закрыт, а новый человек пытается начать — сказать владельцу (не чаще раза в 6 часов), с кнопками
    «открыть для всех» и «пустить его». Иначе можно долго не замечать, что новые люди уходят ни с чем."""
    import html
    import time

    from aiogram.types import InlineKeyboardButton as B, InlineKeyboardMarkup

    from app.db.models import BotMeta
    try:
        async with sessionmaker() as s:
            row = await s.get(BotMeta, NOTICE_KEY)
            now = int(time.time())
            if row and row.value.isdigit() and now - int(row.value) < NOTICE_EVERY:
                return
            if row:
                row.value = str(now)
            else:
                s.add(BotMeta(key=NOTICE_KEY, value=str(now)))
            await s.commit()
        u = event.from_user
        who = f"@{u.username}" if u.username else html.escape(u.first_name or "")
        text = (f"🔒 <b>Бот закрыт — новый человек не смог начать:</b> {who} (<code>{u.id}</code>).\n\n"
                "Сейчас все новые люди видят «Бот пока работает в закрытом режиме». Открыть бот для всех — кнопкой ниже "
                "или в /admin.")
        kb = InlineKeyboardMarkup(inline_keyboard=[[B(text="🔓 Открыть для всех", callback_data="adm:open"),
                                                    B(text="➕ Пустить только его", callback_data=f"adm:allow:{u.id}")]])
        for oid in owner_ids:
            try:
                await event.bot.send_message(oid, text, reply_markup=kb)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 — уведомление не должно мешать
        import logging
        logging.getLogger(__name__).warning("closed-bot notice failed", exc_info=True)


async def _closed(event, user_id: int) -> None:
    """Сказать, что бот закрыт, — способом, который подходит этому событию."""
    if isinstance(event, InlineQuery):  # «@бот ссылка» в чужом чате
        await event.answer([], cache_time=60, is_personal=True,
                           button=InlineQueryResultsButton(text="Бот пока в закрытом режиме", start_parameter="closed"))
    elif isinstance(event, ChosenInlineResult):
        return
    elif isinstance(event, Message) and event.guest_query_id:  # позвали через @ в чате, где бота нет
        await event.bot.answer_guest_query(guest_query_id=event.guest_query_id, result=InlineQueryResultArticle(
            id="closed", title=CLOSED, input_message_content=InputTextMessageContent(message_text=CLOSED)))
    else:
        await event.answer(f"{CLOSED}\nВаш ID: {user_id}")

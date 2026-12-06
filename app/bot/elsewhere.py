"""Бот в чужих чатах: включить inline-режим («@бот ссылка») и гостевой режим (вызов через @ там, где бота нет).

Включаем двумя отдельными запросами: если Telegram откажет в одном, второй всё равно заработает. Гостевой режим
Telegram даёт не всем ботам — например, требует имя, купленное на Fragment (BOT_GUESTCHAT_FRAGMENT_USERNAME_REQUIRED).
Это не сбой бота, поэтому такой отказ пишем в журнал как предупреждение, без тревоги владельцу, а причину
сохраняем, чтобы /admin объяснил её понятными словами.
"""
import logging

from app.db.models import BotMeta

GUEST_STATUS_KEY = "status:guest_mode"
log = logging.getLogger(__name__)


async def enable(bot, sessionmaker) -> tuple[bool, str]:
    """(inline включён, причина отказа гостевого режима или «ok»)."""
    inline_ok = True
    try:
        await bot.set_my_settings(supports_inline_queries=True, inline_query_placeholder="ссылка на YouTube-видео",
                                  inline_feedback_share_denominator=1)
    except Exception as e:  # noqa: BLE001 — без inline бот работает как раньше, в личном чате
        inline_ok = False
        log.warning("cannot enable inline mode: %s", e)
    guest = "ok"
    try:
        await bot.set_my_settings(supports_guest_queries=True)
    except Exception as e:  # noqa: BLE001
        guest = str(getattr(e, "message", "") or e)[:300]
        log.warning("guest mode unavailable: %s", guest)
    try:
        async with sessionmaker() as s:
            row = await s.get(BotMeta, GUEST_STATUS_KEY)
            if row:
                row.value = guest
            else:
                s.add(BotMeta(key=GUEST_STATUS_KEY, value=guest))
            await s.commit()
    except Exception:  # noqa: BLE001
        log.warning("cannot save guest mode status", exc_info=True)
    return inline_ok, guest


def guest_reason(status: str | None) -> str:
    """Почему гостевой режим не включился — понятными словами."""
    if not status or status == "ok":
        return "Telegram его пока не включил — перезапустите бота"
    if "FRAGMENT" in status.upper():
        return ("Telegram даёт его только ботам с именем, купленным на Fragment (fragment.com) — это платные "
                "короткие имена. «@бот ссылка» в чатах при этом работает")
    return f"Telegram ответил: {status}"

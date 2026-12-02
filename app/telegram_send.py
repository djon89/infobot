"""Отправка «статей»: rich-сообщение Telegram, а если клиент/сервер его не принял — обычный HTML."""
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InputRichMessage, ReplyParameters

from app.telegram_format import split_message

log = logging.getLogger(__name__)


async def send_article(bot: Bot, chat_id: int, blocks: list, fallback_html: str,
                       reply_markup=None, reply_to: int | None = None):
    reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None
    from app.render import is_tag_block
    current = blocks
    for _ in range(3):
        try:
            return await bot.send_rich_message(chat_id, rich_message=InputRichMessage(blocks=current),
                                               reply_markup=reply_markup, reply_parameters=reply)
        except TelegramBadRequest as e:
            log.warning("rich message rejected (%s)", e)
            err = str(e).upper()
            photo = any(getattr(b, "type", None) == "photo" for b in current)
            tag = any(is_tag_block(b) for b in current)
            if photo and (not tag or any(w in err for w in ("MEDIA", "PHOTO", "WEBPAGE", "IMAGE"))):
                current = [b for b in current if getattr(b, "type", None) != "photo"]  # без обложки
            elif tag:  # не принят хештег — без него (он есть и в подписи к файлу конспекта)
                current = [b for b in current if not is_tag_block(b)]
            else:
                break
    log.warning("sending HTML fallback")
    parts = split_message(fallback_html)
    msg = None
    for i, part in enumerate(parts):
        msg = await bot.send_message(chat_id, part, disable_web_page_preview=True,
                                     reply_parameters=reply if i == 0 else None,
                                     reply_markup=reply_markup if i == len(parts) - 1 else None)
    return msg


async def send_or_edit_rich(bot: Bot, chat_id: int, blocks: list, fallback_html: str, reply_markup=None,
                            edit_message_id: int | None = None):
    """Отредактировать сообщение (листание) или отправить новое; при отказе rich — HTML."""
    if edit_message_id:
        try:
            return await bot.edit_message_text(chat_id=chat_id, message_id=edit_message_id,
                                               rich_message=InputRichMessage(blocks=blocks), reply_markup=reply_markup)
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return None
            log.warning("rich edit rejected (%s)", e)
            try:  # сообщение было обычным текстом (запасной вид) — редактируем так же
                return await bot.edit_message_text(fallback_html[:4096], chat_id=chat_id, message_id=edit_message_id,
                                                   reply_markup=reply_markup, disable_web_page_preview=True)
            except TelegramBadRequest:
                pass
            try:
                await bot.delete_message(chat_id, edit_message_id)
            except TelegramBadRequest:
                pass
    return await send_article(bot, chat_id, blocks, fallback_html, reply_markup=reply_markup)

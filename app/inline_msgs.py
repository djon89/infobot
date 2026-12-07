"""Сообщения бота в чужих чатах: inline-режим (@бот ссылка) и гостевой режим (бота позвали через @ в чате,
где его нет). Такое сообщение отправлено «через бота», своего message_id у бота нет — правим по inline_message_id:
сначала «⏳ готовлю…», потом подменяем на конспект или на видео.
"""
import html
import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InputMediaAudio, InputMediaVideo, InputRichMessage

from app import referrals, render
from app.services.youtube import VideoMeta

log = logging.getLogger(__name__)
TG_LIMIT = 4096


def thumb(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def open_url(username: str, video_id: str | None, user_id: int) -> str | None:
    """Ссылка «открыть в боте»: на конспект этого видео с приглашением от того, кто позвал бота."""
    if not username:
        return None
    return referrals.summary_link(username, video_id, user_id) if video_id else referrals.ref_link(username, user_id)


def summary_rich(meta: VideoMeta, d: dict, is_generated: bool = False) -> InputRichMessage:
    """Конспект для чужого чата: без обложки — в inline-сообщении можно только уже загруженные в Telegram файлы."""
    note = " (авто-субтитры)" if is_generated else ""
    return InputRichMessage(blocks=render.summary_blocks(meta, d, note, None))


def summary_html(meta: VideoMeta, d: dict) -> str:
    """Запасной вид, если rich-сообщение не принято: короткая версия, одним сообщением."""
    text = render.short_html(meta, d)
    return text if len(text) <= TG_LIMIT else render.short_html(meta, {**d, "watch_advice": None})[:TG_LIMIT]


async def edit_text(bot, inline_id: str, text: str, markup=None) -> None:
    try:
        await bot.edit_message_text(text, inline_message_id=inline_id, reply_markup=markup,
                                    disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            log.info("inline edit failed: %s", e)


async def show_summary(bot, inline_id: str, meta: VideoMeta, d: dict, markup, is_generated: bool = False) -> None:
    try:
        await bot.edit_message_text(inline_message_id=inline_id, rich_message=summary_rich(meta, d, is_generated),
                                    reply_markup=markup)
    except TelegramBadRequest as e:
        log.warning("inline rich summary rejected (%s), sending the short HTML", e)
        await edit_text(bot, inline_id, summary_html(meta, d), markup)


async def show_media(bot, inline_id: str, file_id: str, is_audio: bool, caption: str, markup) -> None:
    media = (InputMediaAudio(media=file_id, caption=caption) if is_audio
             else InputMediaVideo(media=file_id, caption=caption, supports_streaming=True))
    await bot.edit_message_media(inline_message_id=inline_id, media=media, reply_markup=markup)


def waiting(what: str, title: str | None) -> str:
    name = f" «{html.escape(title)}»" if title else ""
    return {"s": f"⏳ Делаю конспект видео{name} — обычно 1–3 минуты…",
            "d": f"⏳ Скачиваю видео{name}…"}[what]


LIMIT_TEXT = ("⏳ У {name} закончился лимит {what} на этой неделе. Продолжить можно в боте: "
              "там видно, когда лимит обновится, и есть Премиум.")
LIMIT_WHAT = {"s": "конспектов", "d": "скачиваний"}


def limit_text(name: str, what: str) -> str:
    return LIMIT_TEXT.format(name=name, what=LIMIT_WHAT[what])

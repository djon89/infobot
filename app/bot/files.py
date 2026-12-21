"""Файлы, которые присылают боту: видео, звук, голосовые, кружки (и документы с видео или звуком).

Бот распознаёт речь (app/speech.py) и делает текст и конспект — как для видео по ссылке. Файл получает номер
внутри бота «.u…» (как видео других площадок), а в ext_videos хранится «tg:<file_id>» — по нему воркер берёт файл.
- Голосовые и кружки — сразу текстом (это обычно и нужно: «что там говорят»), дальше — кнопка «Конспект».
- Видео, звук и документы — карточка с кнопками «📝 Конспект» и «📄 Текст».
- Если в подписи есть ссылка на видео — работаем со ссылкой (пересланный пост с видео и ссылкой).
- Документы с текстом (PDF, DOCX, TXT, MD, HTML…) — сразу конспект документа (app/reading.py, номер «.e…»).
Ограничения: облачный Bot API отдаёт ботам файлы до 20 МБ (свой сервер Bot API — до 2 ГБ); длительность — потолок
тарифа (stt_free_minutes / stt_premium_minutes).
"""
import logging
import os
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.types import Message
from arq.connections import ArqRedis

from app import speech, texts
from app.bot import keyboards as kb
from app.config import Settings
from app.db import repo
from app.db.models import ExtVideo
from app.services import platforms
from app.services.youtube import extract_video_ids

log = logging.getLogger(__name__)
router = Router(name="files")

MEDIA_EXT = {".mp3", ".m4a", ".ogg", ".oga", ".opus", ".wav", ".flac", ".aac", ".wma", ".amr", ".mp4", ".mov",
             ".mkv", ".webm", ".avi", ".m4v", ".3gp", ".mpeg", ".mpg"}


def media_of(m: Message):
    """(файл, вид, название, длительность) — если в сообщении видео, звук, голосовое или кружок; иначе None."""
    when = (m.forward_date or m.date or datetime.now(timezone.utc)).strftime("%d.%m %H:%M")
    if m.voice:
        return m.voice, "🎙", f"Голосовое от {when}", m.voice.duration
    if m.video_note:
        return m.video_note, "⭕", f"Кружок от {when}", m.video_note.duration
    if m.audio:
        a = m.audio
        name = " — ".join(x for x in (a.performer, a.title) if x) or a.file_name or f"Аудио от {when}"
        return a, "🎵", name, a.duration
    if m.video:
        return m.video, "🎬", m.video.file_name or (m.caption or "").split("\n")[0][:100] or f"Видео от {when}", \
            m.video.duration
    d = m.document
    if d is not None:
        mime = (d.mime_type or "").lower()
        ext = os.path.splitext(d.file_name or "")[1].lower()
        if mime.startswith(("audio/", "video/")) or ext in MEDIA_EXT:
            return d, "📎", d.file_name or f"Файл от {when}", None
    return None


def _author(m: Message) -> str | None:
    """Кто автор пересланного голосового или видео — для заголовка конспекта."""
    o = m.forward_origin
    if o is None:
        return None
    for attr in ("sender_user", "chat", "sender_chat"):
        x = getattr(o, attr, None)
        if x is not None:
            return getattr(x, "full_name", None) or getattr(x, "title", None)
    return getattr(o, "sender_user_name", None)


def _has_link(m: Message) -> bool:
    from app.bot.handlers import message_text
    text = message_text(m)
    return bool(extract_video_ids(text) or platforms.extract_links(text))


def text_document(m: Message):
    """Документ с текстом (PDF, Word, TXT…) — для конспекта документа; иначе None."""
    from app.services.articles import TEXT_EXT
    d = m.document
    if d is None:
        return None
    mime = (d.mime_type or "").lower()
    ext = os.path.splitext(d.file_name or "")[1].lower()
    if ext in TEXT_EXT or mime in ("application/pdf", "text/plain", "text/markdown", "text/html") \
            or "officedocument.wordprocessing" in mime:
        return d
    return None


async def _document(m: Message, d, settings: Settings, sessionmaker, arq: ArqRedis) -> None:
    from app.bot import handlers
    owner = m.from_user.id in settings.owner_ids
    if not settings.telegram_api_url and (d.file_size or 0) > speech.CLOUD_FILE_LIMIT:
        await m.answer("Файл больше 20 МБ — Telegram не отдаёт ботам такие файлы. Пришлите файл поменьше."
                       + ("\nДля владельца: с собственным сервером Bot API (localapi) можно до 2 ГБ." if owner else ""))
        return
    vid = platforms.ext_id("document", d.file_unique_id)
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        row = await s.get(ExtVideo, vid)
        if row is None:
            s.add(ExtVideo(id=vid, platform="document", url=f"tg:{d.file_id}", title=(d.file_name or "Документ")[:500],
                           author=_author(m)))
        else:
            row.url = f"tg:{d.file_id}"
        await s.commit()
    await handlers._enqueue_summary(handlers.Origin.from_msg(m), settings, sessionmaker, arq, vid)


@router.message(F.voice | F.video_note | F.audio | F.video | F.document)
async def on_media(m: Message, settings: Settings, sessionmaker, arq: ArqRedis):
    from app.bot import handlers
    if (doc := text_document(m)) is not None and not (m.caption and _has_link(m)):
        await _document(m, doc, settings, sessionmaker, arq)
        return
    found = media_of(m)
    if found is None or (m.caption and _has_link(m)):
        if m.caption:                      # документ не со звуком или подпись со ссылкой — как обычное сообщение
            await handlers.on_text(m, settings, sessionmaker, arq)
        elif found is None:
            await m.answer("Такой файл не разберу. Пришлите видео, звук, голосовое или кружок — распознаю речь "
                           "и сделаю текст и конспект; документ (PDF, Word, TXT) — сделаю конспект. Или ссылку.")
        return
    f, icon, title, duration = found
    owner = m.from_user.id in settings.owner_ids
    if not speech.available(settings):
        await m.answer("Распознавание речи пока не включено." + (
            "\nДля владельца: добавьте на сервере ключ OpenRouter — "
            "<code>cd /opt/infobot && bash deploy/setenv.sh OPENROUTER_API_KEY ключ</code>" if owner else ""))
        return
    if not settings.telegram_api_url and (f.file_size or 0) > speech.CLOUD_FILE_LIMIT:
        await m.answer("Файл больше 20 МБ — Telegram не отдаёт ботам такие файлы. Пришлите файл поменьше "
                       "или ссылку на видео." + ("\nДля владельца: с собственным сервером Bot API (localapi) "
                                                  "можно принимать файлы до 2 ГБ." if owner else ""))
        return
    cap, rt, plan = await speech.limit({"sessionmaker": sessionmaker, "settings": settings}, m.from_user.id)
    if duration:
        try:
            speech.check(duration, cap, plan, rt)
        except speech.TooLong as e:
            await m.answer(f"⏱ {e}")
            return
    vid = platforms.ext_id("file", f.file_unique_id)
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        row = await s.get(ExtVideo, vid)
        if row is None:
            s.add(ExtVideo(id=vid, platform="file", url=f"tg:{f.file_id}", title=title[:500], author=_author(m)))
        else:
            row.url = f"tg:{f.file_id}"    # тот же файл прислали снова — берём свежий file_id
        await s.commit()
    if m.voice or m.video_note:            # голосовое и кружок — сразу текст
        await handlers._enqueue_transcript(handlers.Origin.from_msg(m), settings, sessionmaker, arq, vid)
        return
    await m.answer(texts.file_card(icon, title, duration), reply_markup=kb.file_card(vid),
                   reply_to_message_id=m.message_id)

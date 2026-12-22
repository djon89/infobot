"""Конспект текста: откуда взять текст статьи, поста или документа (по аналогии с app/speech.py для речи).

- «.a…» — статья по ссылке (любой сайт; пост публичного Telegram-канала t.me/канал/123) — скачиваем страницу;
- «.x…» — пост X: текст и «статья X» через FxTwitter; если в посте видео и почти нет текста — None (тогда речь);
- «.e…» — документ, присланный боту (PDF, DOCX, TXT…) — берём файл из Telegram;
- «.m…» — пересланный пост или длинное сообщение: текст сохраняется сразу при получении (handlers), сюда не доходит.
Текст кэшируется в videos, как расшифровка (source «text:…»), и конспект пишется по нему (summarizer.summarize_text).
"""
import logging
import os
import re
import shutil
import tempfile

from app.db.models import ExtVideo
from app.services import articles, platforms
from app.services.transcript.base import Transcript, TranscriptError

log = logging.getLogger(__name__)

X_TEXT_WITH_VIDEO = 1500   # пост X с видео, но с длинным текстом (статья с роликом) — конспект по тексту


async def _say(status, text: str) -> None:
    if status is not None:
        try:
            await status(text)
        except Exception:  # noqa: BLE001
            pass


async def _remember(ctx, video_id: str, a: articles.Article) -> None:
    """Название и автор — из текста (если раньше их не знали)."""
    async with ctx["sessionmaker"]() as db:
        row = await db.get(ExtVideo, video_id)
        if row is not None:
            if a.title and (not row.title or row.title.startswith(("Видео · ", "Статья"))):
                row.title = a.title[:500]
            if a.author and not row.author:
                row.author = a.author[:200]
            await db.commit()


async def transcript(ctx, video_id: str, status=None) -> Transcript | None:
    """Текст для конспекта или None — это видео (пост X с роликом): тогда конспект по речи."""
    async with ctx["sessionmaker"]() as db:
        row = await db.get(ExtVideo, video_id)
    if row is None:
        raise TranscriptError("Ссылка устарела — пришлите её ещё раз.")
    kind = video_id[1:2]
    if kind == "x":
        m = re.search(r"/status(?:es)?/(\d+)", row.url or "")
        if not m:
            return None
        try:
            a = await articles.x_post(m.group(1))
        except articles.ArticleError as e:
            log.info("x post %s: %s", video_id, e)
            if e.retry:
                raise                         # сервис временно не ответил: вызывающий попробует как видео
            return None                       # текста нет — попробуем как видео
        if a.has_video and len(a.text) < X_TEXT_WITH_VIDEO:
            return None
        source = "text:x"
    elif kind == "a":
        await _say(status, "📖 Читаю статью…")
        a = await articles.from_url(row.url)
        source = "text:web"
    elif kind == "e":
        await _say(status, "📖 Читаю документ…")
        a = await _document(ctx, row)
        source = "text:file"
    else:
        raise TranscriptError("Текст этого сообщения устарел — перешлите его ещё раз.")
    t = articles.to_transcript(video_id, a, source)
    await _remember(ctx, video_id, a)
    if a.truncated:
        log.info("text %s truncated to %d chars", video_id, articles.MAX_CHARS)
    return t


async def _document(ctx, row: ExtVideo) -> articles.Article:
    from app import speech
    workdir = tempfile.mkdtemp(prefix="doc-")
    try:
        path = await speech._telegram_file(ctx["bot"], row.url[3:], workdir,
                                           getattr(ctx["settings"], "tgfiles_url", None))
        if os.path.getsize(path) > articles.MAX_BYTES:
            raise articles.ArticleError("Документ слишком большой (больше 20 МБ).")
        with open(path, "rb") as f:
            data = f.read()
        return articles.from_file(row.title or os.path.basename(path), data)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def is_text_kind(video_id: str) -> bool:
    """Где текст может заменить видео: тексты и посты X."""
    return platforms.is_text(video_id) or video_id.startswith(".x")

"""Текст для конспекта, когда это не видео: статья на сайте, пост в X (в том числе длинная «статья X»), пост из
публичного Telegram-канала, пересланное сообщение, документ (PDF, DOCX, TXT, MD, HTML).

Текст превращается в «расшифровку» из абзацев (Transcript, source «text:…») — дальше всё как у видео: кэш в videos,
конспект, библиотека, хештег. Только вместо таймкодов — номера абзацев (в конспекте их не показываем).

Безопасность: бот скачивает страницы по ссылкам от людей, поэтому адреса внутри сервера и локальной сети запрещены
(иначе по ссылке можно было бы достучаться до базы или внутренних сервисов): проверяем каждый адрес и каждую
переадресацию; размер ответа ограничен.
"""
import asyncio
import io
import ipaddress
import json
import logging
import re
import socket
import zipfile
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from app.services.errors import SHORT
from app.services.transcript.base import Segment, Transcript, TranscriptError

log = logging.getLogger(__name__)

MAX_BYTES = 20 * 1024 * 1024          # страница или документ — не больше 20 МБ
MAX_CHARS = 250_000                   # ≈ 120 страниц: длиннее — берём начало и честно пишем об этом
MIN_CHARS = 200                       # меньше — это не статья (или текст не нашёлся)
TIMEOUT = httpx.Timeout(30, connect=10)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")
TEXT_EXT = {".pdf", ".txt", ".md", ".markdown", ".docx", ".html", ".htm", ".rtf", ".csv", ".json", ".xml", ".srt",
            ".vtt", ".log"}


class ArticleError(TranscriptError):
    """Не получилось достать текст (сообщение можно показать человеку)."""


@dataclass
class Article:
    title: str
    author: str | None
    text: str
    truncated: bool = False
    has_video: bool = False       # пост X с видео — конспект по речи, а не по тексту


# ---------- безопасная загрузка ----------

def _public_host(host: str) -> bool:
    """Адрес ведёт в интернет, а не на сам сервер или во внутреннюю сеть (docker, роутер, облачные метаданные)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            return False
    return bool(infos)


async def fetch(url: str, client: httpx.AsyncClient | None = None, check_host=None) -> httpx.Response:
    """GET с проверкой адреса на каждой переадресации и ограничением размера. Ответ — с полностью прочитанным телом."""
    check = check_host or (lambda h: asyncio.to_thread(_public_host, h))
    own = client is None
    client = client or httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": UA,
                                                                    "Accept-Language": "ru,en;q=0.8"})
    try:
        for _ in range(6):
            u = urlparse(url)
            if u.scheme not in ("http", "https") or not u.hostname:
                raise ArticleError("Это не ссылка на страницу.")
            if u.port not in (None, 80, 443) or not await check(u.hostname):
                raise ArticleError("По этой ссылке открыть страницу нельзя.")
            async with client.stream("GET", url, follow_redirects=False) as r:
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                if r.status_code in (401, 403):
                    raise ArticleError("Сайт не пускает бота к этой странице (нужен вход или защита от ботов).")
                if r.status_code == 404:
                    raise ArticleError("Страница не найдена — проверьте ссылку.")
                if r.status_code >= 400:
                    raise ArticleError(f"Сайт ответил ошибкой {r.status_code}.",
                                       retry=SHORT if r.status_code == 429 or r.status_code >= 500 else None)
                if int(r.headers.get("content-length") or 0) > MAX_BYTES:
                    raise ArticleError("Страница или файл слишком большие (больше 20 МБ).")
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise ArticleError("Страница или файл слишком большие (больше 20 МБ).")
                r._content = bytes(body)      # дальше читаем как обычный ответ
                r.final_url = url
                return r
        raise ArticleError("Слишком много переадресаций.")
    except httpx.HTTPError as e:
        raise ArticleError("Сайт не ответил — попробуйте позже.", retry=SHORT) from e
    finally:
        if own:
            await client.aclose()


# ---------- извлечение текста ----------

def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def from_html(html: str, url: str | None = None) -> Article:
    """Основной текст страницы — без меню, рекламы и комментариев (trafilatura)."""
    import trafilatura
    text = trafilatura.extract(html, url=url, include_comments=False, include_tables=True, favor_recall=True) or ""
    meta = trafilatura.extract_metadata(html, default_url=url)
    title = (meta.title if meta and meta.title else "") or _title_tag(html)
    author = meta.author if meta and meta.author else (meta.sitename if meta and meta.sitename else None)
    return Article(title.strip()[:300] or "Статья", author, _clean(text))


def _title_tag(html: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    from html import unescape
    return unescape(m.group(1)).strip() if m else ""


def from_pdf(data: bytes) -> str:
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        pages, total = [], 0
        for p in reader.pages:
            t = p.extract_text() or ""
            pages.append(t)
            total += len(t)
            if total > MAX_CHARS * 1.2:
                break
    except Exception as e:  # noqa: BLE001 — битый или зашифрованный PDF
        raise ArticleError("Не получилось открыть PDF (файл повреждён или защищён паролем).") from e
    text = _clean("\n\n".join(pages))
    if len(text) < 20:
        raise ArticleError("В PDF нет текста — похоже, это скан или картинки. Такие пока не читаю.")
    return text


def from_docx(data: bytes) -> str:
    """Текст Word-документа: абзацы из word/document.xml (без сторонних библиотек)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, KeyError) as e:
        raise ArticleError("Не получилось открыть документ Word.") from e
    paras = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
        runs = re.findall(r"<w:t(?: [^>]*)?>(.*?)</w:t>", p, re.S)
        if runs:
            from html import unescape
            paras.append(unescape("".join(runs)))
    return _clean("\n\n".join(paras))


def decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def from_file(name: str, data: bytes, mime: str = "") -> Article:
    """Документ, присланный боту."""
    low, mime = (name or "").lower(), (mime or "").lower()
    title = re.sub(r"\.[a-z0-9]{1,5}$", "", name or "", flags=re.I) or "Документ"
    if low.endswith(".pdf") or "pdf" in mime or data[:5] == b"%PDF-":
        text = from_pdf(data)
    elif low.endswith(".docx") or "officedocument.wordprocessing" in mime:
        text = from_docx(data)
    elif low.endswith((".html", ".htm")) or "html" in mime:
        a = from_html(decode(data))
        return Article(a.title if a.title != "Статья" else title, a.author, a.text)
    elif low.endswith(".rtf"):
        text = _clean(re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", decode(data)))
    else:
        text = _clean(decode(data))
    return Article(title, None, text)


# ---------- X (Twitter) и Telegram ----------

X_API = "https://api.fxtwitter.com/i/status/{id}"   # открытый сервис превью ссылок X (FxTwitter): текст без входа


def _article_text(art) -> str:
    """Тело «статьи X»: блоки content.blocks[].text; если устройство другое — все строки «text» внутри."""
    content = art.get("content") if isinstance(art, dict) else None
    blocks = content.get("blocks") if isinstance(content, dict) else None
    if isinstance(blocks, list):
        return "\n\n".join(str(b.get("text") or "").strip() for b in blocks if isinstance(b, dict) and b.get("text"))
    found: list[str] = []

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "text" and isinstance(v, str) and v.strip():
                    found.append(v.strip())
                else:
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(content)
    return "\n\n".join(found)


def parse_x(data: dict) -> Article:
    t = data.get("tweet") or data.get("status") or {}
    if not isinstance(t, dict) or not t:
        raise ArticleError("Пост в X не найден (удалён или закрыт).")
    author = t.get("author") or {}
    name = author.get("name") or author.get("screen_name")
    handle = f"@{author['screen_name']}" if author.get("screen_name") else None
    by = " · ".join(x for x in (name, handle) if x and x != author.get("screen_name")) or handle
    media = t.get("media") or {}
    has_video = bool(media.get("videos")) or any(
        isinstance(m, dict) and m.get("type") in ("video", "gif") for m in media.get("all") or [])
    parts, title = [], ""
    art = t.get("article") or data.get("article")      # «статья X»: в tweet.article (у части версий — на верхнем уровне)
    if isinstance(art, dict) and art:
        title = str(art.get("title") or "").strip()
        body = _article_text(art) or str(art.get("preview_text") or "")
        if body:
            parts.append(body)
    raw = t.get("raw_text")
    text = str((raw.get("text") if isinstance(raw, dict) else None) or t.get("text") or "")
    if text and text.strip() not in "\n".join(parts):
        parts.insert(0, text.strip())
    q = t.get("quote")
    if isinstance(q, dict) and q.get("text"):
        qa = (q.get("author") or {}).get("name") or "автор"
        parts.append(f"Цитируемый пост ({qa}):\n{q['text']}")
    full = _clean("\n\n".join(parts))
    if not title:
        first = full.split("\n", 1)[0]
        title = (first[:90] + "…") if len(first) > 90 else first or "Пост в X"
    return Article(title, by, full, has_video=has_video)


async def x_post(status_id: str, client: httpx.AsyncClient | None = None) -> Article:
    """Пост или «статья» X по номеру: текст, автор, есть ли видео."""
    r = await fetch(X_API.format(id=status_id), client)
    try:
        data = json.loads(r.content)
    except ValueError as e:
        raise ArticleError("X не отдал текст поста — попробуйте позже.", retry=SHORT) from e
    return parse_x(data)


_TME = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z]\w{3,31})/(\d{1,9})", re.I)


def tme_post(url: str) -> tuple[str, str] | None:
    m = _TME.search(url or "")
    return (m.group(1), m.group(2)) if m else None


def parse_tme(html: str) -> Article:
    """Пост публичного канала из виджета t.me (?embed=1)."""
    from html import unescape
    m = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', html, re.S)
    if not m:
        raise ArticleError("Пост не найден — канал закрытый или пост удалён.")
    body = re.sub(r"<br\s*/?>", "\n", m.group(1))
    body = _clean(unescape(re.sub(r"<[^>]+>", "", body)))
    ch = re.search(r'<a class="tgme_widget_message_owner_name"[^>]*>(?:<span[^>]*>)?(.*?)<', html, re.S)
    author = unescape(ch.group(1)).strip() if ch else None
    first = body.split("\n", 1)[0]
    return Article((first[:90] + "…") if len(first) > 90 else first or "Пост", author, body)


# ---------- что угодно по ссылке ----------

async def from_url(url: str, client: httpx.AsyncClient | None = None) -> Article:
    if (post := tme_post(url)) is not None:
        r = await fetch(f"https://t.me/{post[0]}/{post[1]}?embed=1&mode=tme", client)
        return parse_tme(r.text)
    r = await fetch(url, client)
    ctype = (r.headers.get("content-type") or "").lower()
    name = urlparse(getattr(r, "final_url", url)).path.rsplit("/", 1)[-1]
    if "pdf" in ctype or r.content[:5] == b"%PDF-":
        return from_file(name or "документ.pdf", r.content, "application/pdf")
    if ctype.startswith("text/plain"):
        return from_file(name or "текст.txt", r.content, ctype)
    if "html" not in ctype and "xml" not in ctype and ctype:
        raise ArticleError("По ссылке не страница с текстом, а файл другого вида.")
    return from_html(r.text, getattr(r, "final_url", url))


_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"'«»]+|(?<![\w@.])(?:[a-z0-9-]+\.)+[a-z]{2,24}/[^\s<>\"'«»]*", re.I)
_SKIP = re.compile(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?!(?:s/)?[A-Za-z]\w{3,31}/\d)", re.I)


def find_urls(text: str) -> list[str]:
    """Ссылки на страницы в тексте (без хвостовой пунктуации и повторов). Ссылки на Telegram — только на посты
    публичных каналов (t.me/канал/123), не на каналы, ботов и приглашения."""
    out = []
    for m in _URL.finditer(text or ""):
        u = m.group(0).rstrip(".,;:!?)]}»\"'")
        if not u.lower().startswith("http"):
            u = "https://" + u
        if _SKIP.match(u) or u in out:
            continue
        out.append(u.split("#", 1)[0])
    return out


def strip_urls(text: str) -> str:
    return _clean(_URL.sub(" ", text or ""))


def to_transcript(video_id: str, a: Article, source: str) -> Transcript:
    """Текст → «расшифровка» из абзацев (start — номер абзаца). Слишком длинный — обрезаем по MAX_CHARS."""
    text = a.text
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit("\n", 1)[0]
        a.truncated = True
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=\S)", text) if p.strip()]
    if len(" ".join(paras)) < MIN_CHARS:
        raise ArticleError("На странице не нашлось текста статьи — пришлите ссылку на саму статью "
                           "или перешлите её текст сообщением.")
    from app.services.stt import language_of
    return Transcript(video_id, language_of(text), False, [Segment(i, p) for i, p in enumerate(paras)], source)

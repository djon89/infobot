"""Конспекты текста: статьи по ссылкам, посты X и Telegram, пересланные посты, документы."""
import copy
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app import reading, render
from app.bot import files, handlers
from app.bot import keyboards as kb
from app.config import Settings
from app.db import repo
from app.db.models import ExtVideo, Video
from app.services import articles, platforms
from app.services.downloader import DownloadError
from app.worker import tasks
from tests.fixtures_summary import SUMMARY
from tests.helpers import FakeRouter, make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1], openrouter_api_key="k")
ARTICLE = """<html><head><title>Как спать лучше — Журнал</title><meta name="author" content="Иван Петров"></head><body>
<nav>Главная | Новости | Войти</nav><article><h1>Как спать лучше</h1>
<p>Учёные выяснили, что регулярный режим сна важнее его длительности. В исследовании участвовали 4000 человек.</p>
<p>Кофеин остаётся в крови до 10 часов, поэтому кофе после обеда ухудшает глубокий сон. Это подтверждают замеры.</p>
<p>Прохладная спальня (18 градусов) и утренний свет помогают быстрее засыпать и легче просыпаться.</p></article>
<footer>© 2026 Подписаться</footer></body></html>"""


def pdf_with(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offs = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    x = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for o in offs:
        out += b"%010d 00000 n \n" % o
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, x)
    return bytes(out)


# ---------- извлечение ----------

def test_extract_html_pdf_docx_txt():
    a = articles.from_html(ARTICLE, "https://example.com/sleep")
    assert a.title == "Как спать лучше" and a.author == "Иван Петров"
    assert "4000 человек" in a.text and "Войти" not in a.text and "Подписаться" not in a.text   # без меню и подвала
    assert "Regular schedule" in articles.from_file("r.pdf", pdf_with("Regular schedule beats long sleep")).text
    with pytest.raises(articles.ArticleError, match="скан"):
        articles.from_file("scan.pdf", pdf_with(""))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Первый &amp; абзац.</w:t></w:r></w:p>"
                   '<w:p><w:r><w:t xml:space="preserve">Второй </w:t></w:r><w:r><w:t>абзац.</w:t></w:r></w:p></w:body>'
                   "</w:document>")
    d = articles.from_file("Отчёт.docx", buf.getvalue())
    assert d.title == "Отчёт" and d.text == "Первый & абзац.\n\nВторой абзац."
    assert articles.from_file("n.txt", "Привет, мир".encode("cp1251")).text == "Привет, мир"


def test_x_post_and_article():
    data = {"tweet": {"text": "Новая статья про ИИ", "author": {"name": "Иван", "screen_name": "ivan"},
                      "media": {"photos": [{}]}, "article": {"title": "Будущее агентов", "content": {"blocks": [
                          {"type": "header-two", "text": "Введение"}, {"type": "unstyled", "text": "Агенты меняют работу."},
                          {"type": "atomic", "text": " "}]}}}}
    a = articles.parse_x(data)
    assert a.title == "Будущее агентов" and a.author == "Иван · @ivan" and not a.has_video
    assert a.text == "Новая статья про ИИ\n\nВведение\n\nАгенты меняют работу."
    top = {"tweet": {"text": "t", "author": {"screen_name": "a"}}, "article": {"title": "Сверху", "content": {"blocks": [
        {"text": "Тело"}]}}}                                               # «article» на верхнем уровне — тоже понимаем
    assert articles.parse_x(top).title == "Сверху"
    assert articles.parse_x({"tweet": {"text": "мем", "media": {"videos": [{}]}}}).has_video
    with pytest.raises(articles.ArticleError):
        articles.parse_x({"code": 404, "message": "NOT_FOUND"})


def test_telegram_post_and_urls():
    html = ('<a class="tgme_widget_message_owner_name" href="x"><span dir="auto">Канал Науки</span></a>'
            '<div class="tgme_widget_message_text js-message_text" dir="auto">Первая строка<br/>Вторая <b>жирная</b></div>')
    a = articles.parse_tme(html)
    assert (a.title, a.author, a.text) == ("Первая строка", "Канал Науки", "Первая строка\nВторая жирная")
    text = ("Читай https://habr.com/ru/articles/123/. И www.vc.ru/tech/1, lenta.ru/news/2026/x и t.me/naukatv/55; "
            "а t.me/durov, t.me/+abc и файл.txt — не статьи")
    assert articles.find_urls(text) == ["https://habr.com/ru/articles/123/", "https://www.vc.ru/tech/1",
                                        "https://lenta.ru/news/2026/x", "https://t.me/naukatv/55"]
    with pytest.raises(articles.ArticleError, match="не нашлось текста"):
        articles.to_transcript(".aabcdefghi", articles.Article("x", None, "мало"), "text:web")


async def test_fetch_refuses_internal_addresses():
    """Ссылки на сам сервер и внутреннюю сеть не открываем — ни сразу, ни после переадресации."""
    for url in ("http://localhost:6379/", "http://127.0.0.1/", "http://169.254.169.254/latest/", "http://10.0.0.5/",
                "http://example.com:6379/", "file:///etc/passwd"):
        with pytest.raises(articles.ArticleError):
            await articles.fetch(url)

    def handler(request):
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"location": "http://internal.example/secret"})
        return httpx.Response(200, text="SECRET")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def check(host):
        return host == "public.example"
    with pytest.raises(articles.ArticleError, match="нельзя"):
        await articles.fetch("https://public.example/a", client, check)

    big = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 100)))
    old = articles.MAX_BYTES
    articles.MAX_BYTES = 50
    try:
        with pytest.raises(articles.ArticleError, match="слишком большие"):
            await articles.fetch("https://public.example/big", big, check)
    finally:
        articles.MAX_BYTES = old


# ---------- приём: ссылки, посты, документы ----------

@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def _m(text, **kw):
    m = msg(text, uid=2)
    m.entities = m.caption_entities = m.link_preview_options = None
    m.forward_origin = kw.get("forward_origin")
    m.bot.me = AsyncMock(return_value=MagicMock(username="infobot", first_name="Инфобот"))
    return m


async def test_article_link_starts_summary(sm):
    arq = AsyncMock()
    arq.zcard = AsyncMock(return_value=0)
    m = _m("глянь https://habr.com/ru/articles/123/")
    await handlers.on_text(m, ST, sm, arq)
    vid = platforms.ext_id("article", "https://habr.com/ru/articles/123/")
    job = arq.enqueue_job.await_args
    assert job.args == ("process_youtube",) and job.kwargs["video_id"] == vid
    assert m.answer.await_args.args[0].startswith("⏳ Конспект: статья")
    async with sm() as s:
        assert (await s.get(ExtVideo, vid)).url == "https://habr.com/ru/articles/123/"


async def test_forwarded_post_gets_summary_and_short_text_does_not(sm):
    arq = AsyncMock()
    arq.zcard = AsyncMock(return_value=0)
    body = "Длинный пост про сон и спорт. " * 30 + "\n\nВторой абзац с выводами."
    origin = SimpleNamespace(chat=SimpleNamespace(title="Канал Науки"))
    await handlers.on_text(_m(body, forward_origin=origin), ST, sm, arq)
    vid = arq.enqueue_job.await_args.kwargs["video_id"]
    assert vid.startswith(".m") and len(vid) == 11
    async with sm() as s:
        v = await s.get(Video, vid)
        assert v.transcript_source == "text:post" and len(v.segments) == 2 and v.author == "Канал Науки"
    arq.enqueue_job.reset_mock()
    m = _m("просто привет, как дела?")
    await handlers.on_text(m, ST, sm, arq)
    arq.enqueue_job.assert_not_awaited()
    assert "Не нашёл в сообщении ссылку" in m.answer.await_args.args[0]


async def test_document_file_starts_summary(sm):
    arq = AsyncMock()
    arq.zcard = AsyncMock(return_value=0)
    m = _m(None)
    m.text, m.caption = None, None
    m.voice = m.video_note = m.audio = m.video = None
    m.document = SimpleNamespace(file_id="DOC", file_unique_id="uqd", file_name="Отчёт.pdf",
                                 mime_type="application/pdf", file_size=100_000)
    await files.on_media(m, ST, sm, arq)
    vid = platforms.ext_id("document", "uqd")
    assert vid.startswith(".e") and arq.enqueue_job.await_args.kwargs["video_id"] == vid
    async with sm() as s:
        assert (await s.get(ExtVideo, vid)).url == "tg:DOC"


# ---------- конспект текста ----------

class TextLLM:
    name = "fake"

    def __init__(self):
        self.systems = []

    async def complete_json(self, system, prompt, schema):
        self.systems.append(system)
        assert "<text>" in prompt and "[1]" in prompt
        return copy.deepcopy(SUMMARY)


@pytest.fixture
async def wctx(sm):
    llm = TextLLM()
    yield {"bot": AsyncMock(), "sessionmaker": sm, "settings": ST, "llm": FakeRouter(llm), "_llm": llm,
           "transcripts": MagicMock(), "downloader": MagicMock(), "redis": AsyncMock(get=AsyncMock(return_value=None))}


async def test_article_summary_has_no_timecodes(wctx, monkeypatch):
    url = "https://example.com/sleep"
    vid = platforms.ext_id("article", url)
    async with wctx["sessionmaker"]() as s:
        s.add(ExtVideo(id=vid, platform="article", url=url))
        await repo.create_job(s, 2, vid)
        await s.commit()
    monkeypatch.setattr(articles, "from_url", AsyncMock(return_value=articles.from_html(ARTICLE, url)))
    await tasks.process_youtube(wctx, job_id=1, user_id=2, chat_id=20, video_id=vid, status_message_id=5)
    assert "статью" in wctx["_llm"].systems[0] or "текст" in wctx["_llm"].systems[0]
    rich = wctx["bot"].send_rich_message.await_args
    flat = json.dumps([b.model_dump() for b in rich.kwargs["rich_message"].blocks], ensure_ascii=False, default=str)
    assert "▶" not in flat and "youtu" not in flat and "Конспект текста" in flat and "Читать ли целиком" in flat
    assert url in flat and "Как спать лучше" in flat                          # заголовок — ссылка на статью
    cbs = [b.callback_data for row in rich.kwargs["reply_markup"].inline_keyboard for b in row if b.callback_data]
    assert cbs[:2] == [f"sh:{vid}", f"tr:{vid}"] and not any(c.startswith(("dl:", "dp:", "chx:")) for c in cbs)
    async with wctx["sessionmaker"]() as s:
        v = await s.get(Video, vid)
        assert v.transcript_source == "text:web" and json.loads(v.summary)["kind"] == "text"
        assert (await s.get(ExtVideo, vid)).title == "Как спать лучше"


async def test_x_post_without_video_becomes_text_summary(wctx, monkeypatch):
    link = platforms.extract_links("https://x.com/i/status/2134667121783132490")[0]
    async with wctx["sessionmaker"]() as s:
        await platforms.remember(s, link)
        await s.commit()
    wctx["downloader"].probe = AsyncMock(side_effect=DownloadError("No video could be found in this tweet"))
    started = AsyncMock()
    monkeypatch.setattr(handlers, "_enqueue_summary", started)
    await tasks.card_sizes(wctx, chat_id=20, message_id=77, user_id=2, video_id=link.id, auto=True)
    card = wctx["bot"].edit_message_text.await_args
    assert "Видео в посте нет" in card.args[0]
    assert [b.callback_data for row in card.kwargs["reply_markup"].inline_keyboard for b in row] == [
        f"s:{link.id}", f"tr:{link.id}"]
    assert started.await_args.args[4] == link.id                             # конспект текста — сразу

    post = articles.Article("Будущее агентов", "Иван · @ivan", "Агенты меняют работу. " * 30)
    monkeypatch.setattr(articles, "x_post", AsyncMock(return_value=post))
    t = await reading.transcript(wctx, link.id)
    assert t.source == "text:x" and articles.x_post.await_args.args[0] == "2134667121783132490"
    articles.x_post.return_value = articles.Article("мем", None, "смешно", has_video=True)
    assert await reading.transcript(wctx, link.id) is None                   # видео — значит, по речи


def test_render_text_labels():
    d = {**copy.deepcopy(SUMMARY), "kind": "text"}
    from app.services.youtube import VideoMeta
    meta = VideoMeta(".aabcdefghi", "Статья", "Автор", link="https://example.com/a")
    h = render.summary_html(meta, d)
    assert "Читать ли целиком" in h and "Смотреть" not in h
    assert "Нажмите на идею, чтобы раскрыть подробности." in render.summary_web(".aabcdefghi", d)
    assert "## 🧭 Содержание\n" in render.summary_markdown(meta, d)
    kb_rows = kb.summary_actions(".aabcdefghi", MagicMock(icon="⬇️", label=lambda: "720p"), text=True).inline_keyboard
    assert [b.callback_data for b in kb_rows[0]] == ["sh:.aabcdefghi", "tr:.aabcdefghi"]

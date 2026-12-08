"""Посты со списком видео: карточки с обложкой, строкой «что внутри», кнопками и командами
/sum_<пост>_<номер>, /dl_<пост>_<номер> и /ch_<пост>_<номер> (другие видео канала) — чтобы не листать
длинный пост к кнопкам. В сводке над каждым видео крупно написан канал: по обложке не всегда понятно, чьё оно."""
import html
from datetime import datetime, timezone

from aiogram.types import InlineKeyboardButton as B
from aiogram.types import (
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputRichBlockDivider,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockSectionHeading,
    RichTextBold,
    RichTextItalic,
    RichTextUrl,
)

from app import yt_connect
from app.digest import ago

DIGEST_PAGE = 6
CHANNEL_PAGE = 5
MORE_CHANNELS = "➕ Хотите больше каналов? Пришлите ссылку на канал — добавлю его в сводку."


def more_channels(post) -> str:
    """Подсказка под сводкой: как добавить каналы (и подключить YouTube, если это доступно человеку)."""
    return MORE_CHANNELS + (f" Или {yt_connect.OFFER}." if (post.meta or {}).get("yt_offer") else "")


def item(video_id: str, title: str, channel: str, published: datetime | None = None,
         duration: int | None = None, blurb: str | None = None, channel_id: str | None = None) -> dict:
    return {"id": video_id, "title": title, "channel": channel, "channel_id": channel_id,
            "published": published.isoformat() if published else None,
            "duration": duration, "blurb": blurb}


def channels_line(post) -> str | None:
    """«Каналы: Алиса — 3, Боб — 2, Ева» — кто вышел в этой сводке, по числу видео."""
    if post.kind == "channel" or not post.items:
        return None
    counts: dict[str, int] = {}
    for it in post.items:
        counts[it["channel"]] = counts.get(it["channel"], 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    parts = [f"{name} — {n}" if n > 1 else name for name, n in ranked[:8]]
    more = len(ranked) - 8
    return "Каналы: " + ", ".join(parts) + (f" и ещё {more}" if more > 0 else "")


def cover_url(video_id: str) -> str:
    # mqdefault — 16:9 без чёрных полос и есть у любого видео
    return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


def _dur(sec: int | None) -> str:
    if not sec:
        return ""
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _meta_line(it: dict, show_channel: bool) -> str:
    parts = []
    if show_channel:
        parts.append(it["channel"])
    if it.get("published"):
        parts.append(ago(datetime.fromisoformat(it["published"])))
    if it.get("duration"):
        parts.append("⏱ " + _dur(it["duration"]))
    return " · ".join(parts)


def _p(text):
    return InputRichBlockParagraph(type="paragraph", text=text)


def page_slice(post, page: int) -> tuple[int, int, int]:
    """(start, end, pages) — для сводки листаем внутри поста; страница канала — один пост."""
    if post.kind == "channel":
        return 0, len(post.items), 1
    pages = max(1, (len(post.items) + DIGEST_PAGE - 1) // DIGEST_PAGE)
    page = min(max(page, 0), pages - 1)
    return page * DIGEST_PAGE, min(len(post.items), (page + 1) * DIGEST_PAGE), pages


def header(post, page: int, pages: int) -> tuple[str, str | None]:
    m = post.meta or {}
    if post.kind == "channel":
        title = f"📺 {m.get('channel_title', 'Канал')}"
        sub = f"Видео {m.get('offset', 0) + 1}–{m.get('offset', 0) + len(post.items)}"
        if m.get("followed"):
            sub += " · ✅ вы следите"
        return title, sub
    title = m.get("title") or "📬 Новые видео"
    n_channels = len({it["channel"] for it in post.items})
    sub = f"{len(post.items)} видео" + (f" с {n_channels} каналов" if n_channels > 1 else "") + \
        (f" · стр. {page + 1}/{pages}" if pages > 1 else "")
    return title, sub


def blocks(post, page: int = 0) -> list:
    start, end, pages = page_slice(post, page)
    title, sub = header(post, page, pages)
    b = [InputRichBlockSectionHeading(type="heading", text=title, size=1)]
    if sub:
        b.append(_p(RichTextItalic(type="italic", text=sub)))
    if (line := channels_line(post)) and page == 0:
        b.append(_p(line))
    desc = (post.meta or {}).get("channel_description")
    if post.kind == "channel" and desc and not (post.meta or {}).get("offset"):
        b.append(_p(desc[:300] + ("…" if len(desc) > 300 else "")))
    digest = post.kind != "channel"
    for i in range(start, end):
        it, n = post.items[i], i + 1
        url = f"https://www.youtube.com/watch?v={it['id']}"
        b.append(InputRichBlockDivider(type="divider"))
        if digest:  # чьё видео — первым, крупно: по обложке это не всегда понятно
            when = _meta_line(it, show_channel=False)
            b.append(_p([RichTextBold(type="bold", text=f"📺 {it['channel']}"),
                         *([RichTextItalic(type="italic", text=f" · {when}")] if when else [])]))
        b.append(InputRichBlockPhoto(type="photo", photo=InputMediaPhoto(media=it.get("cover") or cover_url(it["id"]))))
        b.append(InputRichBlockSectionHeading(type="heading", size=3,
                                              text=RichTextUrl(type="url", text=f"{n}. {it['title']}", url=url)))
        if it.get("blurb"):
            b.append(_p(it["blurb"]))
        if not digest and (meta := _meta_line(it, show_channel=False)):
            b.append(_p(RichTextItalic(type="italic", text=meta)))
        cmds = [RichTextBold(type="bold", text="📝 "), f"/sum_{post.id}_{n}", "   ",
                RichTextBold(type="bold", text="⬇️ "), f"/dl_{post.id}_{n}"]
        if digest:
            cmds += ["   ", RichTextBold(type="bold", text="📺 "), f"/ch_{post.id}_{n}"]
        b.append(_p(cmds))
    b.append(InputRichBlockDivider(type="divider"))
    if digest:
        b.append(_p(more_channels(post)))
    b.append(InputRichBlockFooter(type="footer", text=(
        "📝 — конспект, ⬇️ — скачать" + (", 📺 — другие видео канала" if digest else "")
        + ". Нажмите команду под видео или кнопку внизу.")))
    return b


def as_html(post, page: int = 0) -> str:
    """Запасной вид, если rich-сообщение не принято."""
    start, end, pages = page_slice(post, page)
    title, sub = header(post, page, pages)
    out = [f"<b>{html.escape(title)}</b>" + (f" · {html.escape(sub)}" if sub else "")]
    if (line := channels_line(post)) and page == 0:
        out.append(html.escape(line))
    out.append("")
    digest = post.kind != "channel"
    for i in range(start, end):
        it, n = post.items[i], i + 1
        if digest:
            when = _meta_line(it, show_channel=False)
            out.append(f"📺 <b>{html.escape(it['channel'])}</b>" + (f" · <i>{html.escape(when)}</i>" if when else ""))
        out.append(f'<b>{n}.</b> <a href="https://www.youtube.com/watch?v={it["id"]}">{html.escape(it["title"])}</a>')
        if it.get("blurb"):
            out.append(f"     ↳ {html.escape(it['blurb'])}")
        if not digest and (meta := _meta_line(it, show_channel=False)):
            out.append(f"     <i>{html.escape(meta)}</i>")
        out.append(f"     📝 /sum_{post.id}_{n}   ⬇️ /dl_{post.id}_{n}" + (f"   📺 /ch_{post.id}_{n}" if digest else ""))
        out.append("")
    if digest:
        out.append(more_channels(post))
    return "\n".join(out).strip()


def keyboard(post, page: int = 0) -> InlineKeyboardMarkup:
    start, end, pages = page_slice(post, page)
    rows, row = [], []
    for i in range(start, end):
        n, vid = i + 1, post.items[i]["id"]
        row += [B(text=f"📝 {n}", callback_data=f"s:{vid}"), B(text=f"⬇️ {n}", callback_data=f"dl:{vid}:d:d")]
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    m = post.meta or {}
    if post.kind == "channel":
        cid, off = m.get("channel_id"), m.get("offset", 0)
        nav = []
        if off > 0:
            nav.append(B(text="◀️ Новее", callback_data=f"chb:{cid}:{max(0, off - CHANNEL_PAGE)}:{post.id}"))
        if m.get("has_more", True):
            nav.append(B(text=f"Ещё {CHANNEL_PAGE} видео ▶️", callback_data=f"chb:{cid}:{off + CHANNEL_PAGE}:{post.id}"))
        if nav:
            rows.append(nav)
        if not m.get("followed"):
            rows.append([B(text="🔔 Следить за каналом", callback_data=f"fc:{cid}:{post.id}")])
    else:
        if pages > 1:
            rows.append([
                B(text="◀️", callback_data=f"pg:{post.id}:{page - 1}" if page > 0 else "noop"),
                B(text=f"{page + 1}/{pages}", callback_data="noop"),
                B(text="▶️", callback_data=f"pg:{post.id}:{page + 1}" if page < pages - 1 else "noop"),
            ])
        if more := m.get("more"):  # «📺 Ещё видео с ваших каналов» / «Ещё 10 видео ▶️»
            rows.append([B(text=more["text"], callback_data=more["data"])])
        if m.get("yt_offer"):
            rows.append(yt_connect.button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_command(text: str) -> tuple[str, int, int] | None:
    """'/sum_12_3', '/dl_12_3@bot', '/ch_12_3' → ('sum', 12, 3)."""
    import re
    m = re.match(r"^/(sum|dl|ch)_(\d+)_(\d+)(?:@\w+)?\b", text or "")
    return (m.group(1), int(m.group(2)), int(m.group(3))) if m else None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

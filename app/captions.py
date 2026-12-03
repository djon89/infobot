"""Подпись к скачанному видео: ссылка на YouTube сверху, описание, таймкоды, ссылка на бота снизу.

Таймкоды пишутся простым текстом «05:30» — в подписи к видео Telegram сам делает их кликабельными:
нажатие перематывает видео на этот момент. Подпись к медиа в Telegram — не больше 1024 символов,
поэтому описание и список таймкодов подрезаются, чтобы всё влезло.
"""
import html
import re

CAPTION_LIMIT = 1024


def ts(sec: int) -> str:
    sec = max(0, int(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def visible_len(h: str) -> int:
    """Длина подписи так, как её считает Telegram: текст без разметки, в единицах UTF-16 (эмодзи — за два)."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", h)).encode("utf-16-le")) // 2


def short_description(text: str | None, limit: int = 280) -> str:
    """Первые фразы описания с YouTube — без ссылок, хештегов и служебных строк."""
    if not text:
        return ""
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line or "http" in line or line.startswith("#") or re.match(r"^\d{1,2}:\d{2}", line):
            continue
        lines.append(line)
    out = " ".join(lines)
    if len(out) <= limit:
        return out
    cut = out[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return (cut[:end + 1] if end > limit // 2 else cut.rstrip() + "…").strip()


def chapters_for_part(chapters: list, offset: int, duration: int | None) -> list[tuple[int, str]]:
    """Главы, попадающие в часть видео, со временем от начала этой части."""
    out = []
    for start, title in chapters or []:
        start = int(start)
        if start < offset or (duration and start >= offset + duration):
            continue
        out.append((start - offset, str(title)))
    if offset > 0 and (not out or out[0][0] > 0):
        prev = [str(t) for s_, t in chapters or [] if int(s_) < offset]
        if prev:  # часть начинается посреди главы — покажем, какой
            out.insert(0, (0, f"{prev[-1]} (продолжение)"))
    return out


def video_caption(*, title: str, url: str, author: str | None = None, description: str = "",
                  chapters: list | None = None, summary_link: str | None = None, bot_link: str | None = None,
                  bot_name: str = "", promo: str = "", part: int | None = None, parts: int | None = None,
                  tag: str | None = None) -> str:
    """HTML-подпись не длиннее 1024 символов:

    🎬 Название (ссылка на YouTube)
    Канал · часть 2 из 3 · #v012 (номер в библиотеке — нажатие ищет по чату)
    📝 Конспект этого видео (ссылка в бота — сразу откроет конспект)

    Короткое описание

    ⏱ Таймкоды
    00:00 Вступление
    …

    ⬇️ Скачано с помощью бота «…» — что умеет бот (личная ссылка-приглашение)
    """
    a = lambda href, text: f"<a href=\"{html.escape(href, quote=True)}\">{text}</a>"  # noqa: E731
    top = [f"🎬 <b>{a(url, html.escape(title[:200]))}</b>"]
    sub = [f"<i>{html.escape(author[:80])}</i>"] if author else []
    if part and parts:
        sub.append(f"часть {part} из {parts}")
    if tag:
        sub.append(tag)
    if sub:
        top.append(" · ".join(sub))
    if summary_link:
        top.append(f"📝 {a(summary_link, 'Конспект этого видео')}")
    bottom = ""
    if bot_link and bot_name:
        bottom = f"⬇️ Скачано с помощью бота {a(bot_link, html.escape(bot_name[:64]))}"
        if promo:
            bottom += f" — {html.escape(promo[:200])}"

    def build(desc: str, chaps: list) -> str:
        blocks = ["\n".join(top)]
        if desc:
            blocks.append(html.escape(desc))
        if chaps:
            blocks.append("⏱ <b>Таймкоды</b>\n" + "\n".join(f"{ts(s_)} {html.escape(str(t)[:70])}" for s_, t in chaps))
        if bottom:
            blocks.append(bottom)
        return "\n\n".join(blocks)

    chaps = [(int(s_), t) for s_, t in chapters or []]
    desc = (description or "").strip()
    text = build(desc, chaps)
    while visible_len(text) > CAPTION_LIMIT and len(chaps) > 5:   # сначала сокращаем таймкоды…
        chaps = chaps[:-1]
        text = build(desc, chaps)
    while visible_len(text) > CAPTION_LIMIT and len(desc) > 60:   # …потом описание…
        desc = desc[: int(len(desc) * 0.7)].rstrip() + "…"
        text = build(desc, chaps)
    while visible_len(text) > CAPTION_LIMIT and chaps:            # …и в крайнем случае таймкоды целиком
        chaps = chaps[:-1]
        text = build(desc, chaps)
    if visible_len(text) > CAPTION_LIMIT:
        text = build("", [])
    return text


def simple_caption(title: str, url: str) -> str:
    """Запасная подпись, если Telegram не принял полную."""
    return f"🎬 <a href=\"{html.escape(url, quote=True)}\">{html.escape(title[:200])}</a>"


def maker(video_id: str, extra, video, promo: str, username: str, bot_name: str, user_id: int, tag: str | None = None):
    """Подписи к этому видео для этого человека → (make(part, parts, offset, duration), запасная подпись).
    extra — VideoExtra (описание и главы с YouTube), video — Video (конспект); любое из них может быть None.
    Ссылки в подписи — личные: на конспект и на бота с приглашением от user_id."""
    from app import referrals
    from app.services.summarizer import load_summary
    summary = load_summary(video.summary if video else None)
    title = (extra and extra.title) or (video and video.title) or video_id
    author = (extra and extra.author) or (video and video.author) or None
    # описание: суть из конспекта, если он уже есть, иначе начало описания автора
    desc = short_description(summary.get("tldr") if summary else None, 320) or \
        short_description(extra.description if extra else None)
    # таймкоды: главы автора, иначе разделы конспекта
    chapters = list(extra.chapters or []) if extra else []
    if not chapters and summary:
        chapters = [[int(sec.get("start") or 0), sec.get("title") or ""] for sec in summary.get("sections") or []]
    url = f"https://www.youtube.com/watch?v={video_id}"

    def make(part: int | None = None, parts: int | None = None, offset: int | None = 0,
             duration: int | None = None) -> str:
        chaps = chapters
        if parts:  # у части свои таймкоды — от её начала; без данных о частях (старый кэш) — без таймкодов
            chaps = chapters_for_part(chapters, offset, duration) if offset is not None else []
        return video_caption(
            title=title, url=url + (f"&t={offset}s" if parts and offset else ""), author=author, description=desc,
            chapters=chaps, summary_link=referrals.summary_link(username, video_id, user_id) if username else None,
            bot_link=referrals.ref_link(username, user_id) if username else None, bot_name=bot_name,
            promo=promo, part=part, parts=parts, tag=tag)

    return make, simple_caption(title, url)

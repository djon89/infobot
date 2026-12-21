"""Рендер структурного конспекта:
- rich-блоки Telegram (заголовки, таблицы, цитаты, таймкоды-ссылки) — основной вид;
- HTML — запасной вид, если rich-сообщение не принято;
- Markdown — файл для сохранения.
"""
import html

from aiogram.types import (
    InputRichBlockBlockQuotation,
    InputRichBlockDetails,
    InputRichBlockDivider,
    InputRichBlockFooter,
    InputRichBlockList,
    InputRichBlockListItem,
    InputMediaPhoto,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockPullQuotation,
    InputRichBlockSectionHeading,
    InputRichBlockTable,
    RichBlockTableCell,
    RichTextBold,
    RichTextHashtag,
    RichTextItalic,
    RichTextUrl,
)

from app.services import video_types
from app.services.youtube import VideoMeta


def ts(sec: int | None) -> str:
    if sec is None:
        return ""
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def ts_url(video_id: str, sec: int) -> str | None:
    """Ссылка на момент видео — только у YouTube; у других площадок и файлов таймкод остаётся текстом."""
    return None if video_id.startswith(".") else f"https://youtu.be/{video_id}?t={sec}"


def _link(text: str, url: str | None):
    """Текст-ссылка для rich-блоков; без адреса — просто текст."""
    return RichTextUrl(type="url", text=text, url=url) if url else text


# ---------------- rich-блоки ----------------

def _p(*parts):
    return InputRichBlockParagraph(type="paragraph", text=list(parts) if len(parts) > 1 else parts[0])


def _h(text: str, size: int):
    return InputRichBlockSectionHeading(type="heading", text=text, size=size)


def _tail(vid: str, sec: int | None):
    """Таймкод в конце пункта: сначала смысл, потом ссылка на момент в видео."""
    return ["  ", _link(f"▶ {ts(sec)}", ts_url(vid, sec))] if sec is not None else []


def _list(items):
    """items: список RichText (строка или список частей)."""
    return InputRichBlockList(type="list", items=[
        InputRichBlockListItem(blocks=[InputRichBlockParagraph(type="paragraph", text=it)]) for it in items])


def _points(vid: str, pts) -> InputRichBlockList:
    return _list([[p["text"], *_tail(vid, p.get("t"))] for p in pts])


def _txt(d: dict) -> bool:
    """Конспект текста (статья, пост, документ), а не видео: без таймкодов, «читать», а не «смотреть»."""
    return d.get("kind") == "text"


def _words(d: dict) -> dict:
    t = _txt(d)
    return {"contents": "🧭 Содержание по порядку" if t else "🧭 Содержание видео по порядку",
            "advice": "Читать ли целиком: " if t else "Смотреть ли целиком: ",
            "advice_short": "Читать ли: " if t else "Смотреть ли: ",
            "foot": "Нажмите на идею, чтобы раскрыть подробности." if t
            else "Нажмите на идею, чтобы раскрыть подробности; ▶ — открыть видео на этом месте."}


def idea_title(title: str) -> str:
    """Заголовок идеи с точкой в конце: «Точка спокойствия исчезла.» — дальше суть отдельным предложением."""
    title = title.strip()
    return title if title.endswith((".", "!", "?", "…", ":")) else title + "."


def _details(summary, blocks, is_open: bool = False):
    return InputRichBlockDetails(type="details", summary=summary, blocks=blocks, is_open=is_open)


def _table(tbl: dict) -> InputRichBlockTable:
    cols = len(tbl["columns"])
    head = [RichBlockTableCell(text=RichTextBold(type="bold", text=c), is_header=True, align="left", valign="top")
            for c in tbl["columns"]]
    rows = [[RichBlockTableCell(text=str(r[i]) if i < len(r) else "", align="left", valign="top")
             for i in range(cols)] for r in tbl["rows"]]
    return InputRichBlockTable(type="table", cells=[head, *rows], is_bordered=True, is_striped=True,
                               caption=tbl.get("caption") or None)


def _header_blocks(meta: VideoMeta, d: dict, title_prefix: str = ""):
    by = [_link(meta.title, meta.url)]
    if meta.author:
        by += [" · ", meta.author]
    return [_h(title_prefix + d["headline"], 1), _p(RichTextItalic(type="italic", text=by))]


def tag_block(tag: str):
    """«🔖 #v012» — номер видео в библиотеке; нажатие ищет по чату всё по этому видео."""
    return InputRichBlockParagraph(type="paragraph", text=[
        "🔖 ", RichTextHashtag(type="hashtag", text=tag, hashtag=tag.lstrip("#"))])


def is_tag_block(b) -> bool:
    t = getattr(b, "text", None)
    return isinstance(t, list) and any(isinstance(x, RichTextHashtag) for x in t)


def type_blocks(d: dict, with_note: bool = True) -> list:
    """«🎙 Интервью · Иван Жао — гость, основатель Notion» и фраза о том, на чём сосредоточен конспект."""
    label, people, note = video_types.badge(d)
    out = []
    if label or people:
        line = [RichTextBold(type="bold", text=label or "👥")]
        if people:
            line += [" · ", people]
        out.append(_p(line))
    if note and with_note:
        out.append(_p(RichTextItalic(type="italic", text=note)))
    return out


def type_html(d: dict, with_note: bool = True) -> list[str]:
    label, people, note = video_types.badge(d)
    out = []
    if label or people:
        out.append(f"<b>{_e(label or '👥')}</b>" + (f" · {_e(people)}" if people else ""))
    if note and with_note:
        out.append(f"<i>{_e(note)}</i>")
    return out


def cover_block(url: str):
    return InputRichBlockPhoto(type="photo", photo=InputMediaPhoto(media=url))


def summary_blocks(meta: VideoMeta, d: dict, transcript_note: str = "", cover_url: str | None = None,
                   tag: str | None = None) -> list:
    vid = meta.video_id
    b = ([cover_block(cover_url)] if cover_url else []) + _header_blocks(meta, d) + ([tag_block(tag)] if tag else [])
    b += type_blocks(d)
    b.append(InputRichBlockBlockQuotation(type="blockquote", blocks=[_p(d["tldr"])]))

    # Ключевые идеи: суть видна сразу, пояснение и доводы — под раскрывающимся пунктом
    b.append(_h("💡 Ключевые идеи", 2))
    for i, idea in enumerate(d["ideas"], 1):
        # всё раскрывающееся — одним списком: сначала пояснение, затем доводы из видео
        items = [[idea["details"], *_tail(vid, idea.get("t"))]]
        items += [[p["text"], *_tail(vid, p.get("t"))] for p in idea.get("evidence") or []]
        b.append(_details([RichTextBold(type="bold", text=f"{i}. {idea_title(idea['title'])}"), " ", idea["essence"]],
                          [_list(items)]))

    if d.get("table"):
        b += [_h("📊 " + (d["table"].get("caption") or "Сводная таблица"), 2), _table(d["table"])]
    if d.get("takeaways"):
        b += [_h("✅ Что применить", 2), _list(d["takeaways"])]

    if d.get("quotes"):
        qb = []
        for q in d["quotes"]:
            credit = _link(f"▶ {ts(q['t'])}", ts_url(vid, q["t"])) if q.get("t") is not None else None
            qb.append(InputRichBlockPullQuotation(type="pullquote", text=f"«{q['text']}»", credit=credit))
        b.append(_details(RichTextBold(type="bold", text=f"💬 Цитаты ({len(d['quotes'])})"), qb))
    if d.get("critique"):
        b.append(_details(RichTextBold(type="bold", text="⚠️ Критический взгляд"), [_list(d["critique"])]))
    if d.get("sections"):
        b.append(_details(RichTextBold(type="bold", text=_words(d)["contents"]), [_list([
            [RichTextBold(type="bold", text=s["title"]), " — ", s["summary"], *_tail(vid, s["start"])]
            for s in d["sections"]])]))

    b += [_h("🎯 Вывод", 2), _p(d["conclusion"])]
    if d.get("watch_advice"):
        b.append(_p([RichTextBold(type="bold", text=_words(d)["advice"]), d["watch_advice"]]))
    b.append(InputRichBlockDivider(type="divider"))
    head = "Конспект текста" if _txt(d) else f"Конспект по тексту видео{transcript_note}"
    b.append(InputRichBlockFooter(type="footer", text=f"{head}. {_words(d)['foot']}"))
    return b


def short_blocks(meta: VideoMeta, d: dict, cover_url: str | None = None) -> list:
    sh = d["short"]
    b = ([cover_block(cover_url)] if cover_url else []) + _header_blocks(meta, d, "⚡ ") + type_blocks(d, with_note=False)
    b.append(InputRichBlockBlockQuotation(type="blockquote", blocks=[_p(sh["lead"])]))
    b.append(_list([[RichTextBold(type="bold", text=pt["title"]), " — ", pt["text"]] for pt in sh["points"]]))
    b += [_h("🎯 Итог", 3), _p(sh["bottom_line"])]
    if d.get("watch_advice"):
        b.append(_p([RichTextItalic(type="italic", text=_words(d)["advice_short"]), d["watch_advice"]]))
    b.append(InputRichBlockFooter(type="footer", text="Это короткая версия. Полный конспект с подробностями — в сообщении выше."))
    return b


def deep_blocks(meta: VideoMeta, d: dict, sec: dict, idx: int, deep: dict) -> list:
    vid = meta.video_id
    b = [_h(f"🔍 Часть {idx + 1}. {sec['title']}", 1),
         _p(RichTextItalic(type="italic", text=[_link(meta.title, meta.url),
                                                f" · {ts(sec['start'])}–{ts(sec['end'])}"])),
         InputRichBlockBlockQuotation(type="blockquote", blocks=[_p(deep["intro"])])]
    for blk in deep["blocks"]:
        b.append(_h(blk["title"], 2))
        paras = list(blk.get("paragraphs") or [])
        if paras:
            b += [_p(p) for p in paras[:-1]]
            b.append(_p([paras[-1], *_tail(vid, blk.get("t"))]))
        if blk.get("points"):
            b.append(_list(blk["points"]))
    if deep.get("terms"):
        b += [_h("📖 Термины", 2),
              _list([[RichTextBold(type="bold", text=t["term"]), " — ", t["meaning"]] for t in deep["terms"]])]
    b += [_h("🎯 Итог части", 2), _p(deep["bottom_line"])]
    return b


# ---------------- HTML (запасной вид) ----------------

def _e(t: str) -> str:
    return html.escape(t, quote=False)


def _a(text: str, url: str | None) -> str:
    """HTML-ссылка; без адреса — просто текст (у других площадок и файлов)."""
    return f'<a href="{url}">{text}</a>' if url else text


def _hl(vid: str, sec: int | None) -> str:
    return _a(f"▶ {ts(sec)}", ts_url(vid, sec)) + "  " if sec is not None else ""


def _tl(vid: str, sec: int | None) -> str:
    """Таймкод в конце строки."""
    return "  " + _a(f"▶ {ts(sec)}", ts_url(vid, sec)) if sec is not None else ""


def summary_html(meta: VideoMeta, d: dict, tag: str | None = None) -> str:
    vid = meta.video_id
    out = [f"<b>📝 {_e(d['headline'])}</b>", f"<i>{_a(_e(meta.title), meta.url)}</i>"
           + (f" · 🔖 {tag}" if tag else ""), *type_html(d), "",
           f"<blockquote>{_e(d['tldr'])}</blockquote>", "", "<b>💡 Ключевые идеи</b>"]
    for i, idea in enumerate(d["ideas"], 1):
        out += ["", f"<b>{i}. {_e(idea_title(idea['title']))}</b> {_e(idea['essence'])}"]
        inner = [f"• {_e(idea['details'])}{_tl(vid, idea.get('t'))}"]
        inner += [f"• {_e(p['text'])}{_tl(vid, p.get('t'))}" for p in idea.get("evidence") or []]
        out.append("<blockquote expandable>" + "\n".join(inner) + "</blockquote>")
    if d.get("table"):
        t = d["table"]
        out += ["", f"<b>📊 {_e(t.get('caption') or 'Таблица')}</b>"]
        out += [f"• {_e(' | '.join(map(str, r)))}" for r in [t["columns"], *t["rows"]]]
    if d.get("takeaways"):
        out += ["", "<b>✅ Что применить</b>"] + [f"• {_e(x)}" for x in d["takeaways"]]
    if d.get("critique"):
        out += ["", "<b>⚠️ Критический взгляд</b>",
                "<blockquote expandable>" + "\n".join(f"• {_e(x)}" for x in d["critique"]) + "</blockquote>"]
    out += ["", "<b>🎯 Вывод</b>", _e(d["conclusion"])]
    if d.get("watch_advice"):
        out += ["", f"<b>{_words(d)['advice'].strip()}</b> {_e(d['watch_advice'])}"]
    return "\n".join(out)


def short_html(meta: VideoMeta, d: dict) -> str:
    sh = d["short"]
    out = [f"<b>⚡ {_e(d['headline'])}</b>", f"<i>{_a(_e(meta.title), meta.url)}</i>",
           *type_html(d, with_note=False), "", f"<blockquote>{_e(sh['lead'])}</blockquote>", ""]
    out += [f"• <b>{_e(pt['title'])}</b> — {_e(pt['text'])}" for pt in sh["points"]]
    out += ["", f"<b>🎯 Итог:</b> {_e(sh['bottom_line'])}"]
    if d.get("watch_advice"):
        out += ["", f"<i>{_words(d)['advice_short'].strip()}</i> {_e(d['watch_advice'])}"]
    return "\n".join(out)


def deep_html(meta: VideoMeta, sec: dict, idx: int, deep: dict) -> str:
    vid = meta.video_id
    out = [f"<b>🔍 Часть {idx + 1}. {_e(sec['title'])}</b>", f"<i>{_e(meta.title)}</i>", "", _e(deep["intro"])]
    for blk in deep["blocks"]:
        out += ["", f"<b>{_e(blk['title'])}</b>"]
        paras = [_e(p) for p in blk.get("paragraphs") or []]
        if paras:
            paras[-1] += _tl(vid, blk.get("t"))
        out += paras
        out += [f"• {_e(x)}" for x in blk.get("points") or []]
    if deep.get("terms"):
        out += ["", "<b>📖 Термины</b>"] + [f"• <b>{_e(t['term'])}</b> — {_e(t['meaning'])}" for t in deep["terms"]]
    out += ["", f"<b>🎯 Итог:</b> {_e(deep['bottom_line'])}"]
    return "\n".join(out)


# ---------------- HTML для приложения (тот же порядок и вид, что в чате) ----------------

def _wt(vid: str, sec: int | None) -> str:
    if sec is None:
        return ""
    url = ts_url(vid, sec)
    return f' <a class="t" href="{url}">▶ {ts(sec)}</a>' if url else f' <span class="t">▶ {ts(sec)}</span>'


def _wlist(items: list[str]) -> str:
    return "<ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul>"


def _wdetails(summary: str, body: str, is_open: bool = False) -> str:
    return f"<details{' open' if is_open else ''}><summary>{summary}</summary>{body}</details>"


def _wtype(d: dict, with_note: bool = True) -> str:
    label, people, note = video_types.badge(d)
    out = ""
    if label or people:
        out += f'<p class="kind"><b>{_e(label or "👥")}</b>' + (f" · {_e(people)}" if people else "") + "</p>"
    if note and with_note:
        out += f'<p class="note">{_e(note)}</p>'
    return out


def summary_web(vid: str, d: dict) -> str:
    """Конспект для приложения: как rich-сообщение в чате — суть, идеи раскрываются по нажатию, ▶ — момент в видео."""
    out = [f"<h2>{_e(d['headline'])}</h2>", _wtype(d), f"<blockquote>{_e(d['tldr'])}</blockquote>",
           "<h3>💡 Ключевые идеи</h3>"]
    for i, idea in enumerate(d["ideas"], 1):
        items = [_e(idea["details"]) + _wt(vid, idea.get("t"))]
        items += [_e(p["text"]) + _wt(vid, p.get("t")) for p in idea.get("evidence") or []]
        out.append(_wdetails(f"<b>{i}. {_e(idea_title(idea['title']))}</b> {_e(idea['essence'])}", _wlist(items)))
    if d.get("table"):
        t = d["table"]
        head = "".join(f"<th>{_e(str(c))}</th>" for c in t["columns"])
        rows = "".join("<tr>" + "".join(f"<td>{_e(str(c))}</td>" for c in r) + "</tr>" for r in t["rows"])
        out.append(f"<h3>📊 {_e(t.get('caption') or 'Сводная таблица')}</h3>"
                   f'<div class="tbl"><table><tr>{head}</tr>{rows}</table></div>')
    if d.get("takeaways"):
        out.append("<h3>✅ Что применить</h3>" + _wlist([_e(x) for x in d["takeaways"]]))
    if d.get("quotes"):
        qs = "".join(f'<blockquote class="pull">«{_e(q["text"])}»{_wt(vid, q.get("t"))}</blockquote>'
                     for q in d["quotes"])
        out.append(_wdetails(f"<b>💬 Цитаты ({len(d['quotes'])})</b>", qs))
    if d.get("critique"):
        out.append(_wdetails("<b>⚠️ Критический взгляд</b>", _wlist([_e(x) for x in d["critique"]])))
    if d.get("sections"):
        out.append(_wdetails(f"<b>{_words(d)['contents']}</b>", _wlist([
            f"<b>{_e(x['title'])}</b> — {_e(x['summary'])}{_wt(vid, x.get('start'))}" for x in d["sections"]])))
    out.append(f"<h3>🎯 Вывод</h3><p>{_e(d['conclusion'])}</p>")
    if d.get("watch_advice"):
        out.append(f"<p><b>{_words(d)['advice'].strip()}</b> {_e(d['watch_advice'])}</p>")
    out.append(f'<p class="foot">{_words(d)["foot"]}</p>')
    return "".join(out)


def short_web(vid: str, d: dict) -> str | None:
    """Короткая версия (кнопка «⚡ Коротко» в чате)."""
    sh = d.get("short")
    if not sh or not sh.get("points"):
        return None
    out = [f"<h2>⚡ {_e(d['headline'])}</h2>", _wtype(d, with_note=False),
           f"<blockquote>{_e(sh['lead'])}</blockquote>",
           _wlist([f"<b>{_e(p['title'])}</b> — {_e(p['text'])}" for p in sh["points"]]),
           f"<h3>🎯 Итог</h3><p>{_e(sh['bottom_line'])}</p>"]
    if d.get("watch_advice"):
        out.append(f"<p><i>{_words(d)['advice_short'].strip()}</i> {_e(d['watch_advice'])}</p>")
    return "".join(out)


# ---------------- Markdown (файл) ----------------

def summary_markdown(meta: VideoMeta, d: dict) -> str:
    vid = meta.video_id

    def tl(sec):
        if sec is None:
            return ""
        return f" [▶ {ts(sec)}]({ts_url(vid, sec)})" if ts_url(vid, sec) else f" ▶ {ts(sec)}"
    label, people, note = video_types.badge(d)
    kind = [f"**{label or '👥'}**" + (f" · {people}" if people else "")] if label or people else []
    out = [f"# {d['headline']}", "", (f"*[{meta.title}]({meta.url})" if meta.url else f"*{meta.title}")
           + (f" · {meta.author}*" if meta.author else "*"),
           *kind, *([f"*{note}*"] if note else []), "", f"> {d['tldr']}", "", "## ⚡ Коротко", "", d["short"]["lead"], ""]
    out += [f"- **{pt['title']}** — {pt['text']}" for pt in d["short"]["points"]]
    out += ["", f"**Итог:** {d['short']['bottom_line']}"]
    out += ["", "## 💡 Ключевые идеи"]
    for i, idea in enumerate(d["ideas"], 1):
        out += ["", f"### {i}. {idea['title']}", "", f"**{idea['essence']}**", "",
                f"- {idea['details']}{tl(idea.get('t'))}"]
        out += [f"- {p['text']}{tl(p.get('t'))}" for p in idea.get("evidence") or []]
    if d.get("table"):
        t = d["table"]
        out += ["", f"## 📊 {t.get('caption') or 'Таблица'}", "", "| " + " | ".join(t["columns"]) + " |",
                "|" + "---|" * len(t["columns"])]
        out += ["| " + " | ".join(map(str, r)) + " |" for r in t["rows"]]
    if d.get("quotes"):
        out += ["", "## 💬 Цитаты", ""] + [f"> «{q['text']}»{tl(q.get('t'))}\n" for q in d["quotes"]]
    for title, key in (("✅ Что применить", "takeaways"), ("⚠️ Критический взгляд", "critique")):
        if d.get(key):
            out += ["", f"## {title}", ""] + [f"- {x}" for x in d[key]]
    if d.get("sections"):
        out += ["", "## 🧭 Содержание" + ("" if _txt(d) else " видео"), ""]
        out += [f"- **{s_['title']}** — {s_['summary']}{tl(s_['start'])}" for s_ in d["sections"]]
    out += ["", "## 🎯 Вывод", "", d["conclusion"]]
    if d.get("watch_advice"):
        out += ["", f"**{_words(d)['advice'].strip()}** {d['watch_advice']}"]
    return "\n".join(out) + "\n"

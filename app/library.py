"""Библиотека — история видео пользователя: конспекты 📝, расшифровки 📄, скачивания ⬇️.

У каждого видео в библиотеке свой номер-хештег, например #v012. Он стоит в подписях к конспекту, расшифровке
и скачанному видео; нажатие на хештег в Telegram сразу ищет по чату — и находит всё по этому видео.
Номер — порядковый у этого человека: 1-е его видео — #v001, 12-е — #v012.

Что человек делал с видео, хранится отметками (LibraryMark). Видео без единой отметки (например, скачивание
не получилось) в списке не показывается.
"""
import html
import re

from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import exists, func, select

from app.db.models import BotMeta, LibraryItem, LibraryMark, Video, VideoExtra, utcnow

PAGE = 6
KINDS = ("summary", "transcript", "download")
ICONS = {"summary": "📝", "transcript": "📄", "download": "⬇️"}
WORDS = {"summary": "конспект", "transcript": "текст", "download": "скачано"}
FILTERS = {"a": None, "s": "summary", "t": "transcript", "d": "download"}
KEYCAPS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


# ---------- записи ----------

async def by_video(s, user_id: int, video_id: str) -> LibraryItem | None:
    return (await s.execute(select(LibraryItem).where(LibraryItem.user_id == user_id,
                                                      LibraryItem.video_id == video_id))).scalar_one_or_none()


async def ensure(s, user_id: int, video_id: str) -> LibraryItem:
    """Запись в библиотеке (без подъёма наверх) — чтобы у видео появился номер-хештег."""
    it = await by_video(s, user_id, video_id)
    if it is None:
        it = LibraryItem(user_id=user_id, video_id=video_id)
        s.add(it)
        await s.flush()
    return it


async def add(s, user_id: int, video_id: str) -> LibraryItem:
    it = await ensure(s, user_id, video_id)
    it.added_at = utcnow()  # снова работали с видео — поднимаем наверх
    await s.flush()
    return it


async def mark(s, user_id: int, video_id: str, kind: str, detail: str | None = None) -> LibraryItem:
    """Отметить, что с видео сделано (конспект, расшифровка, скачивание), и поднять его наверх."""
    it = await add(s, user_id, video_id)
    m = await s.get(LibraryMark, (user_id, video_id, kind))
    if m is None:
        s.add(LibraryMark(user_id=user_id, video_id=video_id, kind=kind, detail=detail))
    else:
        m.detail, m.created_at = detail or m.detail, utcnow()
    await s.flush()
    return it


async def has(s, user_id: int, video_id: str, kind: str) -> bool:
    return await s.get(LibraryMark, (user_id, video_id, kind)) is not None


async def marks_for(s, user_id: int, video_ids) -> dict[str, dict[str, str | None]]:
    ids = list(video_ids)
    if not ids:
        return {}
    out: dict[str, dict[str, str | None]] = {}
    rows = await s.execute(select(LibraryMark).where(LibraryMark.user_id == user_id, LibraryMark.video_id.in_(ids)))
    for m in rows.scalars():
        out.setdefault(m.video_id, {})[m.kind] = m.detail
    return out


async def get(s, user_id: int, item_id: int) -> LibraryItem | None:
    it = await s.get(LibraryItem, item_id)
    return it if it and it.user_id == user_id else None


# ---------- номер-хештег ----------

def tag(n: int) -> str:
    """#v012 — три цифры с нулями впереди, чтобы поиск по #v12 не находил заодно #v120."""
    return f"#v{n:03d}"


async def _numbers(s, user_id: int) -> dict[int, int]:
    ids = (await s.execute(select(LibraryItem.id).where(LibraryItem.user_id == user_id)
                           .order_by(LibraryItem.id))).scalars().all()
    return {item_id: i for i, item_id in enumerate(ids, 1)}


async def number(s, user_id: int, item: LibraryItem) -> int:
    return (await s.execute(select(func.count()).select_from(LibraryItem).where(
        LibraryItem.user_id == user_id, LibraryItem.id <= item.id))).scalar_one()


async def tag_for(s, user_id: int, video_id: str, create: bool = True) -> str | None:
    """Хештег видео у этого человека; create=False — только если видео уже есть в библиотеке."""
    it = await (ensure(s, user_id, video_id) if create else by_video(s, user_id, video_id))
    return tag(await number(s, user_id, it)) if it else None


# ---------- описание ----------

def _first_sentence(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[:end + 1] if end > limit // 2 else cut.rsplit(" ", 1)[0] + "…"


def blurb(video: Video | None, extra: VideoExtra | None, limit: int = 120) -> str:
    """Короткое описание: суть из конспекта, а если его нет — начало описания автора на YouTube."""
    from app.captions import short_description
    from app.services.summarizer import load_summary
    d = load_summary(video.summary if video else None)
    if d and d.get("tldr"):
        return _first_sentence(d["tldr"], limit)
    return _first_sentence(short_description(extra.description if extra else None, limit * 2), limit)


def done_line(marks: dict[str, str | None]) -> str:
    """«📝 конспект · 📄 текст · ⬇️ 720p»"""
    parts = []
    for k in KINDS:
        if k in marks:
            parts.append(f"{ICONS[k]} {marks[k] if k == 'download' and marks[k] else WORDS[k]}")
    return " · ".join(parts)


# ---------- список ----------

async def page(s, user_id: int, flt: str = "a", page_no: int = 0, query: str | None = None, size: int = PAGE):
    """Страница библиотеки. Возвращает (строки, счётчики по фильтрам, номер страницы, всего страниц);
    строка — (запись, видео, описание автора или None, отметки, номер-хештег)."""
    kind = FILTERS.get(flt)
    any_mark = exists().where(LibraryMark.user_id == LibraryItem.user_id, LibraryMark.video_id == LibraryItem.video_id)
    base = (select(LibraryItem, Video, VideoExtra).join(Video, Video.id == LibraryItem.video_id)
            .outerjoin(VideoExtra, VideoExtra.video_id == LibraryItem.video_id)
            .where(LibraryItem.user_id == user_id, any_mark))
    counts = {"a": (await s.execute(select(func.count()).select_from(LibraryItem)
                                    .where(LibraryItem.user_id == user_id, any_mark))).scalar_one()}
    for f, k in FILTERS.items():
        if k:
            counts[f] = (await s.execute(select(func.count()).select_from(LibraryMark).where(
                LibraryMark.user_id == user_id, LibraryMark.kind == k))).scalar_one()
    if kind:
        base = base.where(exists().where(LibraryMark.user_id == LibraryItem.user_id,
                                         LibraryMark.video_id == LibraryItem.video_id, LibraryMark.kind == kind))
    base = base.order_by(LibraryItem.added_at.desc(), LibraryItem.id.desc())
    if query:  # поиск по названию и каналу — в Python: так одинаково работает с русскими буквами в любой базе
        q = query.casefold()
        found = [r for r in (await s.execute(base)).all()
                 if q in (r[1].title or "").casefold() or q in (r[1].author or "").casefold()]
        rows, pages, page_no = found[:size * 2], 1, 0
    else:
        n = counts[flt] if flt in counts else counts["a"]
        pages = max(1, (n + size - 1) // size)
        page_no = min(max(page_no, 0), pages - 1)
        rows = (await s.execute(base.offset(page_no * size).limit(size))).all()
    nums = await _numbers(s, user_id)
    marks = await marks_for(s, user_id, [it.video_id for it, _, _ in rows])
    out = [(it, v, ex, marks.get(it.video_id, {}), tag(nums.get(it.id, 0))) for it, v, ex in rows]
    return out, counts, page_no, pages


def render(rows, counts: dict, flt: str, page_no: int, pages: int, query: str | None = None):
    if counts["a"] == 0:
        return ("📚 <b>Библиотека пока пуста</b>\n\nЗдесь будет история ваших видео: конспекты, тексты видео "
                "и скачанные ролики — с описанием и номером, по которому их легко найти в чате.\n\n"
                "Пришлите ссылку на YouTube-видео."), None
    if query:
        head = f"🔍 <b>Поиск «{html.escape(query)}»</b> — найдено: {len(rows)}"
    else:
        head = f"📚 <b>Библиотека</b> · {counts['a']} видео"
        if flt != "a":
            head += f" · {ICONS[FILTERS[flt]]} {WORDS[FILTERS[flt]]}"
        if pages > 1:
            head += f" · стр. {page_no + 1}/{pages}"
    lines = [head]
    if not rows:
        lines += ["", "Ничего не нашлось." if query else "Здесь пока пусто."]
    for i, (it, v, ex, mk, tg) in enumerate(rows):
        num = KEYCAPS[i] if i < len(KEYCAPS) else f"{i + 1}."
        lines += ["", f"{num} <b>{html.escape(_first_sentence(v.title, 90))}</b>"]
        meta = [html.escape(_first_sentence(v.author, 40))] if v.author else []
        meta += [f"{it.added_at:%d.%m}", tg]
        lines.append(" · ".join(meta))
        if done := done_line(mk):
            lines.append(done)
        if b := blurb(v, ex):
            lines.append(f"<i>{html.escape(b)}</i>")
    lines += ["", "<i>Нажмите #номер — Telegram найдёт в чате всё по этому видео. Кнопка с цифрой — карточка видео. "
              "Поиск по названию: /library слово</i>"]

    kb_rows, row = [], []
    for i, (it, *_rest) in enumerate(rows):
        row.append(B(text=KEYCAPS[i] if i < len(KEYCAPS) else str(i + 1), callback_data=f"lo:{it.id}"))
        if len(row) == 6:
            kb_rows.append(row)
            row = []
    if row:
        kb_rows.append(row)
    if not query:
        def fbtn(f: str, label: str) -> B:
            return B(text=("• " if f == flt else "") + f"{label} {counts.get(f, 0)}", callback_data=f"lib:{f}:0")
        kb_rows.append([fbtn("a", "Все"), fbtn("s", "📝"), fbtn("t", "📄"), fbtn("d", "⬇️")])
        if pages > 1:
            kb_rows.append([B(text="◀️", callback_data=f"lib:{flt}:{page_no - 1}" if page_no > 0 else "noop"),
                            B(text=f"{page_no + 1}/{pages}", callback_data="noop"),
                            B(text="▶️", callback_data=f"lib:{flt}:{page_no + 1}" if page_no < pages - 1 else "noop")])
    else:
        kb_rows.append([B(text="📚 Вся библиотека", callback_data="lib:a:0")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


# ---------- карточка видео ----------

def card_text(video_id: str, title: str, author: str | None, description: str, marks: dict, tg: str | None) -> str:
    """Карточка видео: что это за видео и что с ним уже сделано. Под ней — кнопки действий."""
    url = f"https://www.youtube.com/watch?v={video_id}"
    lines = [f"🎬 <b><a href=\"{url}\">{html.escape(title)}</a></b>"]
    meta = ([f"<i>{html.escape(author)}</i>"] if author else []) + ([tg] if tg else [])
    if meta:
        lines.append(" · ".join(meta))
    if description:
        lines += ["", html.escape(description)]
    if marks:
        lines += ["", "Уже есть: " + done_line(marks)]
        lines += ["", "Что ещё сделать с видео?"]
    else:
        lines += ["", "<b>Что сделать с видео?</b>"]
    return "\n".join(lines)


# ---------- разовый перенос старых записей ----------

BACKFILL_KEY = "migr:library_marks"


async def backfill_marks(s) -> int:
    """До версии 1.13 в библиотеку попадали только конспекты, а отметок не было. Один раз проставляем
    им отметку «конспект», чтобы старые записи не пропали из списка."""
    if await s.get(BotMeta, BACKFILL_KEY):
        return 0
    rows = (await s.execute(select(LibraryItem.user_id, LibraryItem.video_id).join(
        Video, Video.id == LibraryItem.video_id).where(Video.summary.is_not(None)))).all()
    n = 0
    for user_id, video_id in rows:
        if not await s.get(LibraryMark, (user_id, video_id, "summary")):
            s.add(LibraryMark(user_id=user_id, video_id=video_id, kind="summary"))
            n += 1
    s.add(BotMeta(key=BACKFILL_KEY, value=str(n)))
    await s.flush()
    return n

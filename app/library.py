"""Библиотека конспектов: список, отметка «прочитано», открытие готового конспекта."""
import html

from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import func, select

from app.db.models import LibraryItem, Video, utcnow

PAGE = 8


async def add(s, user_id: int, video_id: str) -> LibraryItem:
    it = (await s.execute(select(LibraryItem).where(LibraryItem.user_id == user_id,
                                                    LibraryItem.video_id == video_id))).scalar_one_or_none()
    if it is None:
        it = LibraryItem(user_id=user_id, video_id=video_id)
        s.add(it)
    else:
        it.added_at = utcnow()  # снова запросили — поднимаем наверх
    await s.flush()
    return it


async def get(s, user_id: int, item_id: int) -> LibraryItem | None:
    it = await s.get(LibraryItem, item_id)
    return it if it and it.user_id == user_id else None


async def by_video(s, user_id: int, video_id: str) -> LibraryItem | None:
    return (await s.execute(select(LibraryItem).where(LibraryItem.user_id == user_id,
                                                      LibraryItem.video_id == video_id))).scalar_one_or_none()


async def set_read(s, user_id: int, video_id: str, read: bool) -> LibraryItem:
    it = await by_video(s, user_id, video_id) or await add(s, user_id, video_id)
    it.read_at = utcnow() if read else None
    return it


async def page(s, user_id: int, unread_only: bool, page_no: int):
    base = select(LibraryItem, Video).join(Video, Video.id == LibraryItem.video_id).where(LibraryItem.user_id == user_id)
    total = (await s.execute(select(func.count()).select_from(LibraryItem).where(LibraryItem.user_id == user_id))).scalar_one()
    unread = (await s.execute(select(func.count()).select_from(LibraryItem).where(
        LibraryItem.user_id == user_id, LibraryItem.read_at.is_(None)))).scalar_one()
    if unread_only:
        base = base.where(LibraryItem.read_at.is_(None))
    n = unread if unread_only else total
    pages = max(1, (n + PAGE - 1) // PAGE)
    page_no = min(max(page_no, 0), pages - 1)
    rows = (await s.execute(base.order_by(LibraryItem.added_at.desc()).offset(page_no * PAGE).limit(PAGE))).all()
    return rows, total, unread, page_no, pages


def render(rows, total: int, unread: int, unread_only: bool, page_no: int, pages: int):
    f = "u" if unread_only else "a"
    if total == 0:
        return ("📚 <b>Библиотека пуста</b>\n\nЗдесь будут все конспекты, которые вы получали. "
                "Пришлите ссылку на YouTube-видео."), None
    head = f"📚 <b>Библиотека конспектов</b> · непрочитанных {unread} из {total}"
    if pages > 1:
        head += f" · стр. {page_no + 1}/{pages}"
    lines = [head, ""]
    if not rows:
        lines.append("🎉 Всё прочитано! Нажмите «📚 Все», чтобы увидеть прочитанные.")
    kb_rows, row = [], []
    for i, (it, v) in enumerate(rows, start=page_no * PAGE + 1):
        mark = "✅" if it.read_at else "🔵"
        lines.append(f"{mark} <b>{i}. {html.escape(v.title)}</b>")
        lines.append(f"      {html.escape(v.author or '')}{' · ' if v.author else ''}{it.added_at:%d.%m}  📖 /o_{it.id}")
        row += [B(text=f"📖 {i}", callback_data=f"lo:{it.id}"),
                B(text=("↩️" if it.read_at else "✅") + f" {i}", callback_data=f"lr:{it.id}:{f}:{page_no}")]
        if len(row) == 4:
            kb_rows.append(row)
            row = []
    if row:
        kb_rows.append(row)
    lines += ["", "📖 — открыть конспект, ✅ — отметить прочитанным, ↩️ — вернуть в непрочитанные."]
    kb_rows.append([B(text=("• " if unread_only else "") + f"🔵 Непрочитанные ({unread})", callback_data="lib:u:0"),
                    B(text=("• " if not unread_only else "") + f"📚 Все ({total})", callback_data="lib:a:0")])
    if pages > 1:
        kb_rows.append([B(text="◀️", callback_data=f"lib:{f}:{page_no - 1}" if page_no > 0 else "noop"),
                        B(text=f"{page_no + 1}/{pages}", callback_data="noop"),
                        B(text="▶️", callback_data=f"lib:{f}:{page_no + 1}" if page_no < pages - 1 else "noop")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)

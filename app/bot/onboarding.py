"""Первое знакомство: /start (с меткой источника из ссылки), пример конспекта, /help."""
from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup, Message

from app import limits, plans, runtime, texts
from app.changelog import VERSION
from app.config import Settings
from app.db import repo
from app.db.models import UserProfile, Video
from app.services.summarizer import load_summary

from .handlers import HELP, _open_summary

router = Router()


async def _demo_ready(s, rt) -> bool:
    if not rt.demo_video_id:
        return False
    v = await s.get(Video, rt.demo_video_id)
    return bool(v and load_summary(v.summary))


def clean_source(raw: str | None) -> str | None:
    """Метка источника из ссылки t.me/бот?start=метка: латиница, цифры, _ и -, до 64 символов."""
    import re
    raw = (raw or "").strip()
    return raw[:64] if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw) else None


@router.message(CommandStart())
async def start(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    uid = m.from_user.id
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        prof = await s.get(UserProfile, uid)
        if prof is None:  # метку источника запоминаем только при первом знакомстве
            prof = UserProfile(user_id=uid, source=clean_source(command.args), tips=[])
            s.add(prof)
        is_new = prof.first_summary_at is None  # пока нет ни одного своего конспекта — показываем знакомство
        rt = await runtime.load(s, settings)
        demo = await _demo_ready(s, rt)
        u = await limits.usage(s, settings, uid, rt)
        sub = await plans.active_subscription(s, uid)
        await s.commit()
    if is_new:
        row = ([B(text="👀 Показать пример", callback_data="demo")] if demo else []) + \
              [B(text="⭐ Тарифы и лимиты", callback_data="prem")]
        await m.answer(texts.welcome(rt, demo), reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))
    else:
        await m.answer(texts.WELCOME_BACK.format(status=texts.plan_status(u, sub, settings.default_tz)))


@router.callback_query(F.data == "demo")
async def demo_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        ready = await _demo_ready(s, rt)
    if not ready:
        await c.answer("Пример пока не готов — пришлите ссылку на своё видео.", show_alert=True)
        return
    await c.answer("Открываю пример…")
    await _open_summary(c.bot, c.message.chat.id, c.from_user, settings, sessionmaker, rt.demo_video_id)
    await c.message.answer(texts.DEMO_INTRO)


@router.message(Command("help"))
async def help_(m: Message, settings: Settings):
    extra = "\n/admin — панель владельца" if m.from_user.id in settings.owner_ids else ""
    await m.answer(HELP + extra + f"\n\nВерсия бота: {VERSION}")

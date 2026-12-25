"""Первое знакомство: /start (с меткой источника или приглашением из ссылки), пример конспекта, /help.

Ссылки вида t.me/бот?start=…:
- <код> из 10 букв и цифр (раньше ref_<код>) — приглашение от друга: другу подарок, пригласившему бонус,
  когда друг начнёт пользоваться ботом;
- sum_<видео>_<код> — друг поделился конспектом: сразу показываем его (или делаем, если ещё нет);
- c_<код> — рекламная ссылка канала или блогера (/link new): новичку — подарки по её условиям;
- любая другая метка — источник (реклама, пост), виден в /stats.
"""
from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup, Message
from arq.connections import ArqRedis

from app import campaigns, library, limits, plans, referrals, runtime, texts
from app.bot import keyboards as kb, marketing
from app.changelog import VERSION
from app.config import Settings
from app.db import repo
from app.db.models import User, UserProfile, Video
from app.services.summarizer import load_summary

from .handlers import HELP, Origin, _enqueue_summary, _open_summary

router = Router()
clean_source = referrals.clean_source  # раньше жила здесь — оставлена для совместимости


async def _demo_ready(s, rt) -> bool:
    if not rt.demo_video_id:
        return False
    v = await s.get(Video, rt.demo_video_id)
    return bool(v and load_summary(v.summary))


@router.message(CommandStart())
async def start(m: Message, command: CommandObject, settings: Settings, sessionmaker, arq: ArqRedis | None = None):
    uid = m.from_user.id
    source, inviter, shared = referrals.parse_start(command.args)
    if source == marketing.START_ARG:      # ссылка для будущего маркетолога, а не источник рекламы
        source = None
    async with sessionmaker() as s:
        known = await s.get(User, uid) is not None  # уже пользовался ботом — приглашением не считается
        await repo.upsert_user(s, m.from_user)
        rt = await runtime.load(s, settings)
        prof = await s.get(UserProfile, uid)
        gift = False
        if source == "ref" and not await s.get(User, inviter):  # нет такого пользователя — это просто метка
            source, inviter = referrals.clean_source(command.args), None
        if known and campaigns.code_from_source(source):
            source = None  # рекламная ссылка считает только новых людей — старый пользователь не «пришёл от блогера»
        if prof is None:  # метку источника запоминаем только при первом знакомстве
            prof = UserProfile(user_id=uid, source=source, tips=[])
            s.add(prof)
            await s.flush()
            if not known and inviter:
                gift = await referrals.on_new_user(s, settings, rt, uid, inviter, source or "ref")
            elif not known and (code := campaigns.code_from_source(source)):
                prof.source = campaigns.source_for(code)  # регистр в ссылке не важен
                c = await campaigns.get(s, code)
                if c and (g := await campaigns.on_new_user(s, rt, c, uid)):
                    gift = texts.campaign_gift(rt, g, settings.default_tz)
        is_new = prof.first_summary_at is None  # пока нет ни одного своего конспекта — показываем знакомство
        demo = await _demo_ready(s, rt)
        shared_ready = False
        if shared:
            v = await s.get(Video, shared)
            shared_ready = bool(v and load_summary(v.summary))
            if shared_ready:
                await library.mark(s, uid, shared, "summary")  # конспект, которым поделились, — сразу в /library
        u = await limits.usage(s, settings, uid, rt)
        sub = await plans.active_subscription(s, uid)
        await s.commit()
    if shared and shared_ready:  # пришёл за конспектом — сначала он, знакомство потом
        await _open_summary(m.bot, m.chat.id, m.from_user, settings, sessionmaker, shared, redis=arq)
        if is_new:
            await m.answer(texts.welcome_shared(rt, gift))
        return
    if is_new:
        row = ([B(text="👀 Показать пример", callback_data="demo")] if demo and not shared else []) + \
              [B(text="⭐ Тарифы и лимиты", callback_data="prem")]
        await m.answer("👇 Основные разделы — в меню под полем ввода. Скрыть его или открыть снова — кнопкой "
                       "справа от строки ввода.", reply_markup=kb.main_menu(settings.webapp_url))
        await m.answer(texts.welcome(rt, demo and not shared, gift),
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[row]))
    elif not shared:
        await m.answer(texts.WELCOME_BACK.format(status=texts.plan_status(u, sub, settings.default_tz)),
                       reply_markup=kb.main_menu(settings.webapp_url))
    if shared and arq is not None:  # конспекта этого видео ещё нет — делаем (по обычному лимиту)
        await _enqueue_summary(Origin.from_msg(m), settings, sessionmaker, arq, shared)
    await marketing.greet(m, settings, sessionmaker)   # назначен маркетологом, но бота запустил только сейчас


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
    username, _ = await referrals.bot_identity(m.bot)
    await m.answer(HELP.format(bot=username or "имя_бота") + extra + f"\n\nВерсия бота: {VERSION}",
                   reply_markup=kb.main_menu(settings.webapp_url))

"""/invite — «Приведи друга»: личная ссылка, сколько друзей пришло, бонусы и кнопка «Поделиться»."""
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup, Message

from app import limits, referrals, runtime
from app.config import Settings
from app.db import repo

router = Router()


async def _invite_view(bot, user, settings: Settings, sessionmaker):
    username, _ = await referrals.bot_identity(bot)
    async with sessionmaker() as s:
        await repo.upsert_user(s, user)
        rt = await runtime.load(s, settings)
        invited, active = await referrals.stats(s, user.id)
        bonus_s = await limits.bonus_left(s, user.id, "summary")
        bonus_d = await limits.bonus_left(s, user.id, "download")
        await s.commit()
    if not username:
        return "Не получилось собрать ссылку — попробуйте через минуту.", None
    link = referrals.ref_link(username, user.id)
    text = referrals.invite_message(rt, link, invited, active, bonus_s, bonus_d)
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        B(text="📤 Отправить другу", url=referrals.share_url(link, referrals.share_text_bot(rt)))]])
    return text, markup


@router.message(Command("invite"))
async def invite_cmd(m: Message, settings: Settings, sessionmaker):
    text, markup = await _invite_view(m.bot, m.from_user, settings, sessionmaker)
    await m.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data == "inv")
async def invite_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    text, markup = await _invite_view(c.bot, c.from_user, settings, sessionmaker)
    await c.answer()
    await c.message.answer(text, reply_markup=markup, disable_web_page_preview=True)

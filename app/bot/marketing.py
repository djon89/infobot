"""Рекламные ссылки и роль маркетолога.

/marketing — панель с кнопками: новая ссылка (название → подарок кнопками ➖ ➕ → готово), мои ссылки, инструкция.
/links — что дали ссылки; /link new … — то же одной командой.
/marketer — владелец назначает и снимает маркетолога (из контактов, по @нику или ID). Маркетолог получает
инструкцию (если ещё не запускал бота — сразу после «Старт»), владелец — её копию.

Маркетолог видит и меняет только свои ссылки, подарки — в пределах campaigns.marketer_caps; о каждой его новой
ссылке бот пишет владельцу. Остальных команд владельца у него нет.
Мастер почти без состояния: название — в тексте сообщения, условия — в самих кнопках («5.5.14.7»), поэтому
обновление бота его не сбивает; в памяти — только ожидание названия.
"""
import html
import logging

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, CopyTextButton, InlineKeyboardButton as B, InlineKeyboardMarkup,
                           KeyboardButton, KeyboardButtonRequestUsers, Message, ReplyKeyboardMarkup)

from app import campaigns, referrals, runtime, texts
from app.bot import keyboards as kb
from app.bot.commands import marketer_menu
from app.config import Settings
from app.db.models import Campaign, CampaignAuthor, User

log = logging.getLogger(__name__)
router = Router(name="marketing")

PAGE = 5
PICK_REQUEST = 77              # номер запроса «выбрать человека» (KeyboardButtonRequestUsers)
START_ARG = "marketing"        # t.me/бот?start=marketing — для маркетолога, который ещё не запускал бота
NAME_MARK = "📍 "              # строка с названием в сообщении мастера
START = (0, 0, 14, 0)          # конспекты, скачивания, срок бонусов, дни Премиума
STEPS = {0: (0, 1, 2, 3, 5, 7, 10, 15, 20, 30, 50, 100), 1: (0, 1, 2, 3, 5, 7, 10, 15, 20, 30, 50, 100),
         2: (3, 5, 7, 10, 14, 21, 30, 60, 90), 3: (0, 1, 3, 5, 7, 10, 14, 21, 30, 60, 90)}


class NewLink(StatesGroup):
    name = State()             # ждём название; в данных — условия (vals), если ссылка делается по образцу


# ---------- права ----------

def _owner(settings: Settings, user_id: int) -> bool:
    return user_id in settings.owner_ids


async def _allowed(s, settings: Settings, user_id: int) -> bool:
    return _owner(settings, user_id) or await runtime.is_marketer(s, user_id)


def _caps(rt, owner: bool) -> campaigns.Caps:
    return campaigns.Caps() if owner else campaigns.marketer_caps(rt)


async def _campaign(s, settings: Settings, user_id: int, cid: int) -> Campaign | None:
    """Ссылка, которую этот человек вправе смотреть и менять."""
    c = await s.get(Campaign, cid)
    if c and (_owner(settings, user_id) or (await runtime.is_marketer(s, user_id)
                                            and await campaigns.is_author(s, cid, user_id))):
        return c
    return None


# ---------- как показываем ссылку ----------

def _conditions(summaries: int, downloads: int, bonus_days: int | None, premium_days: int, rt) -> str:
    parts = []
    if gift := texts.amounts(summaries, downloads):
        parts.append(f"🎁 {gift} на {texts.n_days(bonus_days or rt.bonus_days)}")
    if premium_days:
        parts.append(f"⭐ Премиум {texts.n_days(premium_days)}")
    return " · ".join(parts) or "без подарков — обычный бесплатный тариф"


def _has_gift(c: Campaign) -> bool:
    return bool(c.summaries or c.downloads or c.premium_days)


async def _link_block(s, c: Campaign, rt, username: str, owner: bool) -> str:
    """Ссылка, условия и воронка. Владельцу — ещё сумма оплат и кто из маркетологов её сделал."""
    f = await campaigns.funnel(s, c)
    url = campaigns.link(username, c.code) if username else campaigns.source_for(c.code)
    paid = f"оплатили {f.paid}" + (f" ({f.stars} ⭐)" if f.stars and owner else "")
    lines = [f"{'✅' if c.active else '⏸'} <b>{html.escape(c.name)}</b> — <code>{html.escape(url)}</code>",
             _conditions(c.summaries, c.downloads, c.bonus_days, c.premium_days, rt)
             + ("" if c.active else " (выключено)"),
             f"👥 пришли {f.joined} → пользуются {f.active} → {paid}"]
    if f.bonus_granted:
        lines[-1] += f" · бонусов потрачено {f.bonus_spent} из {f.bonus_granted}"
    if owner and (a := await s.get(CampaignAuthor, c.id)) and await runtime.is_marketer(s, a.user_id):
        lines.append(f"👤 {_who(a.user_id, await s.get(User, a.user_id))}")
    return "\n".join(lines)


def _card_kb(c: Campaign, username: str) -> InlineKeyboardMarkup:
    rows = [[B(text="📋 Скопировать ссылку", copy_text=CopyTextButton(text=campaigns.link(username, c.code)))]] \
        if username else []
    rows += [[B(text="👁 Как увидит новичок", callback_data=f"mk:see:{c.id}")],
             [B(text="🔁 Такая же для другого места", callback_data=f"mk:same:{c.id}")]]
    if _has_gift(c):
        rows.append([B(text="⏸ Выключить подарки", callback_data=f"mk:off:{c.id}") if c.active
                     else B(text="▶️ Включить подарки", callback_data=f"mk:on:{c.id}")])
    rows.append([B(text="📊 Все ссылки", callback_data="mk:list:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


PANEL_KB = InlineKeyboardMarkup(inline_keyboard=[
    [B(text="➕ Новая ссылка", callback_data="mk:new")],
    [B(text="📊 Что дали ссылки", callback_data="mk:stat"), B(text="📘 Инструкция", callback_data="mk:guide")]])


async def _list(s, settings: Settings, user_id: int, username: str, page: int = 0):
    """(текст, кнопки) — ссылки с воронкой, по PAGE на странице; маркетологу — только его."""
    rt = await runtime.load(s, settings)
    owner = _owner(settings, user_id)
    links = await campaigns.all_(s, None if owner else user_id)
    if not links:
        return ("🔗 <b>Рекламные ссылки</b>\n\nПока ни одной. Нажмите «Новая ссылка» — это займёт минуту.",
                InlineKeyboardMarkup(inline_keyboard=[[B(text="➕ Новая ссылка", callback_data="mk:new")]]))
    pages = (len(links) - 1) // PAGE + 1
    page = min(max(page, 0), pages - 1)
    shown = links[page * PAGE:(page + 1) * PAGE]
    blocks = [f"{i}. " + await _link_block(s, c, rt, username, owner) for i, c in enumerate(shown, page * PAGE + 1)]
    rows = [[B(text=str(i), callback_data=f"mk:c:{c.id}") for i, c in enumerate(shown, page * PAGE + 1)]]
    if pages > 1:
        rows.append([B(text="◀️", callback_data=f"mk:list:{(page - 1) % pages}"),
                     B(text=f"{page + 1} из {pages}", callback_data="mk:noop"),
                     B(text="▶️", callback_data=f"mk:list:{(page + 1) % pages}")])
    rows.append([B(text="➕ Новая ссылка", callback_data="mk:new")])
    return ("🔗 <b>Рекламные ссылки</b>\n\n" + "\n\n".join(blocks)
            + "\n\n<i>Кнопка с номером — открыть ссылку: скопировать, проверить, выключить подарки.</i>",
            InlineKeyboardMarkup(inline_keyboard=rows))


# ---------- мастер новой ссылки ----------

ASK_NAME = ("➕ <b>Новая ссылка</b>\n\nГде вы её разместите? Напишите коротко: «Канал Ивана» или «VK реклама, январь». "
            "По этому названию вы узнаете её в статистике.\n\n"
            "<i>Есть UTM-метки? Пришлите их вместо названия: utm_source=vk&amp;utm_campaign=ny</i>")
CANCEL = [B(text="✖️ Отмена", callback_data="mk:x")]


def _pack(v) -> str:
    return ".".join(map(str, v))


def _unpack(raw: str) -> tuple[int, int, int, int] | None:
    parts = raw.split(".")
    if len(parts) != 4 or not all(x.isdigit() for x in parts) or int(parts[2]) < 1:
        return None
    return tuple(map(int, parts))


def _limit(caps: campaigns.Caps, i: int) -> int:
    return (caps.summaries, caps.downloads, caps.bonus_days, caps.premium_days)[i]


def _step(v: tuple, i: int, up: bool, caps: campaigns.Caps) -> tuple:
    """Соседнее значение ступеньки i; на краю — то же самое."""
    allowed = [x for x in STEPS[i] if x <= _limit(caps, i)]
    near = [x for x in allowed if (x > v[i] if up else x < v[i])]
    new = (min(near) if up else max(near)) if near else v[i]
    return v[:i] + (new,) + v[i + 1:]


def _editor(name: str, v: tuple, caps: campaigns.Caps, rt) -> tuple[str, InlineKeyboardMarkup]:
    def row(i: int, label: str) -> list[B]:
        return [B(text="➖", callback_data=f"mk:e:{_pack(_step(v, i, False, caps))}"),
                B(text=label, callback_data="mk:noop"),
                B(text="➕", callback_data=f"mk:e:{_pack(_step(v, i, True, caps))}")]

    def preset(text: str, p: tuple) -> B:
        p = tuple(min(x, _limit(caps, i)) for i, x in enumerate(p))
        same = p == v or (p[3] == v[3] and not any(p[:2] + v[:2]))      # без бонусов их срок не важен
        return B(text=("• " if same else "") + text, callback_data=f"mk:e:{_pack(p)}")
    rows = [[preset("Только считать", (0, 0, 14, 0)), preset("🎁 5 + 5", (5, 5, 14, 0)),
             preset("⭐ 7 дней", (0, 0, 14, 7))],
            row(0, f"📝 Конспекты: {v[0]}"), row(1, f"⬇️ Скачивания: {v[1]}")]
    if v[0] or v[1]:
        rows.append(row(2, f"🗓 Действуют: {texts.n_days(v[2])}"))
    rows += [row(3, f"⭐ Премиум: {texts.n_days(v[3]) if v[3] else 'нет'}"),
             [B(text="✅ Создать ссылку", callback_data=f"mk:ok:{_pack(v)}")], CANCEL]
    text = (f"➕ <b>Новая ссылка</b>\n{NAME_MARK}{html.escape(name)}\n\n"
            f"<b>Подарок новичку сверх бесплатного тарифа:</b>\n{_conditions(*v, rt)}\n\n"
            "Выберите готовый вариант или настройте кнопками ➖ ➕, затем нажмите «Создать ссылку».")
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _name_in(text: str | None) -> str | None:
    """Название из сообщения мастера (строка «📍 …»)."""
    return next((ln[len(NAME_MARK):].strip() for ln in (text or "").splitlines() if ln.startswith(NAME_MARK)), None)


@router.message(NewLink.name, F.text)
async def name_given(m: Message, state: FSMContext, settings: Settings, sessionmaker):
    text = m.text.strip()
    utm = campaigns.utm_name(text)
    # передумал и пользуется ботом дальше: команда, кнопка меню или ссылка на видео — это не название
    if text.startswith("/") or text in kb.MENU_TEXTS or (not utm and "://" in text):
        await state.clear()
        raise SkipHandler
    vals = tuple((await state.get_data()).get("vals") or START)
    await state.clear()
    name = " ".join((utm or text).split())[:64]
    async with sessionmaker() as s:
        if not await _allowed(s, settings, m.from_user.id):
            raise SkipHandler
        rt = await runtime.load(s, settings)
    body, markup = _editor(name, vals, _caps(rt, _owner(settings, m.from_user.id)), rt)
    await m.answer(body, reply_markup=markup)


async def _edit(c: CallbackQuery, text: str, markup=None) -> None:
    if not hasattr(c.message, "edit_text"):      # очень старое сообщение Telegram менять не даёт
        await c.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        return
    try:
        await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest:
        pass       # то же самое сообщение (нажали выбранный вариант) или его удалили


@router.callback_query(F.data.startswith("mk:"))
async def panel_cb(c: CallbackQuery, state: FSMContext, settings: Settings, sessionmaker):
    _, action, arg = (c.data + ":").split(":")[:3]
    uid, owner = c.from_user.id, _owner(settings, c.from_user.id)
    username, _ = await referrals.bot_identity(c.bot)
    async with sessionmaker() as s:
        if not await _allowed(s, settings, uid):
            await c.answer("Это доступно только маркетологу.", show_alert=True)
            return
        rt = await runtime.load(s, settings)
        caps = _caps(rt, owner)
        if action == "new":
            await state.set_state(NewLink.name)
            await state.set_data({})
            await c.answer()
            await c.message.answer(ASK_NAME, reply_markup=InlineKeyboardMarkup(inline_keyboard=[CANCEL]))
        elif action == "x":
            await state.clear()
            await c.answer("Отменено")
            await _edit(c, "✖️ Отменено. Ссылки и акции — /marketing")
        elif action == "guide":
            await c.answer()
            await c.message.answer(await _guide(c.bot, rt), disable_web_page_preview=True)
        elif action == "stat":       # из панели или инструкции — новым сообщением, чтобы их не затереть
            await c.answer()
            body, markup = await _list(s, settings, uid, username)
            await c.message.answer(body, reply_markup=markup, disable_web_page_preview=True)
        elif action == "list":
            await c.answer()
            await _edit(c, *await _list(s, settings, uid, username, int(arg) if arg.isdigit() else 0))
        elif action in ("e", "ok"):
            name, v = _name_in(getattr(c.message, "text", None)), _unpack(arg)
            if not name or not v:
                await c.answer("Это сообщение устарело — начните заново: /marketing", show_alert=True)
                return
            if action == "e":
                await c.answer()
                await _edit(c, *_editor(name, v, caps, rt))
                return
            await _create(c, s, settings, rt, caps, username, name, v)
        elif action in ("c", "on", "off", "same", "see"):
            link = await _campaign(s, settings, uid, int(arg)) if arg.isdigit() else None
            if link is None:
                await c.answer("Такой ссылки нет.", show_alert=True)
                return
            if action == "same":
                await state.set_state(NewLink.name)
                await state.set_data({"vals": [link.summaries, link.downloads, link.bonus_days or rt.bonus_days,
                                               link.premium_days]})
                await c.answer()
                await c.message.answer(f"{ASK_NAME}\n\n🔁 Подарок будет как у «{html.escape(link.name)}» — "
                                       "его можно поменять на следующем шаге.",
                                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[CANCEL]))
                return
            if action == "see":
                await c.answer()
                await c.message.answer("👁 <b>Так бот встретит нового человека по этой ссылке</b> — вам подарок "
                                       "не начисляется, это просто пример:")
                gift = texts.campaign_gift(rt, campaigns.preview(link, rt), settings.default_tz) \
                    if link.active and _has_gift(link) else False
                await c.message.answer(texts.welcome(rt, bool(rt.demo_video_id), gift))
                return
            if action in ("on", "off"):
                link.active = action == "on"
                await s.commit()
            await c.answer({"on": "Подарки включены", "off": "Подарки выключены"}.get(action))
            await _edit(c, await _link_block(s, link, rt, username, owner), _card_kb(link, username))
        else:
            await c.answer()


async def _create(c: CallbackQuery, s, settings: Settings, rt, caps, username: str, name: str, v: tuple) -> None:
    params = dict(summaries=v[0], downloads=v[1], bonus_days=v[2] if v[0] or v[1] else None, premium_days=v[3])
    try:
        caps.check(params)
    except ValueError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    link = await campaigns.create(s, await campaigns.free_code(s, name), name, author=c.from_user.id, **params)
    await s.commit()
    await c.answer("Готово!")
    block = await _link_block(s, link, rt, username, False)
    await _edit(c, f"✅ <b>Ссылка готова</b> — скопируйте её в рекламу.\n\n{block}", _card_kb(link, username))
    await _tell_owners(c.bot, settings, c.from_user, link, block, username)


async def _tell_owners(bot, settings: Settings, who, link: Campaign, block: str, username: str) -> None:
    """Владелец видит каждую ссылку маркетолога и может сразу выключить подарки."""
    if _owner(settings, who.id):
        return
    for uid in settings.owner_ids:
        try:
            await bot.send_message(uid, f"📣 Новая рекламная ссылка от маркетолога {_who(who.id, who)}:\n\n{block}",
                                   reply_markup=_card_kb(link, username), disable_web_page_preview=True)
        except TelegramAPIError:
            pass


# ---------- команды ----------

@router.message(Command("marketing"))
async def marketing_cmd(m: Message, state: FSMContext, settings: Settings, sessionmaker):
    async with sessionmaker() as s:
        if not await _allowed(s, settings, m.from_user.id):
            return
    await state.clear()
    await greet(m, settings, sessionmaker)
    await m.answer("📣 <b>Реклама и акции</b>\n\nСделайте отдельную ссылку для каждого места, где рекламируете бота, — "
                   "и увидите, сколько людей пришло, сколько пользуется и сколько заплатило. Новичкам по ссылке можно "
                   "дать подарок: конспекты, скачивания или пробный Премиум.", reply_markup=PANEL_KB)


@router.message(Command("links"))
async def links_cmd(m: Message, settings: Settings, sessionmaker):
    username, _ = await referrals.bot_identity(m.bot)
    async with sessionmaker() as s:
        if not await _allowed(s, settings, m.from_user.id):
            return
        text, markup = await _list(s, settings, m.from_user.id, username)
    await m.answer(text, reply_markup=markup, disable_web_page_preview=True)


LINK_HELP = (
    "Проще всего — кнопками: /marketing\n\n"
    "Одной командой: <code>/link new код s=5 d=5 days=14 premium=7 Название</code>\n"
    "• <code>s</code> — бонусных конспектов, <code>d</code> — скачиваний (сверх бесплатного лимита);\n"
    "• <code>days</code> — сколько дней живут бонусы (не указано — как обычно в боте);\n"
    "• <code>premium</code> — дней Премиума в подарок;\n"
    "• без подарков — просто <code>/link new код Название</code>: ссылка покажет, сколько пришло и заплатило.\n"
    "Подарок получают только новые пользователи, один раз.\n"
    "Выключить подарки: <code>/link off код</code> · включить: <code>/link on код</code>"
)


@router.message(Command("link"))
async def link_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    action, _, rest = (command.args or "").strip().partition(" ")
    uid, owner = m.from_user.id, _owner(settings, m.from_user.id)
    username, _ = await referrals.bot_identity(m.bot)
    async with sessionmaker() as s:
        if not await _allowed(s, settings, uid):
            return
        rt = await runtime.load(s, settings)
        if action == "new":
            try:
                params = campaigns.parse_new(rest)
                _caps(rt, owner).check(params)
                c = await campaigns.create(s, author=uid, **params)
            except ValueError as e:
                await m.answer(f"❌ {e}\n\n{LINK_HELP}")
                return
            await s.commit()
            block = await _link_block(s, c, rt, username, False)
            await m.answer("✅ Ссылка создана. Отправьте её блогеру — статистика будет в /links.\n\n" + block,
                           reply_markup=_card_kb(c, username), disable_web_page_preview=True)
            await _tell_owners(m.bot, settings, m.from_user, c, block, username)
            return
        found = await campaigns.get(s, rest.strip() if action in ("on", "off") else action) if action else None
        c = await _campaign(s, settings, uid, found.id) if found else None
        if c:
            head = ""
            if action in ("on", "off"):
                c.active = action == "on"
                await s.commit()
                head = "▶️ Подарки по ссылке включены.\n\n" if c.active else \
                    "⏸ Подарки выключены — люди по ссылке приходят, но без подарков.\n\n"
            await m.answer(head + await _link_block(s, c, rt, username, owner), reply_markup=_card_kb(c, username),
                           disable_web_page_preview=True)
            return
    await m.answer(("❌ Не нашёл такую ссылку. Все ссылки — /links\n\n" if action else "") + LINK_HELP)


# ---------- роль: назначить, снять, прислать инструкцию ----------

async def _guide(bot, rt) -> str:
    _, name = await referrals.bot_identity(bot)
    return texts.marketer_guide(name, rt, campaigns.marketer_caps(rt))


async def _send_guide(bot, sessionmaker, rt, user_id: int) -> bool:
    """Инструкция и команды в меню. False — человек ещё не запускал бота: пришлём, когда нажмёт «Старт»."""
    try:
        await bot.send_message(user_id, await _guide(bot, rt), reply_markup=PANEL_KB, disable_web_page_preview=True)
    except TelegramAPIError as e:
        log.info("marketer guide to %s not delivered: %s", user_id, e)
        return False
    await marketer_menu(bot, user_id, True)
    async with sessionmaker() as s:
        await runtime.set_marketer(s, user_id, True, runtime.GUIDE_SENT)
        await s.commit()
    return True


async def greet(m: Message, settings: Settings, sessionmaker) -> None:
    """Маркетолог впервые запустил бота после назначения — отдать инструкцию и сказать об этом владельцу."""
    uid = m.from_user.id
    async with sessionmaker() as s:
        if await runtime.marketer_guide(s, uid) != runtime.GUIDE_PENDING:
            return
        rt = await runtime.load(s, settings)
    if await _send_guide(m.bot, sessionmaker, rt, uid):
        for owner in settings.owner_ids:
            try:
                await m.bot.send_message(owner, f"📣 Маркетолог {_who(uid, m.from_user)} запустил бота и получил инструкцию.")
            except TelegramAPIError:
                pass


def _who(uid: int, u=None) -> str:
    """@ник или имя, и ID — для сообщений владельцу. u — кто угодно с username и first_name."""
    name = f"@{u.username}" if u and u.username else html.escape(getattr(u, "first_name", None) or "")
    return f"{name} (<code>{uid}</code>)" if name else f"<code>{uid}</code>"


async def _appoint(m: Message, settings: Settings, sessionmaker, user_id: int, who: str) -> None:
    if user_id in settings.owner_ids:
        await m.answer("Это владелец — ему и так доступно всё: /marketing", reply_markup=kb.main_menu(settings.webapp_url))
        return
    async with sessionmaker() as s:
        new = await runtime.marketer_guide(s, user_id) is None
        await runtime.set_marketer(s, user_id, True, runtime.GUIDE_PENDING)
        rt = await runtime.load(s, settings)
        await s.commit()
    sent = await _send_guide(m.bot, sessionmaker, rt, user_id)
    text = f"✅ <b>{'Назначен маркетолог' if new else 'Уже маркетолог'}:</b> {who}\n\n"
    if sent:
        text += "Инструкция отправлена — копия ниже."
    else:
        username, _ = await referrals.bot_identity(m.bot)
        text += ("⚠️ Этот человек ещё не запускал бота, а Telegram не даёт боту писать первым. Перешлите ссылку:\n"
                 f"https://t.me/{username}?start={START_ARG}\n"
                 "После кнопки «Старт» инструкция придёт сама. Её копия — ниже.")
    text += ("\n\n<b>Что доступно маркетологу:</b> /marketing и /links — только свои ссылки. Настройки, пользователи и деньги "
             "не видны.\n<b>Что увидите вы:</b> о каждой новой ссылке придёт сообщение с кнопкой «Выключить подарки».\n"
             "<b>Пределы подарков</b> меняются так: <code>/set marketer_premium_days 30</code>, "
             "<code>/set marketer_summaries 50</code>, <code>/set marketer_downloads 100</code>.\n"
             f"<b>Снять:</b> <code>/marketer off {user_id}</code> — ссылки продолжат работать.")
    await m.answer(text, reply_markup=kb.main_menu(settings.webapp_url), disable_web_page_preview=True)
    await m.answer("📘 <b>Копия инструкции маркетолога</b>\n\n" + await _guide(m.bot, rt), disable_web_page_preview=True)


@router.message(Command("marketer"))
async def marketer_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    """/marketer — список и выбор из контактов; /marketer @ник или ID — назначить; /marketer off ID — снять."""
    if not _owner(settings, m.from_user.id):
        return
    from app.bot.admin import _ids, _resolve_user
    tokens = _ids(command.args or "")
    off = bool(tokens) and tokens[0].lower() in ("off", "-", "remove")
    token = tokens[1 if off else 0] if len(tokens) > off else None
    async with sessionmaker() as s:
        if token is None:
            rows = [f"• {_who(uid, await s.get(User, uid))}" for uid in await runtime.marketer_ids(s)]
            await m.answer(
                "📣 <b>Маркетологи</b>\n\n" + ("\n".join(rows) if rows else "Пока никого.")
                + "\n\nМаркетолог делает рекламные ссылки и подарки новичкам и видит, что они дали. Настройки, "
                "пользователи и деньги ему не видны.\n\n<b>Назначить:</b> нажмите кнопку внизу и выберите человека. "
                "Или командой: <code>/marketer @ник</code>\n<b>Снять:</b> <code>/marketer off ID</code>",
                reply_markup=ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
                    [KeyboardButton(text="👤 Выбрать маркетолога", request_users=KeyboardButtonRequestUsers(
                        request_id=PICK_REQUEST, user_is_bot=False, max_quantity=1, request_name=True,
                        request_username=True))], *kb.main_menu(settings.webapp_url).keyboard]))
            return
        user = await _resolve_user(s, token)
    uid = user.id if user else (int(token) if token.isdigit() else None)
    if uid is None:
        await m.answer(f"❌ Не нашёл {html.escape(token)}: по @нику находятся только те, кто уже запускал бота. "
                       "Проще выбрать человека кнопкой — отправьте /marketer.")
        return
    who = _who(uid, user)
    if not off:
        await _appoint(m, settings, sessionmaker, uid, who)
        return
    async with sessionmaker() as s:
        changed = await runtime.set_marketer(s, uid, False)
        await s.commit()
    if changed:
        await marketer_menu(m.bot, uid, False)
    await m.answer(f"Роль маркетолога снята: {who}. Созданные ссылки работают дальше — они в /links." if changed
                   else f"{who} — не маркетолог. Список: /marketer")


@router.message(F.users_shared)
async def marketer_picked(m: Message, settings: Settings, sessionmaker):
    """Владелец выбрал человека кнопкой «👤 Выбрать маркетолога»."""
    shared = m.users_shared
    if not _owner(settings, m.from_user.id) or shared.request_id != PICK_REQUEST or not shared.users:
        return
    u = shared.users[0]
    await _appoint(m, settings, sessionmaker, u.user_id, _who(u.user_id, u))

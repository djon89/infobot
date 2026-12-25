"""Панель владельца: всё, что нужно для запуска и поддержки, — прямо в боте, без сервера.

/admin — готовность к запуску и текущие настройки        /set — изменить настройку
/grant, /revoke — выдать или снять Премиум                /refund — вернуть звёзды
/reply — ответить пользователю от имени бота              /as — посмотреть на бота глазами тарифа
/demo — выбрать видео-пример для новичков                 /testapi — проверить модели
/models — какие модели сравнивать в «🧪 Сравнить модели» и цены OpenRouter
/allow, /deny — пустить человека в закрытый бот или убрать из списка
/tester — свои тестовые аккаунты: конспекты им делает ваша модель, лимиты — как у пользователей
Рекламные ссылки и роль маркетолога (/marketing, /links, /marketer) — app/bot/marketing.py
"""
import html
import logging
from datetime import timedelta

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton as B, InlineKeyboardMarkup, Message
from arq.connections import ArqRedis
from sqlalchemy import func, select

from app import billing, card_pay, costs, plans, pulse, repair, retention, runtime, texts, yookassa_pay, yt_connect
from app.bot import elsewhere
from app.bot.commands import marketer_menu
from app.changelog import VERSION
from app.config import Settings
from app.db import repo
from app.db.models import BotMeta, CardOrder, Payment, Subscription, User, Video, utcnow
from app.services.llm import catalog, factory
from app.services.summarizer import load_summary

log = logging.getLogger(__name__)
router = Router()


def _speech_line(settings, rt) -> str:
    """Распознавание речи (видео без субтитров, другие площадки, файлы): чем и с какими потолками длительности."""
    if settings.whisper_api_key:
        how = f"Whisper ({html.escape(settings.whisper_model)})"
    elif settings.openrouter_api_key:
        how = "Gemini через OpenRouter" + (f" ({html.escape(rt.stt_model)})" if rt.stt_model else "")
    else:
        return ("⚠️ Распознавание речи не включено — видео без субтитров, Instagram, TikTok, VK и файлы останутся "
                "без конспектов. Нужен ключ OpenRouter (/models)")
    return (f"✅ Распознавание речи: {how} · бесплатно — видео до {rt.stt_free_minutes} мин, "
            f"в Премиуме — до {rt.stt_premium_minutes} мин (/set stt_free_minutes)")


def _card_line(settings: Settings) -> str:
    if yookassa_pay.ready(settings):
        return ("⚠️ Оплата картой (ЮKassa): тестовый режим — видите только вы и тестовые аккаунты. Проверить: /cardpay"
                if yookassa_pay.is_test(settings) else "✅ Оплата картой (ЮKassa) подключена. Проверить: /cardpay")
    if card_pay.ready(settings):
        return "✅ Оплата картой (CloudPayments) — подключена, проверить: /cardpay"
    return "⚠️ Оплата картой — не подключена, как подключить: /cardpay"


def _big_files_line(settings: Settings) -> str:
    """Коды Telegram (api_id/api_hash с my.telegram.org) и свой сервер Telegram для видео до 2 ГБ."""
    has_codes = bool(settings.telegram_api_id and settings.telegram_api_hash)
    if settings.telegram_api_url:
        return "✅ Коды Telegram (api_id, api_hash) подключены — видео до 2 ГБ приходят одним файлом"
    if has_codes:
        return ("❌ Коды Telegram (api_id, api_hash) введены, но бот на них не переключился — "
                "запустите на сервере install.sh ещё раз")
    return "⚠️ Коды Telegram (api_id, api_hash) не введены — видео больше 50 МБ приходят частями по 45 МБ"


def _is_owner(settings: Settings, user_id: int) -> bool:
    return user_id in settings.owner_ids


def _mark(ok: bool, warn: bool = False) -> str:
    return "✅" if ok else ("⚠️" if warn else "❌")


async def _resolve_user(s, token: str) -> User | None:
    token = token.strip()
    if token.lstrip("-").isdigit():
        return await s.get(User, int(token))
    name = token.lstrip("@").lower()
    return (await s.execute(select(User).where(func.lower(User.username) == name))).scalar_one_or_none()


async def _elsewhere_line(bot, guest_status: str | None = None) -> str | None:
    """Видно ли бота в чужих чатах: inline «@бот ссылка» и гостевой вызов через @ (бот включает это сам при запуске)."""
    try:
        info = await bot.get_me()
        inline_ok, guest_ok = info.supports_inline_queries is True, info.supports_guest_queries is True
    except Exception:  # noqa: BLE001
        return None
    if inline_ok and guest_ok:
        return "✅ Бот в чужих чатах: «@бот ссылка» и вызов через @ ответом на сообщение со ссылкой"
    lines = []
    lines.append("✅ «@бот ссылка» в любом чате работает" if inline_ok else
                 "⚠️ «@бот ссылка» в чатах не включено — перезапустите бота; если не поможет, в @BotFather: "
                 "/setinline и /setinlinefeedback")
    if not guest_ok:
        lines.append(f"⚠️ Вызов через @ там, где бота нет (гостевой режим), недоступен: "
                     f"{elsewhere.guest_reason(guest_status)}")
    return "\n".join(lines)


def _tiers(settings: Settings, rt) -> list[tuple[str, str, bool]]:
    """(тариф, модель, через OpenRouter?) — какой моделью сейчас делаются конспекты пользователей."""
    over = factory.tier_overrides(rt)
    out = []
    for key, name in (("free", "Бесплатный"), ("premium", "Премиум")):
        model = factory.tier_model(settings, key, over)
        out.append((name, model, factory.public_route(settings, model)[0] == "openrouter"))
    return out


def _tier_desc(settings: Settings, rt, key: str) -> str:
    _, model, via_or = _tiers(settings, rt)[0 if key == "free" else 1]
    return f"<b>{html.escape(catalog.title(model))}</b>" + (" через OpenRouter" if via_or else "")


async def admin_view(s, settings: Settings, owner_id: int, bot=None):
    rt = await runtime.load(s, settings)
    users = (await s.execute(select(func.count()).select_from(User))).scalar_one()
    premium = (await s.execute(select(func.count()).select_from(Subscription)
                               .where(Subscription.expires_at > utcnow()))).scalar_one()
    public = rt.access_mode == "public"
    api_ok = factory.public_ready(settings, factory.tier_overrides(rt))
    proxy_ok = bool((settings.webshare_proxy_username and settings.webshare_proxy_password) or settings.generic_proxy_url)
    demo_ok = False
    if rt.demo_video_id:
        v = await s.get(Video, rt.demo_video_id)
        demo_ok = bool(v and load_summary(v.summary))
    sim = await plans.plan_key_for(s, settings, owner_id)

    lines = [
        f"🛠 <b>Панель владельца</b> · версия {VERSION}", "",
        f"{'🔓' if public else '🔒'} Доступ: <b>{'открыт для всех' if public else 'только вы и список'}</b>"
        + ("" if public else f" (в списке: {len(await runtime.allowed_ids(s)) + len(set(settings.allowlist_ids))})"),
        f"👥 Пользователей: {users}, с Премиумом: {premium}, тестовых аккаунтов: {len(await runtime.tester_ids(s))}", "",
        "<b>Готовность к запуску</b>",
        f"{_mark(api_ok)} Нейросеть для конспектов другим людям (ключ Claude API или OpenRouter)" + ("" if api_ok else
            " — без ключа они получат только текст видео. Вам и тестовым аккаунтам /tester конспекты приходят. "
            "Как добавить ключ OpenRouter — в /models"),
        f"{_mark(proxy_ok, warn=True)} Прокси для текста видео" + ("" if proxy_ok else " — YouTube может блокировать сервер"),
        f"{_mark(yt_connect.ready(settings), warn=True)} Подключение YouTube-аккаунта (все подписки сразу)"
        + ("" if yt_connect.ready(settings) else " — нет ключей Google, как настроить: /import"),
        _big_files_line(settings),
        _speech_line(settings, rt),
        *([f"🛠 Сейчас чинятся сами: {n} — люди предупреждены, результат придёт им, когда получится"]
          if (n := await repair.waiting(s)) else []),
        (f"✅ Приложение внутри Telegram: {html.escape(settings.webapp_url)} — кнопка «Приложение» слева от поля ввода"
         if settings.webapp_url else "⚠️ Приложение внутри Telegram не включено — на сервере: "
         "<code>cd /opt/infobot && bash deploy/enable-app.sh</code>"),
        *([line] if bot is not None and (line := await _elsewhere_line(
            bot, (row.value if (row := await s.get(BotMeta, elsewhere.GUEST_STATUS_KEY)) else None))) else []),
        f"{_mark(demo_ok, warn=True)} Видео-пример для новичков" + ("" if demo_ok else " — задайте: /demo ссылка"),
        f"{_mark(bool(rt.support_contact), warn=True)} Контакт поддержки" + (f": {html.escape(rt.support_contact)}" if rt.support_contact else " — /set support_contact @ваш_ник"),
        "⭐ Оплата звёздами: настройка не нужна, но проверьте её тестовой покупкой — /as free, затем /premium",
        _card_line(settings), "",
        "<b>Тарифы</b> (лимиты за " + texts.period(rt.limit_days) + "; повтор с тем же видео — бесплатно; "
        f"бонусы живут {texts.n_days(rt.bonus_days)})",
        f"🆓 Бесплатный: {texts.amounts(rt.free_summaries, rt.free_downloads)} (+ скрыто: "
        f"{rt.free_transcripts} текстов), качество до {texts.quality_label(rt.free_quality)}, "
        f"{texts.n_channels(rt.free_channels)}",
        f"⭐ Премиум: {texts.amounts(rt.premium_summaries, rt.premium_downloads)} (+ {rt.premium_transcripts} текстов), "
        f"{texts.n_channels(rt.premium_channels)} — {texts.price(rt)}",
        f"🤖 Модели: бесплатный — {_tier_desc(settings, rt, 'free')}, Премиум — {_tier_desc(settings, rt, 'premium')}"
        " · сменить и сравнить цены: /models", "",
        "<b>Команды</b>",
        "/allow id · /deny id — пустить в закрытый бот или убрать",
        "/tester id — ваш тестовый аккаунт: доступ и конспекты вашей моделью",
        "/set — изменить лимиты и цену",
        "/grant id [дней] · /revoke id — Премиум вручную",
        "/refund id — вернуть звёзды · /reply id текст — ответить",
        "/cardpay — оплата картой (ЮKassa или CloudPayments): подключить и проверить",
        "/demo ссылка — видео-пример · /testapi — проверить модели",
        "/as free | premium | me — посмотреть глазами тарифа",
        "/pulse — пульс за вчера: новые, воронка, источники, когорты, деньги (приходит каждое утро)",
        "/stats — статистика и источники",
        "/marketing — рекламные ссылки и подарки новичкам · /links — что они дали",
        "/marketer — назначить маркетолога: делает ссылки и акции, остального не видит",
        "/retention — автосообщения: сценарии и что они дают (отчёт приходит по понедельникам)",
        "/costs — расходы за 30 дней: токены, трафик, на одного человека",
        "/models — какие модели сравнивать (Claude и OpenRouter) и сколько стоит конспект у каждой",
        "/bench — проверить модели из /models сразу на 5 видео: Opus оценит вслепую, придёт сводка и файл",
        "🧪 Сравнить модели — кнопка в карточке видео и под конспектом: конспект от каждой модели из /models; "
        "затем «⚖️ Сравнить их» — Opus оценит их вслепую",
    ]
    if sim != "owner":
        lines.insert(2, f"🎭 Сейчас вы видите бота как тариф «{sim}». Вернуться: /as me")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [B(text="🔒 Закрыть бота" if public else "🔓 Открыть для всех",
           callback_data="adm:closeask" if public else "adm:open")],
        [B(text="🧪 Проверить модели", callback_data="adm:test"),
         B(text="🔄 Обновить", callback_data="adm:refresh")],
    ])
    return "\n".join(lines), kb


@router.message(Command("admin"))
async def admin_cmd(m: Message, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    async with sessionmaker() as s:
        await repo.upsert_user(s, m.from_user)
        text, kb = await admin_view(s, settings, m.from_user.id, m.bot)
        await s.commit()
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("adm:"))
async def admin_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    if not _is_owner(settings, c.from_user.id):
        await c.answer()
        return
    action = c.data.split(":", 1)[1]
    if action == "test":
        await c.answer("Проверяю…")
        status = await c.message.answer("🧪 Проверяю модели…")
        await arq.enqueue_job("self_test", chat_id=c.message.chat.id, status_message_id=status.message_id)
        return
    note = None
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        if action in ("closeask", "access") and rt.access_mode == "public":
            # закрыть бота — только после подтверждения: случайное нажатие не должно отрезать новых людей
            await c.answer()
            await c.message.answer(
                "🔒 <b>Закрыть бота?</b>\n\nНовые люди увидят «Бот пока работает в закрытом режиме» и не смогут "
                "пользоваться ботом. Останутся вы, список /allow и подписчики Премиума.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    B(text="🔒 Да, закрыть", callback_data="adm:close"), B(text="Отмена", callback_data="adm:keep")]]))
            return
        if action == "keep":
            await c.answer("Бот остаётся открытым")
            try:
                await c.message.delete()
            except TelegramAPIError:
                pass
            return
        if action in ("open", "access", "close"):
            new = "allowlist" if action == "close" else "public"
            await runtime.set_value(s, "access_mode", new)
            note = "Бот открыт для всех" if new == "public" else "Бот закрыт (подписчики Премиума сохраняют доступ)"
            if new == "public" and not factory.public_ready(settings, factory.tier_overrides(rt)):
                note = "Бот открыт, но ключа API нет: люди получат только текст видео, без конспекта. Ключ — /models."
        if action.startswith("allow:") and action[6:].isdigit():
            uid = int(action[6:])
            added = await runtime.allow(s, uid, "кнопка из уведомления")
            note = "Пустил — напишу ему" if added else "Он уже в списке"
            await s.commit()
            if added:
                try:
                    await c.bot.send_message(uid, "✅ Вам открыт доступ к боту. Пришлите ссылку на видео — "
                                                  "сделаю конспект или скачаю.")
                except TelegramAPIError:
                    pass
            await c.answer(note)
            return
        text, kb = await admin_view(s, settings, c.from_user.id, c.bot)
        await s.commit()
    await c.answer(note, show_alert=bool(note and "ключа API нет" in note))
    try:
        await c.message.edit_text(text, reply_markup=kb)
    except TelegramAPIError:
        pass


@router.message(Command("costs"))
async def costs_cmd(m: Message, settings: Settings, sessionmaker):
    """Сколько бот потратил за 30 дней: токены (и цена по API), трафик сервера и прокси, запас сервера."""
    if not _is_owner(settings, m.from_user.id):
        return
    async with sessionmaker() as s:
        text = await costs.build_costs(s, settings.owner_ids)
    await m.answer(text, disable_web_page_preview=True)


@router.message(Command("set"))
async def set_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    args = (command.args or "").split(maxsplit=1)
    async with sessionmaker() as s:
        if len(args) < 2:
            rt = await runtime.load(s, settings)
            rows = [f"<code>{k}</code> = <b>{html.escape(str(getattr(rt, k)) or '—')}</b> — {o.title}"
                    for k, o in runtime.OPTIONS.items()]
            await m.answer("⚙️ <b>Настройки</b>\n\n" + "\n".join(rows) +
                           "\n\nИзменить: <code>/set free_summaries 3</code>")
            return
        try:
            value = await runtime.set_value(s, args[0], args[1])
        except ValueError as e:
            await m.answer(f"❌ {e}")
            return
        await s.commit()
    await m.answer(f"✅ <code>{args[0]}</code> = <b>{html.escape(str(value)) or '—'}</b>")


@router.message(Command("pulse"))
async def pulse_cmd(m: Message, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        text = await pulse.build(s, settings)
    when = (f"Каждое утро в {rt.pulse_hour}:07 — сам. Время: /set pulse_hour 8 · выключить: /set pulse off"
            if rt.pulse == "on" else "Утренняя отправка выключена — включить: /set pulse on")
    await m.answer(text + "\n\n<i>" + when + "</i>")


@router.message(Command("retention"))
async def retention_cmd(m: Message, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        text = await retention.report(s, days=7) + "\n\n" + retention.scenarios_text(rt)
        month = await retention.report(s, days=30)
    await m.answer(text + "\n\n" + month.split("\n\n")[0])


@router.message(Command("grant"))
async def grant_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    args = (command.args or "").split()
    if not args or (len(args) > 1 and not args[1].isdigit()):
        await m.answer("Выдать Премиум: <code>/grant 123456789 30</code> (ID или @ник, затем дни; по умолчанию 30)")
        return
    days = min(int(args[1]), 3650) if len(args) > 1 else 30
    async with sessionmaker() as s:
        user = await _resolve_user(s, args[0])
        if not user:
            await m.answer("Не нашёл такого пользователя — он должен хотя бы раз написать боту.")
            return
        sub = await plans.grant(s, user.id, days)
        until = texts.when(sub.expires_at, settings.default_tz)
        await s.commit()
    await m.answer(f"✅ Премиум для <code>{user.id}</code> до {until}.")
    try:
        await m.bot.send_message(user.id, f"🎁 Вам подключён Премиум до {until}. Подробности — /premium")
    except TelegramAPIError:
        pass


async def _stop_renewal(bot, user_id: int, sub) -> bool | None:
    """Отключить автопродление в Telegram. None — у пользователя нет звёздной подписки; False — Telegram отказал."""
    if not sub or not sub.charge_id:
        return None
    try:
        await bot.edit_user_star_subscription(user_id=user_id, telegram_payment_charge_id=sub.charge_id,
                                              is_canceled=True)
        return True
    except TelegramAPIError as e:
        log.warning("cannot stop renewal for %s: %s", user_id, e)
        return False


RENEWAL_WARNING = ("\n⚠️ Отключить автопродление в Telegram не получилось — со счёта пользователя звёзды могут "
                   "списаться снова. Попросите его отключить подписку: Настройки → Мои звёзды.")


@router.message(Command("revoke"))
async def revoke_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    async with sessionmaker() as s:
        user = await _resolve_user(s, command.args or "")
        sub = await s.get(Subscription, user.id) if user else None
        if not sub:
            await m.answer("У этого пользователя нет Премиума. Формат: <code>/revoke 123456789</code>")
            return
        stopped = await _stop_renewal(m.bot, user.id, sub)  # иначе Telegram продолжит списывать звёзды
        await plans.revoke(s, user.id)
        await s.commit()
    await m.answer(f"Премиум для <code>{user.id}</code> снят." + (RENEWAL_WARNING if stopped is False else ""))


@router.message(Command("refund"))
async def refund_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    """/refund <id> — вернуть последний платёж; /refund <id> <номер платежа> — конкретный (если его нет в журнале)."""
    if not _is_owner(settings, m.from_user.id):
        return
    args = (command.args or "").split()
    async with sessionmaker() as s:
        user = await _resolve_user(s, args[0]) if args else None
        pay = await billing.last_payment(s, user.id) if user else None
        charge_id = args[1] if len(args) > 1 else (pay.charge_id if pay else None)
        if not user or not charge_id:
            await m.answer("Не нашёл оплат звёздами у этого пользователя. Формат: <code>/refund 123456789</code>\n"
                           "Оплату картой возвращают в личном кабинете ЮKassa (или CloudPayments), затем "
                           "<code>/revoke id</code>.")
            return
        sub = await s.get(Subscription, user.id)
        stopped = await _stop_renewal(m.bot, user.id, sub)  # сначала выключаем автопродление, чтобы не списалось снова
        try:
            await m.bot.refund_star_payment(user_id=user.id, telegram_payment_charge_id=charge_id)
        except TelegramAPIError as e:
            await m.answer(f"❌ Telegram не принял возврат: {html.escape(str(e))}" + (RENEWAL_WARNING if stopped is False else ""))
            return
        if pay and pay.charge_id == charge_id:
            pay.refunded = True
        await plans.revoke(s, user.id)
        await s.commit()
    amount = f"{pay.amount} ⭐" if pay and pay.charge_id == charge_id else "платёж"
    await m.answer(f"↩️ Вернул {amount} пользователю <code>{user.id}</code>, Премиум снят."
                   + (RENEWAL_WARNING if stopped is False else ""))
    try:
        await m.bot.send_message(user.id, "↩️ Оплата возвращена, Премиум отключён.")
    except TelegramAPIError:
        pass


def _ids(raw: str) -> list[str]:
    return [t for t in raw.replace(",", " ").split() if t]


@router.message(Command("allow"))
async def allow_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    """/allow 123456789 [ещё id или @ник через пробел] — пустить в бот, когда он закрыт."""
    if not _is_owner(settings, m.from_user.id):
        return
    tokens = _ids(command.args or "")
    async with sessionmaker() as s:
        if not tokens:
            ids = sorted((await runtime.allowed_ids(s)) | set(settings.allowlist_ids))
            names = []
            for uid in ids:
                u = await s.get(User, uid)
                names.append(f"• <code>{uid}</code>" + (f" @{html.escape(u.username)}" if u and u.username else ""))
            rt = await runtime.load(s, settings)
            mode = "открыт для всех — список сейчас не нужен" if rt.access_mode == "public" else "закрыт — пускает только список"
            await m.answer(f"👥 <b>Кто может пользоваться ботом</b> (бот {mode})\n\n"
                           + ("\n".join(names) if names else "Список пуст.")
                           + "\n\nДобавить: <code>/allow 123456789</code> · убрать: <code>/deny 123456789</code>\n"
                           "ID человек увидит, если напишет боту, пока он закрыт.")
            return
        added, already, bad = [], [], []
        for t in tokens:
            if t.lstrip("-").isdigit():
                uid = int(t)
            else:
                u = await _resolve_user(s, t)
                if not u:
                    bad.append(t)
                    continue
                uid = u.id
            (added if await runtime.allow(s, uid, f"by {m.from_user.id}") else already).append(uid)
        rt = await runtime.load(s, settings)
        await s.commit()
    lines = []
    if added:
        lines.append("✅ Добавлены: " + ", ".join(f"<code>{u}</code>" for u in added))
    if already:
        lines.append("Уже были в списке: " + ", ".join(f"<code>{u}</code>" for u in already))
    if bad:
        lines.append("❌ Не нашёл: " + ", ".join(html.escape(b) for b in bad)
                     + " — по @нику находятся только те, кто уже писал боту. Нужен числовой ID.")
    if added and rt.access_mode == "public":
        lines.append("Бот сейчас открыт для всех — эти люди и так могут им пользоваться.")
    if added and not factory.public_ready(settings, factory.tier_overrides(rt)):
        lines.append("⚠️ Ключа API нет: конспекты им не придут, только текст видео. Подключите ключ — см. /admin.")
    await m.answer("\n".join(lines))
    for uid in added:  # если человек уже писал боту — сообщим, что можно пользоваться
        try:
            await m.bot.send_message(uid, "✅ Вам открыт доступ к боту. Пришлите ссылку на YouTube-видео — сделаю конспект.")
        except TelegramAPIError:
            pass


@router.message(Command("tester"))
async def tester_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    """/tester 123 [ещё id или @ник] — свои тестовые аккаунты; /tester off 123 — убрать отметку."""
    if not _is_owner(settings, m.from_user.id):
        return
    tokens = _ids(command.args or "")
    off = bool(tokens) and tokens[0].lower() in ("off", "-", "remove")
    if off:
        tokens = tokens[1:]
    async with sessionmaker() as s:
        if not tokens:
            ids = sorted(await runtime.tester_ids(s))
            rows = []
            for uid in ids:
                u = await s.get(User, uid)
                rows.append(f"• <code>{uid}</code>" + (f" @{html.escape(u.username)}" if u and u.username else ""))
            await m.answer("🧪 <b>Тестовые аккаунты</b>\n\n" + ("\n".join(rows) if rows else "Пока нет.") +
                           "\n\nИм открыт доступ, конспекты делает ваша модель (как вам), а лимиты, качество "
                           "и Премиум — как у обычных пользователей, чтобы можно было всё проверить.\n"
                           "Добавить: <code>/tester 123456789</code> · убрать: <code>/tester off 123456789</code>")
            return
        done, bad = [], []
        for t in tokens:
            u = None if t.lstrip("-").isdigit() else await _resolve_user(s, t)
            uid = int(t) if t.lstrip("-").isdigit() else (u.id if u else None)
            if uid is None:
                bad.append(t)
                continue
            await runtime.set_tester(s, uid, not off)
            if not off:
                await runtime.allow(s, uid, "tester")  # тестовому аккаунту нужен и доступ в закрытый бот
            done.append(uid)
        await s.commit()
    ids = ", ".join(f"<code>{u}</code>" for u in done)
    text = (f"Сняли отметку «тестовый»: {ids}. Доступ в бот остался — убрать: /deny." if off
            else f"🧪 Тестовые аккаунты: {ids}. Доступ открыт, конспекты будет делать ваша модель.") if done else ""
    if bad:
        text += ("\n" if text else "") + "❌ Не нашёл: " + ", ".join(html.escape(b) for b in bad) + \
            " — по @нику находятся только те, кто уже писал боту. Нужен числовой ID."
    await m.answer(text)
    if not off:
        for uid in done:
            try:
                await m.bot.send_message(uid, "✅ Доступ к боту открыт. Пришлите ссылку на YouTube-видео — сделаю конспект.")
            except TelegramAPIError:
                pass


@router.message(Command("deny"))
async def deny_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    tokens = _ids(command.args or "")
    if not tokens:
        await m.answer("Убрать из списка: <code>/deny 123456789</code>")
        return
    removed, missing = [], []
    async with sessionmaker() as s:
        for t in tokens:
            u = await _resolve_user(s, t) if not t.lstrip("-").isdigit() else None
            uid = u.id if u else (int(t) if t.lstrip("-").isdigit() else None)
            role = uid is not None and await runtime.set_marketer(s, uid, False)   # роль тоже открывает доступ
            if uid is not None and (await runtime.disallow(s, uid) or role):
                await runtime.set_tester(s, uid, False)
                if role:
                    await marketer_menu(m.bot, uid, False)
                removed.append(uid)
            else:
                missing.append(t)
        await s.commit()
    text = ("Убраны: " + ", ".join(f"<code>{u}</code>" for u in removed)) if removed else "Никого не убрал."
    if missing:
        text += "\nНет в списке: " + ", ".join(html.escape(x) for x in missing)
    env_only = [u for u in removed + [int(x) for x in missing if x.isdigit()] if u in settings.allowlist_ids]
    if env_only:
        text += "\n⚠️ Эти ID прописаны в настройках сервера (ALLOWLIST_IDS) — оттуда их убирает только правка .env."
    await m.answer(text)


@router.message(Command("reply"))
async def reply_cmd(m: Message, command: CommandObject, settings: Settings):
    if not _is_owner(settings, m.from_user.id):
        return
    args = (command.args or "").split(maxsplit=1)
    if len(args) < 2 or not args[0].isdigit():
        await m.answer("Ответить пользователю: <code>/reply 123456789 текст</code>")
        return
    try:
        await m.bot.send_message(int(args[0]), f"✉️ <b>Ответ поддержки</b>\n\n{html.escape(args[1])}")
        await m.answer("Отправлено.")
    except TelegramAPIError as e:
        await m.answer(f"❌ Не доставлено: {html.escape(str(e))}")


@router.message(Command("as"))
async def as_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    if not _is_owner(settings, m.from_user.id):
        return
    arg = (command.args or "").strip().lower()
    if arg not in ("free", "premium", "me"):
        await m.answer("Посмотреть на бота глазами тарифа: <code>/as free</code>, <code>/as premium</code>. "
                       "Вернуться к себе: <code>/as me</code>")
        return
    async with sessionmaker() as s:
        await plans.simulate(s, m.from_user.id, None if arg == "me" else arg)
        await s.commit()
    await m.answer("Вы снова владелец без ограничений." if arg == "me" else
                   f"🎭 Теперь бот работает для вас как для тарифа «{arg}»: лимиты и качество — как у пользователей, "
                   "конспекты по-прежнему делает ваша модель. "
                   "Вернуться: /as me")


@router.message(Command("demo"))
async def demo_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker, arq: ArqRedis):
    if not _is_owner(settings, m.from_user.id):
        return
    usage = "Выбрать видео-пример: <code>/demo https://youtu.be/…</code> · убрать: <code>/demo off</code>"
    async with sessionmaker() as s:
        if not (command.args or "").strip():  # просто /demo — показать, что выбрано, ничего не меняя
            current = (await runtime.load(s, settings)).demo_video_id
            await m.answer((f"Сейчас пример: https://youtu.be/{current}\n\n" if current else "Пример пока не выбран.\n\n") + usage,
                           disable_web_page_preview=True)
            return
        try:
            vid = await runtime.set_value(s, "demo_video_id", command.args)
        except ValueError:
            await m.answer(usage)
            return
        ready = False
        if vid:
            v = await s.get(Video, vid)
            ready = bool(v and load_summary(v.summary))
            job = None if ready else await repo.create_job(s, m.from_user.id, vid)
        await s.commit()
    if not vid:
        await m.answer("Видео-пример убран: новичкам кнопка «Показать пример» не показывается.")
    elif ready:
        await m.answer("✅ Видео-пример выбран. Новички увидят его по кнопке «Показать пример».")
    else:
        status = await m.answer("✅ Видео-пример выбран. Делаю для него конспект — после этого пример заработает.")
        await arq.enqueue_job("process_youtube", job_id=job.id, user_id=m.from_user.id, chat_id=m.chat.id,
                              video_id=vid, status_message_id=status.message_id)


# ---------- модели для сравнения ----------

async def _models_screen(settings: Settings, sessionmaker) -> tuple[str, InlineKeyboardMarkup]:
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        tokens = await catalog.typical_tokens(s)
    current = catalog.models_of(rt)
    try:
        models = await catalog.fetch()
    except catalog.CatalogError:
        log.warning("openrouter catalog is unavailable", exc_info=True)
        models = None
    text = catalog.view(models, current, tokens, bool(settings.openrouter_api_key), settings.usd_rub,
                        tiers=_tiers(settings, rt))
    rows = catalog.buttons(models, current)
    return text, InlineKeyboardMarkup(inline_keyboard=[[B(text=t, callback_data=d) for t, d in rows[i:i + 2]]
                                                       for i in range(0, len(rows), 2)])


@router.message(Command("models"))
async def models_cmd(m: Message, settings: Settings, sessionmaker):
    """Какие модели сравнивать в «🧪 Сравнить модели» и сколько стоит конспект у каждой (живые цены OpenRouter)."""
    if not _is_owner(settings, m.from_user.id):
        return
    text, markup = await _models_screen(settings, sessionmaker)
    await m.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(F.data.startswith("cm:"))
async def models_cb(c: CallbackQuery, settings: Settings, sessionmaker):
    """Кнопка в /models: добавить модель в сравнение или убрать."""
    if not _is_owner(settings, c.from_user.id):
        await c.answer()
        return
    model = c.data.split(":", 1)[1]
    async with sessionmaker() as s:
        current = catalog.models_of(await runtime.load(s, settings))
        try:
            new = catalog.toggle(current, model)
            await runtime.set_value(s, "compare_models", ", ".join(new))
        except ValueError as e:
            await c.answer(str(e), show_alert=True)
            return
        await s.commit()
    await c.answer(("Добавлено: " if len(new) > len(current) else "Убрано: ") + catalog.title(model))
    text, markup = await _models_screen(settings, sessionmaker)
    try:
        await c.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramAPIError:
        pass


YK_CHECK = (
    "<b>Как проверить (тестовый токен)</b>\n"
    "1. /premium → «💳 Картой (тест)» → «Месяц».\n"
    "2. Напишите email — придёт счёт.\n"
    "3. «Заплатить» → карта <code>5555 5555 5555 4477</code>, срок — любой будущий, CVC — любой.\n"
    "4. Придёт «Премиум подключён», а вам — «Тестовая оплата».\n"
    "5. Чек: кабинет ЮKassa → тестовый магазин → платёж → чек. Ставка НДС должна быть {vat}. На почту тестовый чек "
    "не приходит. Если чека нет, включите проверку чеков: «Настройки» → «Онлайн-касса».\n"
    "6. Снять тестовый Премиум: <code>/revoke ваш_ID</code>"
)
YK_SETUP = (
    "<b>Как подключить ЮKassa</b>\n"
    "1. @BotFather → /mybots → ваш бот → Payments → ЮKassa → сначала <b>Test</b>. Он проведёт по шагам и пришлёт токен.\n"
    "2. На сервере: команду скопируйте целиком, токен в неё не вставляйте — скрипт сам его попросит:\n"
    "<code>cd /opt/infobot && bash deploy/setenv.sh PAYMENT_TOKEN</code>\n"
    "3. Проверьте оплату (шаги покажет /cardpay).\n"
    "4. Затем в @BotFather выберите <b>Live</b> и той же командой сохраните боевой токен — кнопку увидят все.\n\n"
    "⚠️ <b>Риск.</b> Правила Telegram (п. 6.2 условий для разработчиков) разрешают продавать цифровые услуги в ботах только "
    "за звёзды. За оплату картой Telegram может прислать предупреждение, скрыть бота в мобильных приложениях или "
    "удалить его."
)
VAT_NAMES = {1: "без НДС", 2: "0%", 3: "10%", 4: "20%", 5: "10/110", 6: "20/120", 7: "5%", 8: "7%", 9: "5/105",
             10: "7/107", 11: "22%", 12: "22/122"}


async def _yookassa_report(bot, s, settings: Settings, rt, user_id: int) -> str:
    """Состояние оплаты через ЮKassa: принимает ли Telegram токен, какие чеки, сколько оплат, как проверить."""
    test = yookassa_pay.is_test(settings)
    try:
        await yookassa_pay.ping(bot, settings, rt, user_id)
        text = "✅ ЮKassa подключена, Telegram принимает токен."
    except TelegramAPIError as e:
        text = (f"❌ Токен есть, но Telegram ответил: {html.escape(str(e))}\nОбычно это значит, что токен скопирован не "
                "целиком или ЮKassa ещё не одобрила магазин.")
    vat = VAT_NAMES.get(rt.receipt_vat, "?")
    text += ("\nРежим: " + ("🧪 тестовый — деньги не списываются, кнопку видите только вы и тестовые аккаунты (/tester)"
                            if test else "боевой — кнопку «💳 Картой» видят все")
             + f"\nЧек: услуга, НДС {vat} (<code>/set receipt_vat</code>), налоги — код {rt.receipt_tax_system} "
             "(<code>/set receipt_tax_system</code>)")
    paid, rub = (await s.execute(select(func.count(), func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.currency == (yookassa_pay.TEST_CURRENCY if test else "RUB"), Payment.refunded.is_(False),
        Payment.created_at >= utcnow() - timedelta(days=30)))).one()
    text += f"\nЗа 30 дней {'тестовых ' if test else ''}оплат картой: {paid} на {int(rub)} ₽\n\n"
    return text + (YK_CHECK.format(vat=vat) if test else
                   "Возврат денег — в кабинете ЮKassa (чек возврата уйдёт сам), затем <code>/revoke id</code>.")


CARD_SETUP = (
    "💳 <b>Оплата картой через CloudPayments</b>\n\n"
    "Как подключить (один раз):\n"
    "1. Личный кабинет CloudPayments → «Сайты» → ваш сайт → «Настройки». Скопируйте <b>Public ID</b> "
    "и <b>Пароль для API</b>.\n"
    "2. На сервере по очереди — команду копируйте целиком, ключ в неё не вставляйте: после Enter скрипт сам попросит ключ (на экране он не появится), вставьте и нажмите Enter:\n"
    "<code>cd /opt/infobot && bash deploy/setenv.sh CLOUDPAYMENTS_PUBLIC_ID</code>\n"
    "<code>bash deploy/setenv.sh CLOUDPAYMENTS_API_SECRET</code>\n"
    "Бот перезапустится сам, в /premium появится кнопка «💳 Картой».\n"
    "3. Чеки (54-ФЗ): в личном кабинете CloudPayments включите отправку чеков через вашу кассу "
    "(раздел «Онлайн-касса» или настройки сайта). Если касса подключена не через CloudPayments — "
    "уточните у их поддержки, как пробивать чеки по оплатам «по ссылке».\n"
    "4. Проверьте: /as free → /premium → «💳 Картой» → оплатите → через пару минут придёт «Премиум подключён».\n\n"
    "Как это работает: бот создаёт счёт и даёт ссылку на страницу оплаты CloudPayments, затем раз в 2 минуты "
    "спрашивает, пришла ли оплата. Вебхуки и свой сайт не нужны. Это разовая оплата на 30 дней, без автопродления.\n"
    "Цена — настройка price_rub: <code>/set price_rub 299</code>. Возврат — в личном кабинете CloudPayments, "
    "затем <code>/revoke id</code>."
)


@router.message(Command("cardpay"))
async def cardpay_cmd(m: Message, settings: Settings, sessionmaker, command: CommandObject | None = None):
    """Оплата картой: подключена ли, работает ли токен или ключи, сколько оплат; как подключить и проверить.
    /cardpay cloud — про CloudPayments (запасной вариант)."""
    if not _is_owner(settings, m.from_user.id):
        return
    if yookassa_pay.ready(settings):
        async with sessionmaker() as s:
            text = await _yookassa_report(m.bot, s, settings, await runtime.load(s, settings), m.from_user.id)
        await m.answer(text)
        return
    if not card_pay.ready(settings):
        cloud = bool(command and (command.args or "").strip().lower() == "cloud")
        await m.answer("❌ Оплата картой не подключена.\n\n" + (CARD_SETUP if cloud else YK_SETUP + "\n\n<i>Другой вариант — "
                       "CloudPayments, оплата по ссылке: /cardpay cloud (CLOUDPAYMENTS_PUBLIC_ID).</i>"))
        return
    try:
        await card_pay.ping(settings)
        status = "✅ Оплата картой подключена, CloudPayments принимает ключи."
    except card_pay.CardError as e:
        status = f"❌ Ключи есть, но CloudPayments ответил: {html.escape(str(e))}"
    async with sessionmaker() as s:
        since = utcnow() - timedelta(days=30)
        paid, rub = (await s.execute(select(func.count(), func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.currency == "RUB", Payment.refunded.is_(False), Payment.created_at >= since))).one()
        waiting = (await s.execute(select(func.count()).select_from(CardOrder)
                                   .where(CardOrder.status == "new"))).scalar_one()
    await m.answer(f"{status}\nЗа 30 дней оплат картой: {paid} на {int(rub)} ₽ · счетов ждут оплаты: {waiting}\n\n"
                   + CARD_SETUP)


BENCH_KEY = "bench:plan:"     # BotMeta: какие видео проверять, пока владелец не нажал «Запустить»


@router.message(Command("bench"))
async def bench_cmd(m: Message, command: CommandObject, settings: Settings, sessionmaker):
    """/bench [ссылки] — проверить модели из /models на нескольких видео: Opus оценит вслепую, придёт сводка."""
    if not _is_owner(settings, m.from_user.id):
        return
    from app import bench
    from app.services.youtube import extract_video_ids
    ids = extract_video_ids(command.args or "")[:bench.MAX_VIDEOS]
    async with sessionmaker() as s:
        rt = await runtime.load(s, settings)
        if ids:
            known = {v.id: v for v in (await s.execute(select(Video).where(Video.id.in_(ids)))).scalars()}
            videos = [known.get(i) or Video(id=i, title=f"https://youtu.be/{i}", segments=None) for i in ids]
        else:
            videos = await bench.pick_videos(s)
        if not videos:
            await m.answer("Пока нет разобранных видео. Пришлите ссылки: <code>/bench ссылка ссылка …</code>")
            return
        row = await s.get(BotMeta, BENCH_KEY + str(m.from_user.id))
        value = ",".join(v.id for v in videos)
        if row:
            row.value = value
        else:
            s.add(BotMeta(key=BENCH_KEY + str(m.from_user.id), value=value))
        await s.commit()
    models = catalog.models_of(rt)
    try:
        or_models = await catalog.fetch()
    except catalog.CatalogError:
        or_models = None
    prices = {}
    for model in models:
        total = 0.0
        for v in videos:
            one = catalog.tier_price(model, or_models, bench.tokens_for(v) if v.segments else catalog.TYPICAL)
            if one is None:
                total = None
                break
            total += one
        prices[model] = total
    text = bench.plan_text(videos, models, prices, settings.llm_provider_owner == "claude_cli", settings.usd_rub)
    await m.answer(text, disable_web_page_preview=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        B(text="▶️ Запустить", callback_data="bench:go"), B(text="Отмена", callback_data="bench:no")]]))


@router.callback_query(F.data.in_({"bench:go", "bench:no"}))
async def bench_cb(c: CallbackQuery, settings: Settings, sessionmaker, arq: ArqRedis):
    if not _is_owner(settings, c.from_user.id):
        await c.answer()
        return
    async with sessionmaker() as s:
        row = await s.get(BotMeta, BENCH_KEY + str(c.from_user.id))
        ids = [i for i in (row.value.split(",") if row else []) if i]
        if row:
            await s.delete(row)
        await s.commit()
    if c.data == "bench:no" or not ids:
        await c.answer("Отменено" if c.data == "bench:no" else "План устарел — отправьте /bench ещё раз.")
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
        return
    await c.answer("Запускаю…")
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except TelegramAPIError:
        pass
    status = await c.message.answer("🧪 Проверка моделей запущена. Ждать в чате не обязательно — пришлю итоги.")
    await arq.enqueue_job("bench_models", user_id=c.from_user.id, chat_id=c.message.chat.id, video_ids=ids,
                          status_message_id=status.message_id)


@router.message(Command("testapi"))
async def testapi_cmd(m: Message, settings: Settings, arq: ArqRedis):
    if not _is_owner(settings, m.from_user.id):
        return
    status = await m.answer("🧪 Проверяю модели…")
    await arq.enqueue_job("self_test", chat_id=m.chat.id, status_message_id=status.message_id)

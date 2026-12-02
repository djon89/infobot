"""Тексты для пользователей: онбординг, тарифы, лимиты. Собраны в одном месте, чтобы их было легко править.

Числа в текстах берутся из настроек (/set), поэтому слова после чисел всегда идут через функции склонения,
а там, где падеж зависел бы от числа, фраза построена так, чтобы число стояло после двоеточия или тире.
"""
import html
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.limits import Denied, Usage
from app.plans import Plan
from app.services.downloader import QUALITY_LABELS


def plural(n: int, one: str, few: str, many: str) -> str:
    """1 конспект, 2 конспекта, 5 конспектов."""
    n10, n100 = abs(n) % 10, abs(n) % 100
    if n10 == 1 and n100 != 11:
        word = one
    elif 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        word = few
    else:
        word = many
    return f"{n} {word}"


def n_videos(n: int) -> str:
    """«видео» не склоняется: 1 видео, 3 видео, 5 видео."""
    return f"{n} видео"


def n_days(n: int) -> str:
    return plural(n, "день", "дня", "дней")


def n_channels(n: int) -> str:
    return plural(n, "канал", "канала", "каналов")


def period(n: int) -> str:
    """Длина окна лимитов в винительном падеже: «неделю», «2 недели», «3 дня», «день»."""
    if n == 1:
        return "день"
    if n % 7 == 0:
        weeks = n // 7
        return "неделю" if weeks == 1 else plural(weeks, "неделю", "недели", "недель")
    return n_days(n)


def every_days(n: int) -> str:
    """каждый день / каждую неделю / каждые 3 дня / каждые 5 дней"""
    if n == 1:
        return "каждый день"
    if n == 7:
        return "каждую неделю"
    return f"каждые {n_days(n)}"


def when(dt: datetime, tz: str) -> str:
    if dt.tzinfo is None:  # в базе время хранится в UTC
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(ZoneInfo(tz))
    return f"{local:%d.%m} в {local:%H:%M}" + (" МСК" if tz == "Europe/Moscow" else "")


def price(rt) -> str:
    """Цена — в звёздах; рубли примерные: зависят от того, где человек покупает звёзды."""
    return f"{rt.price_stars} ⭐ в месяц (≈ {rt.price_rub} ₽)"


def quality_label(q: str | None) -> str:
    return QUALITY_LABELS.get(q, q) if q else "любое"


# ---------- описание бота (экран до нажатия «Старт») ----------

BOT_DESCRIPTION = (
    "Пришлите ссылку на YouTube-видео и выберите, что нужно: конспект (главные идеи, выводы и таймкоды), "
    "расшифровку текстом или само видео в Telegram.\n\n"
    "Ещё умею раз в день присылать сводку новых видео с ваших каналов.\n\n"
    "Попробовать можно бесплатно. Нажмите «Старт»."
)
BOT_SHORT_DESCRIPTION = "Конспекты YouTube-видео за пару минут, скачивание в Telegram и ежедневная сводка каналов."


# ---------- онбординг ----------

WHAT_I_DO = ("Пришлите ссылку на YouTube-видео — и выберите, что нужно: 📝 конспект (главные идеи, выводы "
             "и таймкоды), 📄 расшифровка текстом или ⬇️ само видео в Telegram.")


def _free_line(rt) -> str:
    return (f"\n\n<i>Бесплатно: {n_videos(rt.free_videos)} {every_days(rt.limit_days)} — с каждым можно сделать всё: "
            "конспект, расшифровку и скачать.</i>") if rt.free_videos else ""


def _gift_line(rt, gift: bool) -> str:
    if gift and rt.ref_friend_videos:
        return f"\n🎁 <b>Подарок от друга:</b> ещё {n_videos(rt.ref_friend_videos)} — сверх бесплатного лимита, не сгорают."
    return ""


def welcome(rt, has_demo: bool, gift: bool = False) -> str:
    text = (
        "👋 <b>Здравствуйте!</b> Я помогаю с YouTube-видео: делаю конспект, который читается за пару минут, "
        "присылаю расшифровку текстом и скачиваю видео прямо в Telegram.\n\n"
        "Лекция, интервью или подкаст на час → главные идеи, выводы и таймкоды: сразу понятно, о чём видео "
        "и стоит ли смотреть его целиком.\n\n"
    )
    text += ("Нажмите «Показать пример» — он откроется сразу. Или пришлите ссылку на своё видео и выберите, что нужно."
             if has_demo else
             "Пришлите ссылку на любое YouTube-видео и выберите, что нужно: конспект, расшифровку или скачать.")
    return text + _free_line(rt) + _gift_line(rt, gift)


def welcome_shared(rt, gift: bool = False) -> str:
    """Новичок открыл конспект, которым с ним поделились."""
    text = ("👆 <b>Этим конспектом с вами поделились.</b> Я делаю такие из любого YouTube-видео за пару минут: "
            "главные идеи, выводы и таймкоды. Ещё присылаю расшифровку текстом и скачиваю видео прямо в Telegram.\n\n"
            "Пришлите ссылку на своё видео — в YouTube «Поделиться» → «Копировать ссылку».")
    return text + _free_line(rt) + _gift_line(rt, gift)


def invite_offer(rt) -> str:
    """Строка «пригласите друга» для сообщений о лимите; пусто, если программа выключена (/set ref_bonus_videos 0)."""
    if not rt.ref_bonus_videos:
        return ""
    return (f"🎁 <b>Или бесплатно:</b> пригласите друга — когда он начнёт пользоваться ботом, вам "
            f"{n_videos(rt.ref_bonus_videos)} сверх лимита. Ссылка — кнопкой ниже или в /invite.")


WELCOME_BACK = "С возвращением. Пришлите ссылку на YouTube-видео или канал.\n\n{status}\n\nВсе возможности — /help"

DEMO_INTRO = (
    "👆 <b>Это пример.</b> Такой же конспект я сделаю почти по любому видео с речью: лекция, интервью, подкаст, обзор.\n\n"
    "Попробуйте прямо в нём:\n"
    "• нажмите на любую идею — откроются подробности и таймкод;\n"
    "• «⚡ Коротко» под конспектом — суть за полминуты.\n\n"
    "Теперь ваше видео: в YouTube нажмите «Поделиться» → «Копировать ссылку» и вставьте ссылку сюда."
)

NEED_LINK = ("Мне нужна ссылка на YouTube-видео или канал. В приложении YouTube нажмите «Поделиться» → "
             "«Копировать ссылку» и вставьте её сюда.\n\nВсе команды — /help")

WRITING_SUMMARY = ("✍️ Пишу конспект — обычно 1–3 минуты. Ждать в чате не обязательно: "
                   "когда будет готово, придёт уведомление.")


def first_summary_tip(u: Usage, tz: str) -> str:
    text = (
        "✅ <b>Первый конспект готов</b> и сохранён в /library — там вся история ваших видео.\n\n"
        "Под ним: «⚡ Коротко» — суть за минуту, «🔍 Подробнее о части» — разбор фрагмента, "
        "«⬇️ Скачать» — видео или звук в Telegram.\n\n"
        "Смотрите этого автора регулярно? Нажмите кнопку ниже — раз в день буду присылать одну сводку: "
        "какие видео вышли и что в них на самом деле."
    )
    if u.limit is not None:
        kind = "Бесплатных видео" if u.plan.key == "free" else "Новых видео"
        text += f"\n\n<i>{kind} осталось: {u.left()} из {u.limit}"
        if u.reset_at:
            text += f" — до {when(u.reset_at, tz)}"
        text += ". С этим видео дальше можно всё без лимита: расшифровка, скачивание, разборы.</i>"
    return text


# ---------- лимиты ----------

def limit_denied(d: Denied, rt, tz: str) -> str:
    per = period(d.window_days)
    if d.limit == 0:
        text = f"На тарифе «{d.plan.title}» обработка новых видео недоступна."
    else:
        what = "Бесплатные видео" if d.plan.key == "free" else "Новые видео"
        text = f"⏳ <b>{what} на {per} закончились</b> — использовано {d.used} из {d.limit}."
        text += ("\n\nС видео, которые вы уже обрабатывали, можно и дальше делать всё: открыть конспект в /library, "
                 "получить расшифровку, скачать.")
        if d.reset_at:
            text += f"\n\nНовые появятся {when(d.reset_at, tz)} — я напишу."
        if d.plan.key != "free":
            text += ("\n\nЕсли такого объёма вам регулярно не хватает, напишите об этом в /paysupport — "
                     "это поможет настроить тарифы.")
    if d.plan.key == "free":
        if d.premium_ended_at:
            text = f"ℹ️ Ваш Премиум закончился {when(d.premium_ended_at, tz)}.\n\n" + text
        text += (f"\n\n⭐ <b>Если нужно больше</b> — Премиум: {n_videos(rt.premium_videos)} на {per}, видео в полном "
                 f"качестве. {price(rt)}, отключить можно в любой момент.")
    if d.limit and (offer := invite_offer(rt)):
        text += "\n\n" + offer
    return text


def limits_refreshed(plan: Plan, rt) -> str:
    return (f"🔄 <b>Лимиты обновились.</b> Снова доступно: {n_videos(plan.videos)} на {period(rt.limit_days)}.\n\n"
            "Пришлите ссылку на видео. А что нового вышло на ваших каналах — покажет /digest.")


def quality_capped(plan: Plan, rt) -> str:
    q = quality_label(plan.max_quality)
    return (f"🔒 На бесплатном тарифе видео скачивается в качестве до {q}. "
            f"Сейчас можно скачать в {q} или только звук.\n\n"
            f"Полное качество — в Премиуме: {price(rt)}.")


def channels_full(plan: Plan, rt) -> str:
    text = f"Каналов в сводке на тарифе «{plan.title}»: {plan.channels} — место закончилось."
    if plan.key == "free":
        text += f"\n⭐ В Премиуме — {rt.premium_channels}. Подробнее: /premium"
    else:
        text += "\nОсвободить место можно в /channels."
    return text


# ---------- тариф ----------

def plan_status(u: Usage, sub, tz: str) -> str:
    if u.plan.key == "owner":
        return "👑 Тариф: владелец, без ограничений"
    line = f"{'⭐' if u.plan.key == 'premium' else '🆓'} Тариф: <b>{u.plan.title}</b>"
    if u.plan.key == "premium" and sub:
        line += f" до {when(sub.expires_at, tz)}" + (" (автопродление)" if sub.auto_renew else "")
    line += f"\nНовые видео: {u.used} из {u.limit} за {period(u.window_days)}"
    if u.reset_at:
        line += f" · обновятся {when(u.reset_at, tz)}"
    if u.bonus:
        line += f"\n🎁 Бонусы за друзей: {n_videos(u.bonus)} — сверх лимита, не сгорают"
    return line


def premium_pitch(rt, u: Usage, sub, tz: str, stronger_model: bool = False) -> str:
    rows = [
        (f"новых видео на {period(rt.limit_days)}", f"{rt.free_videos}", f"{rt.premium_videos}"),
        ("качество видео", f"до {quality_label(rt.free_quality)}", "полное"),
        ("каналы в сводке", f"{rt.free_channels}", f"{rt.premium_channels}"),
    ]
    table = "\n".join(f"• {name}: {free} → <b>{prem}</b>" for name, free, prem in rows)
    if stronger_model:
        table += "\n• конспекты пишет более сильная модель"
    text = (f"⭐ <b>Премиум — {price(rt)}</b>\n\n"
            f"Что меняется:\n{table}\n\n"
            "С каждым видео можно сделать всё: конспект, расшифровку, скачать, подробные разборы.\n\n")
    if u.plan.key == "premium" and sub:
        text += plan_status(u, sub, tz)
        if sub.auto_renew:
            text += ("\n\nПодписка продлевается автоматически раз в 30 дней. Отключить можно кнопкой ниже — "
                     "доступ останется до конца оплаченного срока.")
        return text
    text += ("Оплата — звёздами Telegram: если их не хватает, Telegram предложит купить прямо при оплате. "
             "Сумма в рублях примерная и зависит от способа покупки звёзд. Подписка продлевается раз в 30 дней; "
             "отключить можно в любой момент здесь же — доступ останется до конца оплаченного срока.\n\n")
    if rt.stars_help:
        text += f"💡 {html.escape(rt.stars_help)}\n\n"
    if rt.free_videos:
        text += f"<i>Бесплатный тариф остаётся: {n_videos(rt.free_videos)} {every_days(rt.limit_days)}.</i>\n\n"
    return text + plan_status(u, sub, tz)


def payment_thanks(sub, rt, tz: str) -> str:
    text = (f"✅ <b>Премиум подключён</b> до {when(sub.expires_at, tz)}. Спасибо за поддержку.\n\n"
            f"Лимиты уже обновлены: {n_videos(rt.premium_videos)} на {period(rt.limit_days)}, видео в полном качестве, "
            f"каналов в сводке — до {rt.premium_channels}.\n\n"
            "Если остановились на какой-то ссылке — пришлите её ещё раз. Можно сразу несколько, до 10 в одном сообщении.")
    if sub.auto_renew:
        text += ("\n\n<i>Подписка продлится автоматически через 30 дней. "
                 "Отключить — /premium, вопросы по оплате — /paysupport.</i>")
    return text


TERMS = (
    "📄 <b>Условия</b>\n\n"
    "• Бот делает конспекты и расшифровки видео с помощью нейросети. Конспект может содержать неточности — "
    "важное сверяйте с видео.\n"
    "• Премиум — подписка на 30 дней, оплачивается звёздами Telegram и продлевается автоматически, "
    "пока вы её не отключите (в /premium или в Telegram: Настройки → Мои звёзды).\n"
    "• После отключения Премиум действует до конца оплаченного срока.\n"
    "• Возврат: напишите в /paysupport в течение 3 дней после списания — вернём звёзды, "
    "если Премиум почти не использовался.\n"
    "• Скачивайте только те видео, на использование которых у вас есть право.\n"
    "• Вопросы по оплате — /paysupport."
)


def paysupport(rt) -> str:
    text = ("🛟 <b>Помощь с оплатой</b>\n\nНапишите одним сообщением, что случилось, начав с команды, например:\n"
            "<code>/paysupport Списались звёзды, а Премиум не включился</code>\n"
            "Сообщение получит владелец бота и ответит вам здесь.\n\n"
            "Поддержка Telegram и @BotSupport с покупками в этом боте помочь не смогут — пишите сюда.")
    if rt.support_contact:
        text += f"\n\nИли напишите напрямую: {html.escape(rt.support_contact)}"
    return text

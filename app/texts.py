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
from app.services.platforms import SUPPORTED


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


def n_summaries(n: int) -> str:
    return plural(n, "конспект", "конспекта", "конспектов")


def n_downloads(n: int) -> str:
    return plural(n, "скачивание", "скачивания", "скачиваний")


def n_hd(n: int) -> str:
    return plural(n, "скачивание", "скачивания", "скачиваний") + " в HD"


def amounts(summaries: int | None, downloads: int | None) -> str:
    """«2 конспекта и 3 скачивания», «2 конспекта»; пусто, если оба 0."""
    parts = [f(n) for f, n in ((n_summaries, summaries), (n_downloads, downloads)) if n]
    return " и ".join(parts)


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


def day(dt: datetime, tz: str) -> str:
    """Только дата: 05.01."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"{dt.astimezone(ZoneInfo(tz)):%d.%m}"


def price(rt) -> str:
    """Цена месяца: в рублях (как привычно людям) и в звёздах, которыми платят."""
    return f"{rt.price_rub} ₽ в месяц ({rt.price_stars} ⭐)"


def year_saving(rt) -> int:
    """На сколько процентов год выгоднее помесячной оплаты."""
    full = rt.price_rub * 12
    return max(0, round((1 - rt.year_rub / full) * 100)) if full else 0


STARS_ONLY = "Оплата сейчас — только звёздами Telegram."


def week_offer(rt, until, tz: str) -> str:
    return (f"🔥 <b>Только для вас, один раз:</b> неделя Премиума за {rt.week_rub} ₽ ({rt.week_stars} ⭐) — "
            f"предложение действует до {when(until, tz)}. Без автопродления.")


def sale_offer(rt, until, tz: str) -> str:
    return (f"💥 <b>Скидка для вас:</b> Премиум за {rt.sale_rub} ₽ в месяц вместо {rt.price_rub} ₽ "
            f"({rt.sale_stars} ⭐) — до {when(until, tz)}. Цена сохранится и при продлении.")


def quality_label(q: str | None) -> str:
    return QUALITY_LABELS.get(q, q) if q else "любое"


# ---------- описание бота (экран до нажатия «Старт») ----------

BOT_DESCRIPTION = (
    "Пришлите ссылку на YouTube-видео и выберите, что нужно: конспект (главные идеи, выводы и таймкоды), "
    "текст видео или само видео в Telegram.\n\n"
    f"Скачиваю видео и с других площадок: {SUPPORTED}.\n\n"
    "Ещё умею раз в день присылать сводку новых видео с ваших каналов.\n\n"
    "Попробовать можно бесплатно. Нажмите «Старт»."
)
BOT_SHORT_DESCRIPTION = ("Конспекты YouTube-видео за пару минут, скачивание с YouTube, TikTok, Instagram, VK "
                         "и других площадок.")


# ---------- онбординг ----------

WHAT_I_DO = ("Пришлите ссылку на YouTube-видео — и выберите, что нужно: 📝 конспект (главные идеи, выводы "
             "и таймкоды), 📄 текст видео или ⬇️ само видео в Telegram. Видео с TikTok, Instagram, VK, RuTube и других "
             "площадок тоже скачаю.")


def _free_line(rt) -> str:
    free = amounts(rt.free_summaries, rt.free_downloads)
    if not free:
        return ""
    short = (f" Плюс {rt.short_free} {plural(rt.short_free, 'короткий ролик', 'коротких ролика', 'коротких роликов')} "
             "(рилсы, TikTok, Shorts) — они скачиваются сразу." if getattr(rt, "short_free", 0) else "")
    return f"\n\n<i>Бесплатно {every_days(rt.limit_days)}: {free}.{short}</i>"


def short_status(u: Usage) -> str:
    """Строка о коротких роликах для статуса тарифа."""
    if u.plan.key == "premium":
        return "⚡ Короткие ролики (до 5 минут) — без лимита, скачиваются сразу"
    if u.short is None:
        return ""
    used, total = u.short
    left = max(0, total - used)
    return (f"⚡ Короткие ролики скачиваются сразу: бесплатно ещё {left} из {total} за {period(u.window_days)}"
            + (", дальше — из лимита скачиваний" if left else " — дальше они тратят обычные скачивания"))


def gift_line(summaries: int, downloads: int, days: int | None, who: str = "Подарок от друга") -> str:
    """«🎁 Подарок: ещё 2 конспекта и 2 скачивания сверх лимита — действуют 30 дней.»"""
    gift = amounts(summaries, downloads)
    if not gift:
        return ""
    return f"\n🎁 <b>{who}:</b> ещё {gift} сверх бесплатного лимита" + (f" — действуют {n_days(days)}." if days else ".")


def _gift_line(rt, gift: bool | str) -> str:
    """gift: True — подарок от друга; строка — готовый текст подарка (рекламная ссылка, campaign_gift)."""
    if isinstance(gift, str):
        return gift
    return gift_line(rt.ref_friend_summaries, rt.ref_friend_downloads, rt.bonus_days) if gift else ""


def campaign_gift(rt, g, tz: str) -> str:
    """Подарок по рекламной ссылке (campaigns.Gift) — строки для приветствия."""
    text = gift_line(g.summaries, g.downloads, g.days, who="Подарок для вас")
    if g.premium_until:
        text += (f"\n⭐ <b>Премиум уже включён</b> — до {when(g.premium_until, tz)}: "
                 f"{amounts(rt.premium_summaries, rt.premium_downloads)} в неделю и видео в полном качестве. "
                 "Платить ничего не нужно, потом бот сам вернётся на бесплатный тариф.")
    return text


def welcome(rt, has_demo: bool, gift: bool | str = False) -> str:
    text = (
        "👋 <b>Здравствуйте!</b> Я помогаю с YouTube-видео: делаю конспект, который читается за пару минут, "
        "присылаю текст видео и скачиваю само видео прямо в Telegram.\n\n"
        "Лекция, интервью или подкаст на час → главные идеи, выводы и таймкоды: сразу понятно, о чём видео "
        "и стоит ли смотреть его целиком.\n\n"
    )
    text += ("Ещё скачиваю видео с TikTok, Instagram, VK, RuTube и других площадок, слежу за каналами "
             "и вашими плейлистами — подробнее в /help.\n\n")
    text += ("Нажмите «Показать пример» — он откроется сразу. Или пришлите ссылку на своё видео и выберите, что нужно."
             if has_demo else
             "Пришлите ссылку на любое YouTube-видео и выберите, что нужно: конспект, текст видео или скачать.")
    return text + _free_line(rt) + _gift_line(rt, gift)


def welcome_shared(rt, gift: bool | str = False) -> str:
    """Новичок открыл конспект, которым с ним поделились."""
    text = ("👆 <b>Этим конспектом с вами поделились.</b> Я делаю такие из любого YouTube-видео за пару минут: "
            "главные идеи, выводы и таймкоды. Ещё присылаю текст видео и скачиваю само видео прямо в Telegram.\n\n"
            "Пришлите ссылку на своё видео — в YouTube «Поделиться» → «Копировать ссылку».")
    return text + _free_line(rt) + _gift_line(rt, gift)


def invite_offer(rt) -> str:
    """Строка «пригласите друга» для сообщений о лимите; пусто, если программа выключена
    (/set ref_bonus_summaries 0 и /set ref_bonus_downloads 0)."""
    bonus = amounts(rt.ref_bonus_summaries, rt.ref_bonus_downloads)
    if not bonus:
        return ""
    return (f"🎁 <b>Или бесплатно:</b> пригласите друга — когда он начнёт пользоваться ботом, вам "
            f"{bonus} сверх лимита. Ссылка — кнопкой ниже или в /invite.")


WELCOME_BACK = ("С возвращением. Пришлите ссылку на видео (YouTube, TikTok, Instagram, VK и другие), канал или свой "
                "плейлист.\n\n{status}\n\nВсе возможности — /help")

DEMO_INTRO = (
    "👆 <b>Это пример.</b> Такой же конспект я сделаю почти по любому видео с речью: лекция, интервью, подкаст, обзор.\n\n"
    "Попробуйте прямо в нём:\n"
    "• нажмите на любую идею — откроются подробности и таймкод;\n"
    "• «⚡ Коротко» под конспектом — суть за полминуты.\n\n"
    "Теперь ваше видео: в YouTube нажмите «Поделиться» → «Копировать ссылку» и вставьте ссылку сюда."
)

def need_link(had_link: bool = False, bot_username: str = "") -> str:
    """Ответ на сообщение без подходящей ссылки: что бот умеет — всё, что есть сейчас."""
    head = ("🤔 Эту ссылку я не узнаю — проверьте, что она целая и ведёт на видео." if had_link
            else "🤔 Не нашёл в сообщении ссылку, с которой умею работать.")
    text = (f"{head}\n\n<b>Что я умею</b> — просто пришлите ссылку:\n"
            "• <b>YouTube-видео</b> — 📝 конспект (главные мысли и таймкоды), 📄 текст видео или ⬇️ видео и звук;\n"
            f"• <b>видео с других площадок</b> — 📝 конспект, 📄 текст или ⬇️ скачаю: {SUPPORTED};\n"
            "• <b>файл, звук, голосовое или кружок</b> — пришлите или перешлите сюда: распознаю речь, "
            "сделаю текст и конспект;\n"
            "• <b>статья на сайте, пост в X или Telegram-канале</b> — пришлите ссылку; <b>документ</b> (PDF, Word, TXT) "
            "или <b>длинный пост</b> — пришлите или перешлите: сделаю 📝 конспект текста;\n"
            "• <b>YouTube-канал</b> — буду каждый день присылать сводку его новых видео (/channels);\n"
            "• <b>свой плейлист YouTube</b> — всё, что вы в него добавите, пришлю сам: конспектом или файлом "
            "(/playlists).\n\n"
            "Можно переслать сюда пост со ссылкой — найду её и внутри текста.")
    if bot_username:
        text += f"\nВ любом чате: напишите @{bot_username} и ссылку — пришлю конспект или видео прямо туда."
    return text + "\n\nВсе команды — /help"


NEED_LINK = need_link()


def ext_card(platform_name: str, url: str, title: str | None = None, author: str | None = None) -> str:
    """Карточка видео с RuTube, VK или Instagram: что это за видео и что с ним можно сделать."""
    head = f"🎬 <b>{html.escape(title[:200])}</b>" if title else f"🎬 <b>Видео · {platform_name}</b>"
    sub = " · ".join(x for x in (html.escape(author[:80]) if author else "", platform_name) if x)
    return (f"{head}\n<i>{sub}</i>\n{html.escape(url)}\n\n"
            "📝 Конспект или 📄 текст видео — распознаю речь, или ⬇️ скачаю видео или только звук.")


def file_card(kind: str, title: str, duration: int | None = None) -> str:
    """Карточка файла, звука или голосового, присланного боту."""
    length = ""
    if duration:
        m, s = divmod(int(duration), 60)
        length = f" · {m // 60}:{m % 60:02d}:{s:02d}" if m >= 60 else f" · {m}:{s:02d}"
    return (f"{kind} <b>{html.escape(title[:200])}</b>{length}\n\n"
            "Распознаю речь: 📝 конспект — главные мысли с таймкодами, 📄 текст — дословно.")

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
    if (lim := u.limit("summary")) is not None:
        kind = "Бесплатных конспектов" if u.plan.key == "free" else "Конспектов"
        text += f"\n\n<i>{kind} осталось: {u.left('summary')} из {lim}"
        if u.reset_at:
            text += f" — до {when(u.reset_at, tz)}"
        if bonus := u.bonus_left("summary"):
            text += f", и ещё бонусы: {n_summaries(bonus)}"
        text += ". Разборы частей этого видео лимит не тратят.</i>"
    return text


# ---------- инструкция маркетолога (app/bot/marketing.py) ----------

def marketer_guide(bot_name: str | None, rt, caps) -> str:
    per = every_days(rt.limit_days)
    free = amounts(rt.free_summaries, rt.free_downloads)
    premium = amounts(rt.premium_summaries, rt.premium_downloads)
    return (
        f"📣 <b>Вы — маркетолог бота{f' «{html.escape(bot_name)}»' if bot_name else ''}</b>\n\n"
        "Вы делаете ссылки на бота для рекламы. По каждой видно, сколько людей пришло, сколько пользуется и сколько "
        "заплатило. К ссылке можно добавить подарок для новичков.\n\n"
        "<b>Как сделать ссылку</b>\n"
        "1. Откройте /marketing и нажмите «➕ Новая ссылка».\n"
        "2. Напишите, где её разместите: «Канал Ивана», «VK реклама, январь».\n"
        "3. Выберите подарок кнопками ➖ ➕ или вариант «Только считать».\n"
        "4. Нажмите «✅ Создать ссылку» и скопируйте её в рекламу.\n\n"
        "<b>Какие бывают подарки</b>\n"
        f"• 📝 <b>Конспекты</b> и ⬇️ <b>скачивания</b> — сверх бесплатных ({per}: {free}). Срок — сколько дней они "
        "действуют.\n"
        f"• ⭐ <b>Премиум на несколько дней</b> — пробный период: {premium} за {period(rt.limit_days)}, видео в полном "
        "качестве, без очереди. Потом бот сам возвращается на бесплатный тариф, деньги не списываются.\n"
        "Подарки можно сочетать. Их получает только тот, кто раньше не запускал бота, и только один раз.\n\n"
        "<b>Одно место — одна ссылка</b>\n"
        "Для каждого канала, блогера и объявления делайте свою, иначе не понять, что сработало. Кнопка «🔁 Такая же для "
        "другого места» повторит подарок.\n\n"
        "<b>UTM-метки</b>\n"
        "Telegram не передаёт боту метки из адреса, поэтому utm_source в конце ссылки не сработает. Их заменяет наша "
        "ссылка. Есть готовые метки — пришлите их вместо названия, например "
        "<code>utm_source=vk&amp;utm_medium=cpc&amp;utm_campaign=ny</code>, и ссылка будет названа по ним.\n\n"
        "<b>Как смотреть результат — /links</b>\n"
        "«пришли 120 → пользуются 80 → оплатили 5»:\n"
        "• <b>пришли</b> — новые люди, которые нажали «Старт». Кто уже был в боте, не считается;\n"
        "• <b>пользуются</b> — сделали хотя бы один конспект или скачивание;\n"
        "• <b>оплатили</b> — купили Премиум.\n"
        "Много пришло, но мало пользуется — реклама обещает не то, что делает бот. Сравнивайте ссылки по оплатам, "
        "а не по числу пришедших.\n\n"
        "<b>Перед запуском и после</b>\n"
        "• «👁 Как увидит новичок» покажет приветствие с подарком — проверьте его до рекламы.\n"
        "• Акция закончилась — нажмите «⏸ Выключить подарки». Ссылка продолжит работать и считать людей.\n"
        "• Название видно в адресе ссылки латиницей: не пишите туда лишнего, например цену размещения.\n\n"
        f"<b>Ваши пределы на одного новичка:</b> Премиум до {n_days(caps.premium_days)}, "
        f"{n_summaries(caps.summaries)}, {n_downloads(caps.downloads)}. Нужно больше — попросите владельца бота. "
        "О каждой новой ссылке он получает сообщение."
    )


# ---------- «уже чиню — пришлю сам» (app/repair.py) ----------

# задача → (что займёт больше времени, что пришлю)
REPAIR_WHAT = {"process_youtube": ("Конспект", "конспект"), "make_transcript": ("Расшифровка", "текст"),
               "download_video": ("Скачивание", "файл"), "deep_dive": ("Разбор части", "разбор")}
REPAIR_FAILED = ("❌ Починить пока не получилось — владелец бота об этом знает. Попробуйте прислать то же самое "
                 "через день-два. Лимит не потрачен.")


def _in(minutes: int) -> str:
    return f"{minutes // 60} ч" if minutes >= 60 else f"{minutes} мин"


def repairing(task: str, delay: int | None, restart: bool = False) -> str:
    """Сбой по нашей вине: человеку ничего делать не нужно. delay — через сколько минут следующая попытка."""
    what, send = REPAIR_WHAT[task]
    if restart:
        return (f"🔄 <b>Бот обновляется.</b>\nЗакончу сразу после обновления и пришлю {send} сюда сам — "
                "присылать ещё раз не нужно.")
    when_ = f"Следующая попытка — через {_in(delay)}." if delay else f"Пришлю {send} сразу, как исправлю."
    return (f"🛠 <b>Техническая заминка — уже чиню.</b>\n{what} займёт больше времени, чем обычно. Пришлю {send} "
            f"сюда сам: ждать в чате и присылать ещё раз не нужно.\n\n"
            f"<i>{when_} Лимит спишется один раз — когда всё получится.</i>")


def gave_up(task: str) -> str:
    return (f"😔 Пробовал несколько раз, но {REPAIR_WHAT[task][1]} прислать пока не получается. "
            "Что случилось — в сообщении, на которое отвечаю. Лимит не потрачен.")


# ---------- лимиты ----------

_DENIED = {
    "summary": ("Бесплатные конспекты", "Конспекты",
                "Готовые конспекты по-прежнему открываются в /library, разборы их частей — без лимита."),
    "download": ("Бесплатные скачивания", "Скачивания",
                 "Видео, которые вы уже скачивали, можно скачать снова — в другом качестве или только звук."),
    "transcript": ("Тексты видео", "Тексты видео", "Уже полученные тексты можно запросить снова."),
}


def premium_offer(rt, per: str) -> str:
    plan = amounts(rt.premium_summaries, rt.premium_downloads)
    return (f"⭐ <b>Если нужно больше</b> — Премиум: {plan} на {per}, короткие видео без лимита, видео в полном "
            f"качестве, без очереди. {price(rt)}, отключить можно в любой момент.")


def limit_denied(d: Denied, rt, tz: str) -> str:
    per = period(d.window_days)
    free_title, title, still = _DENIED[d.bucket]
    if d.limit == 0:
        text = f"На тарифе «{d.plan.title}» это недоступно."
    else:
        what = free_title if d.plan.key == "free" else title
        text = f"⏳ <b>{what} на {per} закончились</b>"
        # сколько всего текстов видео, не говорим — только что закончились
        text += "." if d.bucket == "transcript" else f" — использовано {d.used} из {d.limit}."
        text += f"\n\n{still}"
        if d.reset_at:
            text += f"\n\nНовые появятся {when(d.reset_at, tz)} — я напишу."
        if d.plan.key != "free":
            text += ("\n\nЕсли такого объёма вам регулярно не хватает, напишите об этом в /paysupport — "
                     "это поможет настроить тарифы.")
    if d.plan.key == "free":
        if d.premium_ended_at:
            text = f"ℹ️ Ваш Премиум закончился {when(d.premium_ended_at, tz)}.\n\n" + text
        text += "\n\n" + premium_offer(rt, per)
    if d.limit and d.bucket != "transcript" and (offer := invite_offer(rt)):
        text += "\n\n" + offer
    return text


def limits_refreshed(plan: Plan, rt) -> str:
    return (f"🔄 <b>Лимиты обновились.</b> Снова доступно: {amounts(plan.summaries, plan.downloads)} "
            f"на {period(rt.limit_days)}.\n\n"
            "Пришлите ссылку на видео. А что нового вышло на ваших каналах — покажет /digest.")


def quality_capped(plan: Plan, rt) -> str:
    q = quality_label(plan.max_quality)
    return (f"💎 На бесплатном тарифе видео скачивается в качестве до {q}. "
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

def bonus_status(u: Usage, tz: str) -> str:
    """«3 конспекта (до 05.01) и 2 скачивания»; пусто, если бонусов нет."""
    parts = []
    for bucket, fmt in (("summary", n_summaries), ("download", n_downloads), ("hd", n_hd)):
        if n := u.bonus_left(bucket):
            exp = u.bonus_expires.get(bucket)
            parts.append(fmt(n) + (f" (ближайшие сгорят {day(exp, tz)})" if exp else ""))
    return " и ".join(parts)


def plan_status(u: Usage, sub, tz: str) -> str:
    if u.plan.key == "owner":
        return "👑 Тариф: владелец, без ограничений"
    line = f"{'⭐' if u.plan.key == 'premium' else '🆓'} Тариф: <b>{u.plan.title}</b>"
    if u.plan.key == "premium" and sub:
        line += f" до {when(sub.expires_at, tz)}" + (" (автопродление)" if sub.auto_renew else "")
    line += (f"\nЗа {period(u.window_days)}: конспекты {u.used['summary']} из {u.limit('summary')}, "
             f"скачивания {u.used['download']} из {u.limit('download')}")
    if u.reset_at:
        line += f" · обновятся {when(u.reset_at, tz)}"
    if short := short_status(u):
        line += f"\n{short}"
    if bonus := bonus_status(u, tz):
        line += f"\n🎁 Бонусы сверх лимита: {bonus}"
    return line


def premium_pitch(rt, u: Usage, sub, tz: str, stronger_model: bool = False, card: str | None = None,
                  offers: dict | None = None) -> str:
    per = period(rt.limit_days)
    rows = [
        (f"конспекты на {per}", f"{rt.free_summaries}", f"{rt.premium_summaries}"),
        (f"скачивания на {per}", f"{rt.free_downloads}", f"{rt.premium_downloads}"),
        ("качество видео", f"до {quality_label(rt.free_quality)}", "полное"),
        ("каналы в сводке", f"{rt.free_channels}", f"{rt.premium_channels}"),
        ("плейлисты для автозагрузки", f"{rt.playlists_free}", f"{rt.playlists_premium}"),
        ("проверка плейлистов", f"раз в {rt.playlist_minutes_free} мин", f"раз в {rt.playlist_minutes_premium} мин"),
    ]
    table = "\n".join(f"• {name}: {free} → <b>{prem}</b>" for name, free, prem in rows)
    table += "\n• короткие видео (до 5 минут: Reels, Shorts, TikTok) — скачивание без лимита"
    table += "\n• тексты видео — с запасом\n• без очереди, когда бот загружен"
    if stronger_model:
        table += "\n• конспекты пишет более сильная модель"
    text = (f"⭐ <b>Премиум — от {rt.price_rub} ₽ в месяц</b>\n\n"
            f"Что меняется:\n{table}\n\n"
            "Разборы частей видео и повторные конспекты — без лимита.\n\n")
    if u.plan.key == "premium" and sub:
        text += plan_status(u, sub, tz)
        if sub.auto_renew:
            text += ("\n\nПодписка продлевается автоматически раз в 30 дней. Отключить можно кнопкой ниже — "
                     "доступ останется до конца оплаченного срока.")
        return text
    offers = offers or {}
    text += "<b>Цены:</b>\n"
    text += (f"• месяц — {rt.price_rub} ₽ ({rt.price_stars} ⭐), продлевается сам раз в 30 дней, отключить можно "
             "в любой момент — доступ останется до конца оплаченного срока;\n")
    saving = year_saving(rt)
    text += f"• год — {rt.year_rub} ₽ ({rt.year_stars} ⭐)" + (f", на {saving}% выгоднее" if saving else "") + \
        ", разовый платёж.\n\n"
    if "week" in offers:
        text += week_offer(rt, offers["week"], tz) + "\n\n"
    if "sale" in offers:
        text += sale_offer(rt, offers["sale"], tz) + "\n\n"
    if card:
        text += f"Оплата — звёздами Telegram или банковской картой ({card}, разовый платёж без автопродления)."
    else:
        text += STARS_ONLY
    if rt.stars_help:
        text += f" {html.escape(rt.stars_help)}"
    text += " Если звёзд не хватает, Telegram предложит купить их прямо при оплате.\n\n"
    if free := amounts(rt.free_summaries, rt.free_downloads):
        text += f"<i>Бесплатный тариф остаётся: {free} {every_days(rt.limit_days)}.</i>\n\n"
    return text + plan_status(u, sub, tz)


def payment_thanks(sub, rt, tz: str) -> str:
    text = (f"✅ <b>Премиум подключён</b> до {when(sub.expires_at, tz)}. Спасибо за поддержку.\n\n"
            f"Лимиты уже обновлены: {amounts(rt.premium_summaries, rt.premium_downloads)} на {period(rt.limit_days)}, "
            "видео в полном качестве, "
            f"каналов в сводке — до {rt.premium_channels}.\n\n"
            "Если остановились на какой-то ссылке — пришлите её ещё раз. Можно сразу несколько, до 10 в одном сообщении.")
    if sub.auto_renew:
        text += ("\n\n<i>Подписка продлится автоматически через 30 дней. "
                 "Отключить — /premium, вопросы по оплате — /paysupport.</i>")
    return text


TERMS = (
    "📄 <b>Условия</b>\n\n"
    "• Бот делает конспекты видео с помощью нейросети и присылает их текст. Конспект может содержать неточности — "
    "важное сверяйте с видео.\n"
    "• Премиум — подписка на 30 дней, оплачивается звёздами Telegram и продлевается автоматически, "
    "пока вы её не отключите (в /premium или в Telegram: Настройки → Мои звёзды).\n"
    "• Премиум на год и на неделю (по особому предложению) — разовый платёж, без автопродления.\n"
    "• После отключения Премиум действует до конца оплаченного срока.\n"
    "• Если в /premium есть оплата картой — это разовый платёж, без автопродления; чек присылает платёжный сервис.\n"
    "• Email спрашиваем только для чека и передаём платёжному сервису. Рассылок по нему нет; сменить или удалить его можно"
    " кнопкой «Чек на другой email» под счётом.\n"
    "• Возврат: напишите в /paysupport в течение 3 дней после списания — вернём звёзды или деньги на карту, "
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

"""Инлайн-кнопки. callback_data ≤ 64 байт:
s:<vid>                — конспект (если уже есть у человека — открыть)
tr:<vid>               — текст видео
chx:<vid>              — другие видео канала этого видео
dl:<vid>:<q|d>:<a|d>   — скачать (d = по умолчанию)
pick:<vid>             — выбрать качество
q:<vid>:<q>            — выбрано качество → выбор дорожки или сразу скачивание
set:q:<q> / set:a:<a>  — настройки по умолчанию
"""
from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup

from app.services.downloader import AUDIO_DEFAULTS, QUALITY_LABELS, AudioTrack, human_size


def _ext(video_id: str) -> bool:
    """Не YouTube (другая площадка или файл): нет «Ещё видео канала» и «Следить за каналом»."""
    return video_id.startswith(".")


def _file(video_id: str) -> bool:
    """Файл, присланный боту, или текст (статья, пост, документ): скачивать нечего."""
    return video_id[:2] in (".u", ".a", ".m", ".e")


def video_actions(video_id: str, dl, extras=()) -> InlineKeyboardMarkup:
    if _file(video_id):
        return file_card(video_id)
    main, more = _dl_buttons(video_id, dl, extras)
    tail = [B(text="🎚 Другое качество", callback_data=f"pick:{video_id}")]
    if not _ext(video_id):
        tail.append(channel_button(video_id))
    return InlineKeyboardMarkup(inline_keyboard=[[main], *more, tail])


def stop_waiting(job_id: int) -> InlineKeyboardMarkup:
    """Под «🛠 уже чиню»: если результат больше не нужен."""
    return InlineKeyboardMarkup(inline_keyboard=[[B(text="✖️ Не ждать", callback_data=f"rx:{job_id}")]])


def file_card(video_id: str) -> InlineKeyboardMarkup:
    """Файл, звук или голосовое, присланные боту: конспект или текст (по речи)."""
    return InlineKeyboardMarkup(inline_keyboard=[[B(text="📝 Конспект", callback_data=f"s:{video_id}"),
                                                  B(text="📄 Текст", callback_data=f"tr:{video_id}")]])


def invite_button(text: str = "🎁 Пригласить ещё друзей") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[B(text=text, callback_data="inv")]])


def share_nudge(summary_share: str | None, bonuses: bool) -> InlineKeyboardMarkup:
    rows = []
    if summary_share:
        rows.append([B(text="📤 Отправить этот конспект другу", url=summary_share)])
    rows.append([B(text="🎁 Пригласить друзей — получить бонусы" if bonuses else "🔗 Моя ссылка на бота",
                   callback_data="inv")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- сообщения в чужих чатах (inline-режим и гостевой режим) ----------
# ig:s:<vid> — конспект, ig:d:<vid> — скачать; нажатие приходит с inline_message_id, без самого сообщения

def _open_bot(url: str | None, text: str = "🤖 Открыть бота") -> list[B]:
    return [B(text=text, url=url)] if url else []


def inline_wait(open_url: str | None) -> InlineKeyboardMarkup:
    """Пока задача работает. Кнопка нужна обязательно: без неё Telegram не даст править отправленное сообщение."""
    return InlineKeyboardMarkup(inline_keyboard=[[B(text="⏳ Готовлю…", callback_data="noop"), *_open_bot(open_url)]])


def inline_card(video_id: str, dl_label: str, open_url: str | None) -> InlineKeyboardMarkup:
    rows = [[B(text="📝 Конспект", callback_data=f"ig:s:{video_id}")],
            [B(text=f"⬇️ Скачать {dl_label}", callback_data=f"ig:d:{video_id}")]]
    if open_url:
        rows.append(_open_bot(open_url, "🤖 Открыть в боте"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def inline_summary(video_id: str, open_url: str | None) -> InlineKeyboardMarkup:
    """Под конспектом в чужом чате. «Видео сюда» не заменяет конспект, а открывает выбор «@бот ссылка»:
    видео придёт отдельным сообщением."""
    rows = [_open_bot(open_url, "📖 Открыть в боте — подробности и разборы")] if open_url else []
    rows.append([B(text="⬇️ Видео сюда", switch_inline_query_current_chat=f"https://youtu.be/{video_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def inline_video(video_id: str, open_url: str | None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        B(text="📝 Конспект сюда", switch_inline_query_current_chat=f"https://youtu.be/{video_id}"),
        *_open_bot(open_url)]])


def upsell(rt) -> InlineKeyboardMarkup:
    """Кнопка «Премиум» под сообщениями о лимитах."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        B(text=f"⭐ Премиум — {rt.price_rub} ₽/мес", callback_data="prem")]])


PREMIUM_MARK = "💎"   # качество только для Премиума: нажатие объяснит и предложит Премиум
HD_GIFT_MARK = "🎁"   # выше потолка тарифа, но есть бонус «скачивание в HD»


def _quality_buttons(video_id: str, sizes: dict[str, int], limit: int, max_quality: str | None, part: int | None,
                     hd: bool, data, cached=()) -> list[list[B]]:
    order = ["360", "480", "720", "1080", "best"]
    rows, row = [], []
    for q in ("360", "480", "720", "1080", "best", "audio"):
        if q not in sizes:
            continue
        size = sizes[q]
        if size > limit:
            continue  # такой файл Telegram не примет даже частями — и показывать нечего
        label = QUALITY_LABELS[q] if q != "audio" else f"🎧 {QUALITY_LABELS[q]}"
        text = label + (f" · ~{human_size(size)}" if size else "")
        above = max_quality in order and q in order and order.index(q) > order.index(max_quality)
        if above and hd and order.index(q) <= order.index("1080"):
            text = f"{HD_GIFT_MARK} {text}"
        elif above:
            text = f"{PREMIUM_MARK} {label}"
        elif q in cached:
            text = f"⚡ {text}"
        elif part and size > part:
            text = "✂️ " + text
        row.append(B(text=text, callback_data=data(q)))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return rows


def quality_picker(video_id: str, sizes: dict[str, int], limit: int,
                   max_quality: str | None = None, part: int | None = None, hd: bool = False) -> InlineKeyboardMarkup:
    """limit — сколько бот вообще может отправить; part — сколько помещается в один файл (больше — придёт частями).
    max_quality — потолок тарифа: качества выше помечены 💎 (нажатие объяснит про Премиум), а если есть бонус
    «скачивание в HD» — 🎁."""
    return InlineKeyboardMarkup(inline_keyboard=_quality_buttons(
        video_id, sizes, limit, max_quality, part, hd, lambda q: f"q:{video_id}:{q}"))


def ext_qualities(video_id: str, sizes: dict[str, int], limit: int, max_quality: str | None, part: int | None,
                  hd: bool = False, cached=()) -> InlineKeyboardMarkup:
    """Видео с других площадок, когда размеры уже известны: конспект и текст, а под ними все качества сразу."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [B(text="📝 Конспект", callback_data=f"s:{video_id}"), B(text="📄 Текст видео", callback_data=f"tr:{video_id}")],
        *_quality_buttons(video_id, sizes, limit, max_quality, part, hd, lambda q: f"dl:{video_id}:{q}:orig", cached)])


def audio_picker(video_id: str, quality: str, tracks: list[AudioTrack]) -> InlineKeyboardMarkup:
    rows = [[B(text=("⭐ " if t.is_original else "") + f"{t.name} ({t.lang})",
               callback_data=f"dl:{video_id}:{quality}:{t.lang[:12]}")] for t in tracks[:12]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


DIGEST_HOURS = [7, 9, 12, 18, 21]


def settings_kb(quality: str, audio: str, hour: int | None = None) -> InlineKeyboardMarkup:
    def mark(cur, val, text):
        return ("✅ " if cur == val else "") + text
    qs = [B(text=mark(quality, q, QUALITY_LABELS[q]), callback_data=f"set:q:{q}") for q in QUALITY_LABELS]
    au = [B(text=mark(audio, a, t), callback_data=f"set:a:{a}") for a, t in AUDIO_DEFAULTS.items()]
    hs = [B(text=mark(hour, h, f"{h:02d}:00"), callback_data=f"set:h:{h}") for h in DIGEST_HOURS]
    hs.append(B(text=mark(hour, None, "Выкл"), callback_data="set:h:off"))
    return InlineKeyboardMarkup(inline_keyboard=[qs[:3], qs[3:], au, hs[:3], hs[3:]])


def settings_text(quality: str, audio: str, hour: int | None = None, tz: str = "Europe/Moscow") -> str:
    digest = f"каждый день в <b>{hour:02d}:00</b> ({tz})" if hour is not None else "<b>выключена</b>"
    return ("⚙️ <b>Настройки</b>\n\n"
            f"⬇️ Качество по умолчанию: <b>{QUALITY_LABELS.get(quality, quality)}</b>\n"
            f"🎧 Аудиодорожка: <b>{AUDIO_DEFAULTS.get(audio, audio)}</b>\n"
            f"📬 Сводка новых видео: {digest}\n\n"
            "Качество и дорожку использует кнопка «⬇️ Скачать»; разовый выбор — «🎚 Выбрать качество». "
            "Если нужной дорожки в видео нет, будет оригинальная. Сводку можно запросить в любой момент — /digest.")



def _dl_buttons(video_id: str, dl, extras=()) -> tuple[B, list[list[B]]]:
    """dl — вариант по умолчанию (app.downloads.DlOption): «⬇️ Скачать 720p · ~85 МБ», а если такой файл уже
    есть в Telegram — «⚡ Скачать …». Кнопка скачивания всегда на всю ширину: в половине строки размер не влезал.
    extras — готовые файлы в другом качестве: «⚡ 1080p · 210 МБ — сразу»."""
    main = B(text=f"{dl.icon} Скачать {dl.label()}", callback_data=f"dl:{video_id}:d:d")
    more = [[B(text=f"⚡ {o.label()} — сразу", callback_data=f"dl:{video_id}:{o.quality}:{o.audio[:12]}")]
            for o in extras]
    return main, more


def ext_card(video_id: str, dl, extras=()) -> InlineKeyboardMarkup:
    """Видео с RuTube, VK, Instagram, TikTok…: конспект и текст (по речи — субтитров там нет) и скачивание."""
    main, more = _dl_buttons(video_id, dl, extras)
    rows = [[B(text="📝 Конспект", callback_data=f"s:{video_id}"),
             B(text="📄 Текст видео", callback_data=f"tr:{video_id}")], [main], *more]
    tail = [B(text="🎚 Другое качество", callback_data=f"pick:{video_id}")]
    if dl.quality != "audio":
        tail.insert(0, B(text="🎧 Только звук", callback_data=f"dl:{video_id}:audio:orig"))
    rows.append(tail)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def channel_button(video_id: str) -> B:
    """Следующий шаг после видео: список других видео этого канала."""
    return B(text="📺 Ещё видео канала", callback_data=f"chx:{video_id}")


COMPARE_TEXT = "🧪 Сравнить модели"


def video_card(video_id: str, dl, extras=(), has_summary: bool = False,
               from_library: bool = False, compare: bool = False) -> InlineKeyboardMarkup:
    """Что сделать с видео: конспект, текст видео или скачать. Показывается на каждую присланную ссылку
    и в карточке видео из библиотеки."""
    main, more = _dl_buttons(video_id, dl, extras)
    rows = [
        [B(text="📝 Открыть конспект" if has_summary else "📝 Конспект", callback_data=f"s:{video_id}"),
         B(text="📄 Текст видео", callback_data=f"tr:{video_id}")],
        [main],
        *more,
        [B(text="🎚 Другое качество", callback_data=f"pick:{video_id}"), channel_button(video_id)],
        [B(text="➕ Следить за каналом", callback_data=f"fv:{video_id}")],
    ]
    if compare:  # только владельцу: один и тот же конспект от каждой модели из /models
        rows.insert(1, [B(text=COMPARE_TEXT, callback_data=f"s3:{video_id}")])
    if from_library:
        rows.append([B(text="📚 К библиотеке", callback_data="lib:a:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def after_transcript(video_id: str, dl, has_summary: bool = False, media: bool = True) -> InlineKeyboardMarkup:
    """Под текстом видео — что ещё можно сделать с этим видео (уже без лимита). media=False — это текст (пост X)."""
    first = [B(text="📝 Открыть конспект" if has_summary else "📝 Конспект", callback_data=f"s:{video_id}")]
    if not _ext(video_id):
        first.append(channel_button(video_id))
    rows = [first]
    if media and not _file(video_id):
        rows.append([_dl_buttons(video_id, dl)[0]])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def after_video(video_id: str) -> InlineKeyboardMarkup:
    """Под скачанным видео: конспект этого видео и другие видео канала (у YouTube)."""
    row = [B(text="📝 Конспект", callback_data=f"s:{video_id}")]
    if not _ext(video_id):
        row.append(channel_button(video_id))
    return InlineKeyboardMarkup(inline_keyboard=[row])


def summary_actions(video_id: str, dl, extras=(), share: str | None = None,
                    compare: bool = False, text: bool = False) -> InlineKeyboardMarkup:
    """Под конспектом. share — ссылка t.me/share с личной ссылкой на конспект (кнопка «Поделиться»).
    text — конспект текста (статья, пост, документ, пост X без видео): ни скачивания, ни частей по таймкодам."""
    main, more = _dl_buttons(video_id, dl, extras)
    last = [B(text="📚 Библиотека", callback_data="lib:a:0")]
    if share:
        last.insert(0, B(text="📤 Поделиться", url=share))
    if text:
        return InlineKeyboardMarkup(inline_keyboard=[
            [B(text="⚡ Коротко", callback_data=f"sh:{video_id}"), B(text="📄 Весь текст", callback_data=f"tr:{video_id}")],
            last])
    text_btn = B(text="📄 Текст видео", callback_data=f"tr:{video_id}")
    rows = [[B(text="⚡ Коротко", callback_data=f"sh:{video_id}"),
             B(text="🔍 Подробнее о части", callback_data=f"dp:{video_id}")]]
    if _file(video_id):                     # файл и так в чате — скачивать нечего
        rows.append([text_btn])
    else:
        rows += [[main], *more, [B(text="🎚 Другое качество", callback_data=f"pick:{video_id}"), text_btn]]
    if not _ext(video_id):
        rows.append([channel_button(video_id), B(text="➕ Следить за каналом", callback_data=f"fv:{video_id}")])
    rows.append(last)
    if compare:
        rows.append([B(text=COMPARE_TEXT, callback_data=f"s3:{video_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sections_picker(video_id: str, sections: list[dict]) -> InlineKeyboardMarkup:
    from app.render import ts
    rows = [[B(text=f"🔍 {i + 1}. {s['title'][:40]} · {ts(s['start'])}", callback_data=f"dd:{video_id}:{i}")]
            for i, s in enumerate(sections[:20])]
    return InlineKeyboardMarkup(inline_keyboard=rows)



# ---------- меню под полем ввода (кнопка справа от строки ввода) ----------

MENU = {   # надпись на кнопке → раздел
    "📚 Библиотека": "library",
    "📰 Что нового": "digest",
    "📺 Каналы": "channels",
    "📋 Плейлисты": "playlists",
    "⭐ Премиум": "premium",
    "⚙️ Настройки": "settings",
    "❓ Помощь": "help",
}
MENU_TEXTS = tuple(MENU)


def main_menu(app_url: str | None = None):
    """Основные разделы — постоянное меню под полем ввода; скрывается и открывается кнопкой справа от строки ввода.
    app_url — ссылка на приложение (Mini App): тогда первой строкой — «📱 Открыть приложение»."""
    from aiogram.types import KeyboardButton as K, ReplyKeyboardMarkup, WebAppInfo
    rows = [[K(text="📚 Библиотека"), K(text="📰 Что нового")],
            [K(text="📺 Каналы"), K(text="📋 Плейлисты")],
            [K(text="⭐ Премиум"), K(text="⚙️ Настройки"), K(text="❓ Помощь")]]
    if app_url:
        rows.insert(0, [K(text="📱 Открыть приложение", web_app=WebAppInfo(url=app_url))])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=False,
                               input_field_placeholder="Ссылка на видео, канал или плейлист")

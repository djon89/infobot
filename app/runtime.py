"""Настройки, которые владелец меняет прямо в боте (/admin, /set) — без сервера и перезапуска.

Хранятся в таблице bot_meta с префиксом «cfg:». Если значение не задано — берётся из .env (Settings).
Читаются из базы при каждом обращении: бот и воркеры — разные процессы, а запрос копеечный.
"""
import re
from dataclasses import dataclass

from sqlalchemy import select

from app.config import Settings
from app.db.models import BotMeta

PREFIX = "cfg:"
ALLOW_PREFIX = "allow:"  # кого пускать в закрытый бот, кроме ALLOWLIST_IDS из .env — владелец добавляет командой /allow
MARKETER_PREFIX = "marketer:"  # маркетологи: рекламные ссылки и подарки (команда /marketer)
TESTER_PREFIX = "tester:"  # тестовые аккаунты владельца: конспекты им делает модель владельца (команда /tester)
QUALITY_CAPS = ("360", "480", "720", "1080", "best")


@dataclass(frozen=True)
class Opt:
    kind: str            # int | choice | video | text | models | model
    title: str
    lo: int = 0
    hi: int = 100000
    choices: tuple = ()


OPTIONS: dict[str, Opt] = {
    "access_mode": Opt("choice", "Кто может пользоваться ботом", choices=("public", "allowlist")),
    "limit_days": Opt("int", "Длина окна лимитов, дней", 1, 60),
    "free_summaries": Opt("int", "Бесплатно: конспектов за окно", 0, 1000),
    "free_downloads": Opt("int", "Бесплатно: скачиваний за окно", 0, 1000),
    "free_transcripts": Opt("int", "Бесплатно: текстов видео за окно (пользователю не показываем)", 0, 1000),
    "free_quality": Opt("choice", "Бесплатно: максимум качества", choices=QUALITY_CAPS),
    "free_channels": Opt("int", "Бесплатно: каналов", 0, 5000),
    "premium_summaries": Opt("int", "Премиум: конспектов за окно", 1, 10000),
    "premium_downloads": Opt("int", "Премиум: скачиваний за окно", 1, 10000),
    "premium_transcripts": Opt("int", "Премиум: текстов видео за окно", 1, 10000),
    "premium_channels": Opt("int", "Премиум: каналов", 1, 5000),
    "bonus_days": Opt("int", "Сколько дней живут бонусы (приглашения, подарки)", 1, 365),
    "playlists_free": Opt("int", "Бесплатно: плейлистов для автозагрузки", 0, 100),
    "playlists_premium": Opt("int", "Премиум: плейлистов для автозагрузки", 0, 100),
    "playlist_minutes_free": Opt("int", "Бесплатно: проверять плейлист раз в N минут", 1, 1440),
    "playlist_minutes_premium": Opt("int", "Премиум: проверять плейлист раз в N минут", 1, 1440),
    "price_stars": Opt("int", "Цена Премиума, звёзд за 30 дней (подписка)", 1, 10000),
    "price_rub": Opt("int", "Цена Премиума в рублях за 30 дней (столько спишется при оплате картой)", 1, 1000000),
    "sale_stars": Opt("int", "Месяц со скидкой (особое предложение), звёзд", 1, 10000),
    "sale_rub": Opt("int", "Месяц со скидкой, рублей (и при оплате картой)", 1, 1000000),
    "week_stars": Opt("int", "Неделя по предложению «один раз», звёзд", 1, 10000),
    "week_rub": Opt("int", "Неделя по предложению, рублей (и при оплате картой)", 1, 1000000),
    "year_stars": Opt("int", "Год, звёзд (разовый платёж)", 1, 100000),
    "year_rub": Opt("int", "Год, рублей (и при оплате картой)", 1, 1000000),
    "receipt_vat": Opt("int", "Чеки ЮKassa: код НДС (1 — без НДС, 7 — 5%, 8 — 7%, 11 — 22%)", 1, 12),
    "receipt_tax_system": Opt("int", "Чеки ЮKassa: налоги (1 — ОСН, 2 — УСН доходы, 3 — УСН доходы минус расходы, "
                                     "6 — патент)", 1, 6),
    "demo_video_id": Opt("video", "Демо-видео для новых пользователей"),
    "support_contact": Opt("text", "Контакт поддержки (@username)"),
    "stars_help": Opt("text", "Подсказка «как купить звёзды» в /premium", hi=400),
    "ref_bonus_summaries": Opt("int", "Приглашение: пригласившему конспектов", 0, 1000),
    "ref_bonus_downloads": Opt("int", "Приглашение: пригласившему скачиваний", 0, 1000),
    "ref_friend_summaries": Opt("int", "Приглашение: другу конспектов в подарок", 0, 1000),
    "ref_friend_downloads": Opt("int", "Приглашение: другу скачиваний в подарок", 0, 1000),
    "ref_month_cap": Opt("int", "Приглашение: максимум бонусов за 30 дней на человека", 0, 10000),
    "share_every": Opt("int", "Напоминать «поделитесь» после каждого N-го конспекта (0 — нет)", 0, 1000),
    "promo_text": Opt("text", "Подпись под скачанным видео: что умеет бот", hi=200),
    "retention": Opt("choice", "Автосообщения для удержания (сценарии в /retention)", choices=("on", "off")),
    "pulse": Opt("choice", "Утренний отчёт «Пульс» (/pulse)", choices=("on", "off")),
    "pulse_hour": Opt("int", "В котором часу присылать «Пульс»", 0, 23),
    "model_free": Opt("model", "Модель конспектов на бесплатном тарифе (- — как в настройках сервера)"),
    "model_premium": Opt("model", "Модель конспектов в Премиуме (- — как в настройках сервера)"),
    "compare_models": Opt("models", "Модели для «🧪 Сравнить модели» через запятую (удобнее — кнопками в /models)"),
    "marketer_premium_days": Opt("int", "Маркетолог: дней Премиума в подарке — не больше", 0, 365),
    "marketer_summaries": Opt("int", "Маркетолог: конспектов в подарке — не больше", 0, 365),
    "marketer_downloads": Opt("int", "Маркетолог: скачиваний в подарке — не больше", 0, 365),
    "auto_download_mb": Opt("int", "Сразу скачивать ролики по ссылке до N МБ (рилсы, TikTok, X, Shorts); 0 — спрашивать",
                            0, 2000),
    "short_free": Opt("int", "Бесплатно: коротких роликов (скачиваются сразу) за окно сверх лимита скачиваний", 0, 1000),
    "stt_model": Opt("model", "Модель распознавания речи через OpenRouter (- — выбрать самой: новейшая Gemini Flash)"),
    "stt_free_minutes": Opt("int", "Бесплатно: распознавать речь в видео до N минут", 0, 100000),
    "stt_premium_minutes": Opt("int", "Премиум: распознавать речь в видео до N минут", 1, 100000),
}


class Runtime:
    """Снимок действующих настроек: rt.free_summaries, rt.access_mode, …"""

    def __init__(self, values: dict):
        self._v = values

    def __getattr__(self, name: str):
        try:
            return self._v[name]
        except KeyError:
            raise AttributeError(name) from None

    def as_dict(self) -> dict:
        return dict(self._v)


def _default(settings: Settings, key: str):
    if key == "demo_video_id":
        return ""
    v = getattr(settings, key, None)
    return "" if v is None else v


def parse(key: str, raw: str):
    """Проверить и привести значение. ValueError с понятным текстом — если нельзя."""
    if key not in OPTIONS:
        raise ValueError(f"Нет такой настройки: {key}")
    opt, raw = OPTIONS[key], (raw or "").strip()
    if opt.kind == "int":
        if not re.fullmatch(r"\d{1,7}", raw):
            raise ValueError("Нужно целое число.")
        v = int(raw)
        if not opt.lo <= v <= opt.hi:
            raise ValueError(f"Допустимо от {opt.lo} до {opt.hi}.")
        return v
    if opt.kind == "choice":
        if raw not in opt.choices:
            raise ValueError("Допустимые значения: " + ", ".join(opt.choices))
        return raw
    if opt.kind == "video":
        if raw in ("", "-", "off"):
            return ""
        from app.services.youtube import extract_video_ids
        ids = extract_video_ids(raw) or ([raw] if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw) else [])
        if not ids:
            raise ValueError("Пришлите ссылку на YouTube-видео.")
        return ids[0]
    if opt.kind == "models":
        from app.services.llm import catalog
        if raw in ("", "-", "default"):
            return catalog.DEFAULT
        return ", ".join(catalog.parse_models(raw))
    if opt.kind == "model":
        from app.services.llm import catalog
        if raw in ("", "-", "default", "off"):
            return ""
        models = catalog.parse_models(raw)
        if len(models) != 1:
            raise ValueError("Нужна одна модель, например claude-haiku-5-5 или deepseek/deepseek-v4.")
        return models[0]
    return "" if raw in ("-", "off") else raw[:opt.hi if opt.hi < 100000 else 64]


async def load(s, settings: Settings) -> Runtime:
    rows = (await s.execute(select(BotMeta).where(BotMeta.key.like(PREFIX + "%")))).scalars()
    stored = {r.key[len(PREFIX):]: r.value for r in rows}
    values = {}
    for key in OPTIONS:
        if key in stored:
            try:
                values[key] = parse(key, stored[key])
                continue
            except ValueError:
                pass  # испорченное значение — берём по умолчанию
        values[key] = _default(settings, key)
    return Runtime(values)


async def set_value(s, key: str, raw: str):
    value = parse(key, raw)
    row = await s.get(BotMeta, PREFIX + key)
    if row:
        row.value = str(value)
    else:
        s.add(BotMeta(key=PREFIX + key, value=str(value)))
    await s.flush()
    return value


async def open_once(s, marker: str) -> bool:
    """Разово открыть бот для всех (при обновлении). Дальше режим снова меняется только в /admin.
    True — открыли сейчас; False — этот перенос уже был."""
    key = f"migr:{marker}"
    if await s.get(BotMeta, key):
        return False
    await set_value(s, "access_mode", "public")
    s.add(BotMeta(key=key, value="done"))
    await s.flush()
    return True


# ---------- кто может пользоваться ботом в закрытом режиме ----------

async def allowed_ids(s) -> set[int]:
    rows = (await s.execute(select(BotMeta.key).where(BotMeta.key.like(ALLOW_PREFIX + "%")))).scalars()
    return {int(k[len(ALLOW_PREFIX):]) for k in rows if k[len(ALLOW_PREFIX):].isdigit()}


async def is_allowed(s, settings: Settings, user_id: int) -> bool:
    """Владелец, ALLOWLIST_IDS из .env, добавлен командой /allow или маркетолог."""
    if user_id in settings.owner_ids or user_id in settings.allowlist_ids:
        return True
    return await s.get(BotMeta, f"{ALLOW_PREFIX}{user_id}") is not None or await is_marketer(s, user_id)


async def allow(s, user_id: int, note: str = "") -> bool:
    """True — добавлен; False — уже был в списке."""
    if await s.get(BotMeta, f"{ALLOW_PREFIX}{user_id}"):
        return False
    s.add(BotMeta(key=f"{ALLOW_PREFIX}{user_id}", value=note[:200]))
    await s.flush()
    return True


async def disallow(s, user_id: int) -> bool:
    row = await s.get(BotMeta, f"{ALLOW_PREFIX}{user_id}")
    if not row:
        return False
    await s.delete(row)
    await s.flush()
    return True


# ---------- маркетологи: рекламные ссылки и подарки новичкам (app/bot/marketing.py) ----------

GUIDE_PENDING, GUIDE_SENT = "pending", "sent"     # дошла ли инструкция (Telegram не даёт боту писать первым)


async def marketer_ids(s) -> list[int]:
    rows = (await s.execute(select(BotMeta.key).where(BotMeta.key.like(MARKETER_PREFIX + "%")))).scalars()
    return sorted(int(k[len(MARKETER_PREFIX):]) for k in rows if k[len(MARKETER_PREFIX):].isdigit())


async def is_marketer(s, user_id: int) -> bool:
    return await s.get(BotMeta, f"{MARKETER_PREFIX}{user_id}") is not None


async def marketer_guide(s, user_id: int) -> str | None:
    """GUIDE_PENDING — назначен, но инструкцию ещё не получил; None — не маркетолог."""
    row = await s.get(BotMeta, f"{MARKETER_PREFIX}{user_id}")
    return row.value if row else None


async def set_marketer(s, user_id: int, on: bool, guide: str = GUIDE_PENDING) -> bool:
    """True — что-то изменилось."""
    row = await s.get(BotMeta, f"{MARKETER_PREFIX}{user_id}")
    if on and not row:
        s.add(BotMeta(key=f"{MARKETER_PREFIX}{user_id}", value=guide))
    elif on and row.value != guide:
        row.value = guide
    elif not on and row:
        await s.delete(row)
    else:
        return False
    await s.flush()
    return True


# ---------- тестовые аккаунты владельца ----------

async def tester_ids(s) -> set[int]:
    rows = (await s.execute(select(BotMeta.key).where(BotMeta.key.like(TESTER_PREFIX + "%")))).scalars()
    return {int(k[len(TESTER_PREFIX):]) for k in rows if k[len(TESTER_PREFIX):].isdigit()}


async def is_tester(s, user_id: int) -> bool:
    return await s.get(BotMeta, f"{TESTER_PREFIX}{user_id}") is not None


async def set_tester(s, user_id: int, on: bool) -> bool:
    """True — что-то изменилось."""
    row = await s.get(BotMeta, f"{TESTER_PREFIX}{user_id}")
    if on and not row:
        s.add(BotMeta(key=f"{TESTER_PREFIX}{user_id}", value=""))
    elif not on and row:
        await s.delete(row)
    else:
        return False
    await s.flush()
    return True

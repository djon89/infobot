from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DOWNLOAD_QUEUE = "arq:downloads"  # отдельная очередь, чтобы скачивания не задерживали конспекты

LLMProviderName = Literal["anthropic", "claude_cli"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    # Telegram
    bot_token: str
    owner_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)  # безлимит + личный LLM-провайдер
    access_mode: Literal["public", "allowlist"] = "public"
    allowlist_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # Тарифы и лимиты — значения по умолчанию; владелец меняет их в боте командой /set (см. app/runtime.py)
    # Лимиты — отдельно на конспекты, скачивания и тексты видео, за окно limit_days дней (открывается первым
    # запросом). Повторное действие с тем же видео в том же счётчике лимит не тратит (открыть конспект ещё раз,
    # разбор части уже законспектированного видео). Лимит текстов видео пользователю не показываем.
    limit_days: int = 7             # длина окна лимитов
    free_summaries: int = 2         # конспектов за окно, бесплатный тариф (разборы частей — туда же)
    free_downloads: int = 3         # скачиваний за окно
    free_transcripts: int = 10      # текстов видео за окно (скрытый лимит)
    free_quality: str = "360"       # максимум качества скачивания
    free_channels: int = 5          # каналов под наблюдением
    premium_summaries: int = 30
    premium_downloads: int = 100    # плюс короткие видео (до 5 минут) в Премиуме — без лимита
    premium_transcripts: int = 50
    premium_channels: int = 100
    bonus_days: int = 30            # сколько дней живут бонусы (приглашения, подарки), если не сказано иное
    playlists_free: int = 1         # за сколькими плейлистами следит бесплатный (app/playlists.py)
    playlists_premium: int = 10
    playlist_minutes_free: int = 15   # как часто проверять плейлист, минут
    playlist_minutes_premium: int = 5
    price_stars: int = 200          # цена Премиума за 30 дней в Telegram Stars (подписка)
    price_rub: int = 390            # цена в рублях: показываем рядом со звёздами и берём при оплате картой
    sale_stars: int = 150           # тот же месяц со скидкой — по особому предложению (app/offers.py)
    sale_rub: int = 290
    week_stars: int = 50            # неделя — разово, по предложению «один раз» (app/offers.py)
    week_rub: int = 99
    year_stars: int = 1500          # год — разово
    year_rub: int = 2900
    support_contact: str | None = None  # @username для вопросов по оплате
    stars_help: str | None = ("Звёзды легко купить прямо в Telegram любым удобным способом — в том числе через СБП "
                              "и российские карты.")  # подсказка «как купить звёзды» в /premium

    # «Приведи друга»: бонусы тратятся, когда кончился лимит окна
    ref_bonus_summaries: int = 3    # пригласившему — когда друг обработал первое видео
    ref_bonus_downloads: int = 3
    ref_friend_summaries: int = 2   # другу — сразу при первом запуске по ссылке
    ref_friend_downloads: int = 2
    ref_month_cap: int = 20         # сколько приглашений за 30 дней приносят бонус одному человеку
    share_every: int = 5            # напоминать «поделитесь» после каждого N-го конспекта (0 — не напоминать)
    promo_text: str = "конспекты и текст YouTube-видео, скачивание видео в Telegram"
    retention: str = "on"           # автосообщения для удержания (app/retention.py): on | off
    pulse: str = "on"               # утренний отчёт «Пульс» владельцу (app/pulse.py): on | off
    pulse_hour: int = 9             # в котором часу (время бота) присылать «Пульс»

    # Свой сервер Telegram Bot API: файлы до 2 ГБ вместо 50 МБ
    telegram_api_url: str | None = None  # http://telegram-bot-api:8081
    # Файлы, присланные боту, со своего сервера Bot API — сервис tgfiles (сами прочитать их не можем: права 0600)
    tgfiles_url: str | None = None       # http://tgfiles:8090 — задаёт docker-compose
    telegram_api_id: str | None = None   # коды с my.telegram.org — нужны своему серверу Telegram; боту — только для /admin
    telegram_api_hash: str | None = None

    # Скачивание видео
    downloads_dir: str = "/data/downloads"
    bgutil_url: str | None = "http://bgutil:4416"
    ytdlp_proxy: str | None = None  # прокси для скачивания (используется, если напрямую не вышло)
    default_quality: str = "720"
    default_audio: str = "orig"

    split_max_parts: int = 30  # на сколько частей бот готов резать большое видео, когда лимит файла — 50 МБ
    # Со своим сервером Bot API: самое большое видео, которое бот скачает и пришлёт частями по ~2 ГБ.
    # Больше — больше места на диске (на время отправки нужно примерно вдвое больше размера видео) и дольше ждать.
    max_video_gb: int = 6

    @property
    def max_upload_bytes(self) -> int:
        """Самый большой файл, который Telegram примет от бота одним куском."""
        return 2000 * 1024 * 1024 if self.telegram_api_url else 49_000_000

    @property
    def file_limit_label(self) -> str:
        """Ограничение Telegram на один файл от бота — для текстов."""
        return "2 ГБ" if self.telegram_api_url else "50 МБ"

    @property
    def part_bytes(self) -> int:
        """Размер части при нарезке — с запасом до лимита Telegram."""
        return 1950 * 1024 * 1024 if self.telegram_api_url else 45 * 1024 * 1024

    @property
    def max_download_bytes(self) -> int:
        """Сколько бот готов скачать и отправить: одним файлом или частями."""
        if self.telegram_api_url:
            return max(self.max_upload_bytes, self.max_video_gb * 1024 ** 3)
        return int(self.part_bytes * 0.85) * self.split_max_parts

    # Сводка новых видео с каналов
    default_tz: str = "Europe/Moscow"
    default_digest_hour: int | None = 9

    # Импорт подписок YouTube (OAuth-клиент Google типа «TVs and Limited Input devices»)
    google_client_id: str | None = None
    google_client_secret: str | None = None

    # Infra
    database_url: str = "postgresql+asyncpg://bot:bot@postgres:5432/bot"
    redis_url: str = "redis://redis:6379/0"

    # LLM: владелец и все остальные могут ходить через разных провайдеров
    llm_provider_owner: LLMProviderName = "claude_cli"
    llm_provider_public: LLMProviderName = "anthropic"
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-opus-5-5"
    # Необязательно: своя модель для каждого тарифа (иначе у всех anthropic_model)
    anthropic_model_free: str | None = None
    anthropic_model_premium: str | None = None
    anthropic_effort: Literal["low", "medium", "high"] = "medium"
    claude_cli_model: str = "opus"
    claude_cli_timeout: int = 600
    # OpenRouter — модели других компаний (DeepSeek, Google, OpenAI…) для сравнения у владельца (/models)
    openrouter_api_key: str | None = None
    compare_models: str = "claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5"
    # Распознавание речи (видео без субтитров, другие площадки, файлы): по умолчанию — Gemini через OpenRouter.
    # Модель задаётся настройкой stt_model (/set); пусто — новейшая Gemini Flash со звуком.
    # Маркетолог (/marketer): какие подарки новичкам можно заложить в рекламную ссылку; у владельца пределов нет
    marketer_premium_days: int = 30
    marketer_summaries: int = 50
    marketer_downloads: int = 100
    auto_download_mb: int = 10      # короткий ролик по ссылке (рилс, TikTok, X, Shorts) до N МБ — скачать сразу; 0 — нет
    short_free: int = 3             # бесплатно: столько коротких роликов (скачанных сразу) за окно — сверх лимита
    stt_model: str = ""
    stt_free_minutes: int = 30       # бесплатно: распознаём видео до N минут
    stt_premium_minutes: int = 180   # Премиум: до N минут
    # Необязательно: Whisper по OpenAI-совместимому API (по умолчанию Groq — самый дешёвый). Если ключ задан, речь
    # распознаёт он, а не Gemini.
    whisper_api_key: str | None = None
    whisper_base_url: str = "https://api.groq.com/openai/v1"
    whisper_model: str = "whisper-large-v3-turbo"
    whisper_usd_per_hour: float = 0.04
    usd_rub: float = 90.0           # курс доллара — только чтобы показывать цены в рублях
    # Приложение внутри Telegram (Mini App, app/web): адрес https — его пишет deploy/enable-app.sh
    webapp_url: str | None = None
    # ЮKassa — оплата картой прямо в Telegram (app/yookassa_pay.py): токен от @BotFather → Payments
    payment_token: str | None = None
    receipt_vat: int = 7             # код ставки НДС в чеке: 1 — без НДС, 7 — 5%, 8 — 7%, 11 — 22%
    receipt_tax_system: int = 2      # 1 — ОСН, 2 — УСН «доходы», 3 — УСН «доходы минус расходы», 6 — патент
    # CloudPayments — оплата Премиума банковской картой (личный кабинет → Сайты → Настройки: Public ID и пароль для API)
    cloudpayments_public_id: str | None = None
    cloudpayments_api_secret: str | None = None

    # YouTube
    transcript_languages: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["ru", "en"])
    webshare_proxy_username: str | None = None
    webshare_proxy_password: str | None = None
    generic_proxy_url: str | None = None  # http://user:pass@host:port

    @field_validator("owner_ids", "allowlist_ids", "transcript_languages", mode="before")
    @classmethod
    def _split_csv(cls, v):
        if isinstance(v, str):
            return [x.strip() for x in v.split(",") if x.strip()]
        if isinstance(v, int):
            return [v]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()

from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # telegram user id
    username: Mapped[str | None] = mapped_column(String(64))
    first_name: Mapped[str | None] = mapped_column(String(128))
    language_code: Mapped[str | None] = mapped_column(String(16))
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Video(Base):
    """Кэш по видео: один и тот же ролик от разных людей обрабатывается один раз."""
    __tablename__ = "videos"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)  # youtube video id
    title: Mapped[str] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(16))
    is_generated: Mapped[bool | None] = mapped_column(Boolean)
    transcript_source: Mapped[str | None] = mapped_column(String(64))
    segments: Mapped[list | None] = mapped_column(JSON)  # [[start, text], ...]
    summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="youtube_summary")
    target: Mapped[str] = mapped_column(Text)  # video id / url
    status: Mapped[str] = mapped_column(String(16), default="queued")  # queued|done|failed
    llm_provider: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserSettings(Base):
    __tablename__ = "user_settings"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    quality: Mapped[str] = mapped_column(String(16))
    audio: Mapped[str] = mapped_column(String(16))


class VideoFile(Base):
    """Уже загруженные в Telegram файлы: повторная отправка мгновенна, без скачивания."""
    __tablename__ = "video_files"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    video_id: Mapped[str] = mapped_column(String(16), index=True)
    quality: Mapped[str] = mapped_column(String(16))
    audio: Mapped[str] = mapped_column(String(16))
    is_audio: Mapped[bool] = mapped_column(Boolean, default=False)
    file_id: Mapped[str] = mapped_column(Text)
    size: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Channel(Base):
    __tablename__ = "channels"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # UC...
    title: Mapped[str] = mapped_column(Text)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class UserChannel(Base):
    __tablename__ = "user_channels"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(32), ForeignKey("channels.id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(16), default="manual")  # manual | youtube
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class FeedVideo(Base):
    __tablename__ = "feed_videos"
    video_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    channel_id: Mapped[str] = mapped_column(String(32), ForeignKey("channels.id"), index=True)
    title: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    found_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DigestSettings(Base):
    __tablename__ = "digest_settings"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    hour: Mapped[int | None] = mapped_column(Integer)  # None = ежедневная сводка выключена
    tz: Mapped[str] = mapped_column(String(64))
    cursor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # до какого момента уже показано
    last_sent_on: Mapped[str | None] = mapped_column(String(10))  # YYYY-MM-DD по местному времени


class Digest(Base):
    __tablename__ = "digests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    video_ids: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GoogleAccount(Base):
    __tablename__ = "google_accounts"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    refresh_token: Mapped[str] = mapped_column(Text)
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SectionDeepDive(Base):
    """Кэш подробных разборов частей видео."""
    __tablename__ = "section_deep_dives"
    video_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    idx: Mapped[int] = mapped_column(Integer, primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DownloadLog(Base):
    """Журнал скачиваний для /stats: объём, через прокси или напрямую, блокировки."""
    __tablename__ = "download_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    video_id: Mapped[str] = mapped_column(String(16))
    quality: Mapped[str] = mapped_column(String(16))
    bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    cached: Mapped[bool] = mapped_column(Boolean, default=False)      # отправлено по file_id без скачивания
    via_proxy: Mapped[bool] = mapped_column(Boolean, default=False)
    direct_blocked: Mapped[bool] = mapped_column(Boolean, default=False)  # напрямую YouTube отказал
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class BotMeta(Base):
    """Служебные значения бота (например, последняя объявленная версия)."""
    __tablename__ = "bot_meta"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class VideoBlurb(Base):
    """Описание видео из ленты и одна строка «что внутри» для умной сводки (общая для всех)."""
    __tablename__ = "video_blurbs"
    video_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    description: Mapped[str | None] = mapped_column(Text)
    blurb: Mapped[str | None] = mapped_column(Text)


class Post(Base):
    """Пост со списком видео (сводка или страница канала). Номера видео в нём — для команд /sum_<id>_<n>."""
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # digest | channel
    items: Mapped[list] = mapped_column(JSON)      # [{id, title, channel, published, duration, cover}]
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LibraryItem(Base):
    """Библиотека пользователя: конспекты, которые он получал, и отметка «прочитано»."""
    __tablename__ = "library_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    video_id: Mapped[str] = mapped_column(String(16), ForeignKey("videos.id"), index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Subscription(Base):
    """Платный тариф пользователя. Действует, пока expires_at в будущем."""
    __tablename__ = "subscriptions"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    plan: Mapped[str] = mapped_column(String(16), default="premium")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    source: Mapped[str] = mapped_column(String(16))  # stars | card | grant | campaign | retention
    charge_id: Mapped[str | None] = mapped_column(Text)  # платёж звёздной подписки — для отмены автопродления
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Payment(Base):
    """Журнал платежей. charge_id уникален — повторная доставка события не продлит подписку дважды."""
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    currency: Mapped[str] = mapped_column(String(8))
    amount: Mapped[int] = mapped_column(Integer)
    payload: Mapped[str] = mapped_column(String(128))
    charge_id: Mapped[str] = mapped_column(String(255), unique=True)
    is_recurring: Mapped[bool] = mapped_column(Boolean, default=False)
    refunded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class UsageWindow(Base):
    """Окно лимитов пользователя: открывается первым запросом, длится N дней.
    notify — пользователь исчерпал лимит, по окончании окна бот напишет, что лимиты обновились."""
    __tablename__ = "usage_windows"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    notify: Mapped[bool] = mapped_column(Boolean, default=False)


class UserProfile(Base):
    """Онбординг и источник, откуда пришёл пользователь (параметр ссылки t.me/бот?start=источник)."""
    __tablename__ = "user_profiles"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    source: Mapped[str | None] = mapped_column(String(64), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    first_summary_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    tips: Mapped[list] = mapped_column(JSON, default=list)  # какие подсказки уже отправлены


class Referral(Base):
    """Кто кого пригласил. Бонус пригласившему — когда приглашённый сделал первый конспект или скачивание."""
    __tablename__ = "referrals"
    invitee_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    inviter_id: Mapped[int] = mapped_column(BigInteger, index=True)
    via: Mapped[str] = mapped_column(String(16))  # ref — личная ссылка, share — ссылка на конспект
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    rewarded: Mapped[bool] = mapped_column(Boolean, default=False)


class BonusGrant(Base):
    """Начисленные бонусные видео (за приглашения, подарки). Тратятся, когда кончился лимит окна.
    Колонка в базе называется summaries (с версии 1.12, когда бонусы были отдельно на конспекты и скачивания);
    downloads больше не используется."""
    __tablename__ = "bonus_grants"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    videos: Mapped[int] = mapped_column("summaries", Integer, default=0)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    reason: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class JobBonus(Base):
    """Первая задача по новому видео, оплаченному бонусом. Неудачная задача бонус не тратит."""
    __tablename__ = "job_bonus"
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    bucket: Mapped[str] = mapped_column(String(16))


class VideoExtra(Base):
    """Данные видео для подписи к скачанному файлу: название, канал, описание и главы (таймкоды) с YouTube."""
    __tablename__ = "video_extras"
    video_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    title: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    chapters: Mapped[list | None] = mapped_column(JSON)  # [[секунда, название], ...]


class LibraryMark(Base):
    """Что человек делал с видео из своей библиотеки: summary — конспект, transcript — расшифровка,
    download — скачал (detail — качество). По этим отметкам библиотека рисует значки 📝 📄 ⬇️."""
    __tablename__ = "library_marks"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    video_id: Mapped[str] = mapped_column(String(16), ForeignKey("videos.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    detail: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class LlmUsage(Base):
    """Один запрос к нейросети: сколько токенов ушло и сколько это стоило бы по Claude API.
    kind: summary — конспект, deep — разбор части, blurbs — строки «что внутри» для сводки."""
    __tablename__ = "llm_usage"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), index=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    video_id: Mapped[str | None] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(32), default="")
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read: Mapped[int] = mapped_column(Integer, default=0)
    cache_write: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class CompareRun(Base):
    """«🧪 Сравнить модели» у владельца: конспекты разных моделей одного видео и (после «⚖️ Сравнить их») оценка судьи.
    results: {модель: {summary, sec, in, out, cost, error}}; judge: ответ судьи + mapping {буква: модель}."""
    __tablename__ = "compare_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    video_id: Mapped[str] = mapped_column(String(16))
    results: Mapped[dict] = mapped_column(JSON)
    judge: Mapped[dict | None] = mapped_column(JSON)
    judge_model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BonusPack(Base):
    """Бонусы сверх лимита: kind — summary (конспекты) или download (скачивания), amount штук, до expires_at.
    Откуда: reason (ref_invite, ref_friend, campaign, gift, retention:…), campaign_id — по какой рекламной ссылке.
    Тратятся, когда кончился лимит окна, начиная с тех, что сгорают раньше. Сколько осталось — amount минус
    записи BonusSpend с выполненными (или свежими в очереди) задачами."""
    __tablename__ = "bonus_packs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    amount: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(48))
    campaign_id: Mapped[int | None] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))   # напомнили, что скоро сгорят


class BonusSpend(Base):
    """Задача, оплаченная бонусом из пачки pack_id (первая задача по новому видео в этом счётчике)."""
    __tablename__ = "bonus_spends"
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), primary_key=True)
    pack_id: Mapped[int] = mapped_column(Integer, ForeignKey("bonus_packs.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)


class Campaign(Base):
    """Рекламная ссылка t.me/бот?start=c_<code> для канала или блогера. Новым пользователям по ней — свои подарки:
    бонусные конспекты и скачивания (живут bonus_days дней, пусто — как в настройке bonus_days) и/или Премиум
    на premium_days дней. Ссылка без подарков — просто метка, по которой видно, сколько пришло и заплатило."""
    __tablename__ = "campaigns"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(64))
    summaries: Mapped[int] = mapped_column(Integer, default=0)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    bonus_days: Mapped[int | None] = mapped_column(Integer)
    premium_days: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CampaignAuthor(Base):
    """Кто создал рекламную ссылку: маркетолог видит и меняет только свои, владелец — все. Нет записи — владелец."""
    __tablename__ = "campaign_authors"
    campaign_id: Mapped[int] = mapped_column(Integer, ForeignKey("campaigns.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)


class RetentionSend(Base):
    """Автосообщение для удержания (app/retention.py): кому, какой сценарий, когда, что подарили.
    ok=False — не доставлено (человек заблокировал бота). Вернулся ли человек и заплатил ли — считается в отчёте
    по задачам и платежам после sent_at."""
    __tablename__ = "retention_sends"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    scenario: Mapped[str] = mapped_column(String(32), index=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    gift: Mapped[str | None] = mapped_column(String(64))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)


class BuyerEmail(Base):
    """Email покупателя для чека по 54-ФЗ (оплата картой через ЮKassa, app/yookassa_pay.py). Больше ни для чего."""
    __tablename__ = "buyer_emails"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    email: Mapped[str] = mapped_column(String(254))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CardOrder(Base):
    """Счёт на оплату Премиума картой через CloudPayments (app/card_pay.py). status: new — ждём оплату,
    paid — оплачен и Премиум выдан, expired — за сутки не оплатили (по кнопке «Я оплатил» всё равно проверим)."""
    __tablename__ = "card_orders"
    invoice_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    amount: Mapped[int] = mapped_column(Integer)          # рубли
    days: Mapped[int] = mapped_column(Integer, default=30)
    url: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    transaction_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ExtVideo(Base):
    """Видео с RuTube, VK или Instagram, которое прислали боту (app/services/platforms.py): номер внутри бота
    («.r…», «.v…», «.i…» — 11 знаков, как у YouTube) → ссылка. Название и автор — после первой проверки."""
    __tablename__ = "ext_videos"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    platform: Mapped[str] = mapped_column(String(16))
    url: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class HdSpend(Base):
    """Скачивание выше потолка бесплатного тарифа, оплаченное бонусом «скачивание в HD» (BonusPack kind=hd).
    Как и BonusSpend: неудачная задача бонус не тратит."""
    __tablename__ = "hd_spends"
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), primary_key=True)
    pack_id: Mapped[int] = mapped_column(Integer, ForeignKey("bonus_packs.id"), index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)


class UncountedJob(Base):
    """Задача, которая не тратит лимит: например, короткое видео (до 5 минут) в Премиуме."""
    __tablename__ = "uncounted_jobs"
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), primary_key=True)
    reason: Mapped[str] = mapped_column(String(32))


class WatchedPlaylist(Base):
    """Плейлист YouTube, за которым следит пользователь (app/playlists.py): новые видео в нём бот сам скачивает
    и/или конспектирует. mode: download | summary | both. Проверка — по next_check_at (чаще в Премиуме)."""
    __tablename__ = "watched_playlists"
    __table_args__ = (UniqueConstraint("user_id", "playlist_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), index=True)
    playlist_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str | None] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(16), default="both")
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    video_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))       # первая проверка прошла
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    limit_notice_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # «лимит кончился» — когда писали


class PlaylistItem(Base):
    """Видео плейлиста, которое бот уже видел. state: seen — было до начала слежения (не трогаем),
    pending — новое, ждёт обработки (или лимита), done — обработано, skipped — слишком долго ждало.
    need_* — что ещё осталось сделать с видео по режиму плейлиста."""
    __tablename__ = "playlist_items"
    __table_args__ = (UniqueConstraint("watched_id", "video_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watched_id: Mapped[int] = mapped_column(Integer, ForeignKey("watched_playlists.id"), index=True)
    video_id: Mapped[str] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    need_summary: Mapped[bool] = mapped_column(Boolean, default=False)
    need_download: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LibraryState(Base):
    """Отметки человека о видео в библиотеке: просмотрено и в архиве (убрано из списка, но не удалено).
    «Прочитано» (конспект) — LibraryItem.read_at. Отдельная таблица: колонки в старые таблицы без миграций не добавить."""
    __tablename__ = "library_state"
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    video_id: Mapped[str] = mapped_column(String(16), ForeignKey("videos.id"), primary_key=True)
    watched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class PendingRetry(Base):
    """Задача, которая сорвалась по нашей вине или временно: бот повторит её сам и пришлёт результат (app/repair.py).
    state: waiting — ждёт повтора, done — получилось, gave_up — не вышло, cancelled — человек не стал ждать."""
    __tablename__ = "pending_retries"
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    task: Mapped[str] = mapped_column(String(32))
    kwargs: Mapped[dict] = mapped_column(JSON)          # с чем запускать задачу заново
    attempts: Mapped[int] = mapped_column(Integer, default=0)      # сколько раз уже повторяли
    state: Mapped[str] = mapped_column(String(16), default="waiting", index=True)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # None — ждём новую версию бота
    version: Mapped[str] = mapped_column(String(16))    # на какой версии пробовали последний раз
    alerted: Mapped[str | None] = mapped_column(String(16))   # на какой версии владельцу уже написали об этом сбое
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

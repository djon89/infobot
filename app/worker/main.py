import logging

from arq import cron, func
from arq.connections import RedisSettings

from app import alerts
from app.config import DOWNLOAD_QUEUE, get_settings
from app.db.session import init_db, make_engine, make_sessionmaker
from app.services.downloader import Downloader
from app.services.feeds import FeedClient
from app.services.llm.factory import LLMRouter
from app.services.transcript.chain import TranscriptChain
from app.services.transcript.yta import YTATranscriptProvider
from app.telegram_client import make_bot

from app.card_pay import tick as card_tick
from app.playlists import tick as playlists_tick
from app.pulse import tick as pulse_tick
from app.repair import tick as repair_tick
from app.retention import tick as retention_tick

from .maintenance import send_backup
from .subs_tasks import (browse_channel, follow_channel, import_youtube, make_digest, notify_limit_resets, recent_videos,
                         poll_feeds, send_due_digests, sync_youtube_subs)
from .inline_tasks import inline_download, inline_summary
from .tasks import bench_models, card_sizes, compare_summaries, deep_dive, judge_summaries, make_transcript, download_video, probe_sizes, probe_video, process_youtube, self_test

settings = get_settings()


async def startup(ctx, source: str = "worker"):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    engine = make_engine(settings.database_url)
    await init_db(engine)
    ctx["engine"] = engine
    ctx["sessionmaker"] = make_sessionmaker(engine)
    ctx["settings"] = settings
    ctx["bot"] = make_bot(settings)
    alerts.install(ctx["bot"], settings.owner_ids, source)
    ctx["downloader"] = Downloader(
        settings.downloads_dir, settings.max_download_bytes, settings.bgutil_url,
        settings.ytdlp_proxy or settings.generic_proxy_url or None,
    )
    ctx["feeds"] = FeedClient(settings.generic_proxy_url or None)
    ctx["llm"] = LLMRouter(settings)
    ctx["transcripts"] = TranscriptChain([
        YTATranscriptProvider(
            settings.transcript_languages,
            settings.webshare_proxy_username, settings.webshare_proxy_password,
            settings.generic_proxy_url,
        ),
        # сюда добавятся: yt-dlp subtitles, Whisper по аудио (для видео без субтитров)
    ])


async def shutdown(ctx):
    await ctx["bot"].session.close()
    await ctx["engine"].dispose()


class WorkerSettings:
    """Основной воркер: конспекты, разборы, каналы, сводки."""
    # конспект и текст видео — до 40 минут: без субтитров речь распознаётся (длинное видео — несколько минут)
    functions = [func(process_youtube, timeout=2400), func(inline_summary, timeout=900), func(make_transcript, timeout=2400), func(card_sizes, timeout=90), func(probe_sizes, timeout=90), func(compare_summaries, timeout=1800), func(judge_summaries, timeout=1200), func(follow_channel, timeout=180), func(browse_channel, timeout=180), func(make_digest, timeout=600), func(recent_videos, timeout=300),
                 func(import_youtube, timeout=2400), func(deep_dive, timeout=900), func(self_test, timeout=420),
                 func(bench_models, timeout=4 * 3600)]
    cron_jobs = [
        cron(poll_feeds, minute={5, 20, 35, 50}, timeout=900),  # каналы — порциями, каждый ~раз в час
        cron(send_due_digests, minute={0}, timeout=1800),       # ежедневные сводки в выбранный час
        cron(notify_limit_resets, minute=set(range(2, 60, 5)), timeout=280),  # «лимиты обновились»
        cron(sync_youtube_subs, hour={4}, minute={20}, timeout=1800),
        cron(send_backup, weekday={0}, hour={5}, minute={40}, timeout=600),  # копия базы владельцу
        # name обязателен: arq ищет задачу по имени, а у всех tick() оно одинаковое — работала бы только последняя
        cron(retention_tick, name="retention", minute={17}, timeout=1500),       # автосообщения для удержания и отчёт по понедельникам
        cron(pulse_tick, name="pulse", minute={7}, timeout=600),             # утренний «Пульс» владельцу
        cron(card_tick, name="card_pay", minute=set(range(1, 60, 2)), timeout=110),  # пришла ли оплата картой (CloudPayments)
        cron(playlists_tick, name="playlists", minute=set(range(60)), timeout=300),  # плейлисты для автозагрузки (app/playlists.py)
        cron(repair_tick, name="repair", minute=set(range(60)), second=30, timeout=55),  # «уже чиню — пришлю сам» (app/repair.py)
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 8  # несколько конспектов параллельно (пачка ссылок)
    job_timeout = 900
    max_tries = 1


async def download_startup(ctx):
    await startup(ctx, "загрузчик")
    ctx["downloader"].cleanup(0)  # остатки после перезапуска


class DownloadWorkerSettings:
    """Отдельный воркер для скачиваний: долгие загрузки не задерживают конспекты."""
    queue_name = DOWNLOAD_QUEUE
    functions = [func(probe_video, timeout=120), func(download_video, timeout=3600),
                 func(inline_download, timeout=3600)]
    on_startup = download_startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 3
    job_timeout = 3600
    max_tries = 1

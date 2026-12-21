from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.transcript.base import Segment, Transcript
from app.services.youtube import VideoMeta

from .models import BonusSpend, Job, User, UserSettings, Video, VideoFile, utcnow


async def upsert_user(s: AsyncSession, tg_user) -> User:
    u = await s.get(User, tg_user.id)
    if u is None:
        u = User(id=tg_user.id)
        s.add(u)
    u.username = tg_user.username
    u.first_name = tg_user.first_name
    u.language_code = tg_user.language_code
    u.is_blocked = False  # написал боту — значит, не заблокировал
    await s.flush()  # пользователь должен попасть в БД раньше его задач (внешний ключ)
    return u


async def jobs_last_24h(s: AsyncSession, user_id: int) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    q = select(func.count()).select_from(Job).where(
        Job.user_id == user_id, Job.created_at >= since, Job.status != "failed"
    )
    return (await s.execute(q)).scalar_one()


async def ensure_video(s: AsyncSession, video_id: str, title: str | None, author: str | None = None) -> Video:
    """Запись о видео (для библиотеки), даже если конспекта и расшифровки ещё нет — например, только скачали."""
    v = await s.get(Video, video_id)
    if v is None:
        v = Video(id=video_id, title=(title or video_id)[:500], author=author)
        s.add(v)
        await s.flush()
    elif title and v.title == video_id:
        v.title = title[:500]
    return v


async def create_job(s: AsyncSession, user_id: int, target: str, kind: str = "youtube_summary") -> Job:
    j = Job(user_id=user_id, target=target, kind=kind)
    s.add(j)
    await s.flush()
    # limits.reserve отметил, что это видео в этом счётчике оплачено бонусом, — тратим бонус на эту задачу
    from app.limits import bucket_of
    key = (user_id, target[:11], bucket_of(kind))
    pending = s.info.get("bonus_pending") or {}
    if key in pending:
        s.add(BonusSpend(job_id=j.id, pack_id=pending.pop(key), user_id=user_id))
        await s.flush()
    return j


async def finish_job(s: AsyncSession, job_id: int, ok: bool, provider: str | None = None, error: str | None = None):
    j = await s.get(Job, job_id)
    if j:
        j.status = "done" if ok else "failed"
        j.llm_provider = provider[:32] if provider else None  # колонка на 32 символа
        j.error = error
        j.finished_at = utcnow()


def video_transcript(v: Video) -> Transcript | None:
    if not v or v.segments is None:
        return None
    return Transcript(v.id, v.language or "?", bool(v.is_generated),
                      [Segment(a, b) for a, b in v.segments], v.transcript_source or "cache")


async def video_meta(s: AsyncSession, video_id: str, video: Video | None = None) -> VideoMeta | None:
    """Название, автор и ссылка видео. У других площадок — из ext_videos (ссылка на оригинал), у файлов — без ссылки."""
    from app.services import platforms
    from .models import ExtVideo
    if video is None:
        video = await s.get(Video, video_id)
    if platforms.is_ext(video_id):
        row = await s.get(ExtVideo, video_id)
        title = (row and row.title) or (video and video.title != video_id and video.title) \
            or f"Видео · {platforms.name_of(video_id)}"
        link = row.url if row is not None and platforms.has_link(video_id) else ""
        return VideoMeta(video_id, title, (row and row.author) or (video and video.author), link=link)
    return VideoMeta(video_id, video.title, video.author) if video else None


def source_note(transcript_source: str | None, is_generated: bool | None) -> str:
    """Откуда текст видео — для подписи к конспекту и файлу: «распознано по речи», «авто-субтитры»…"""
    if str(transcript_source or "").startswith("stt"):
        return "распознано по речи"
    if str(transcript_source or "").startswith("text"):
        return "текст"
    return "авто-субтитры" if is_generated else "субтитры автора"


async def save_transcript(s: AsyncSession, meta: VideoMeta, t: Transcript) -> Video:
    v = await s.get(Video, meta.video_id) or Video(id=meta.video_id)
    v.title, v.author = meta.title, meta.author
    v.language, v.is_generated, v.transcript_source = t.language, t.is_generated, t.source
    v.segments = [[seg.start, seg.text] for seg in t.segments]
    s.add(v)
    return v


async def get_user_settings(s: AsyncSession, user_id: int, default_quality: str, default_audio: str) -> UserSettings:
    us = await s.get(UserSettings, user_id)
    return us or UserSettings(user_id=user_id, quality=default_quality, audio=default_audio)


async def set_user_setting(s: AsyncSession, user_id: int, default_quality: str, default_audio: str,
                           quality: str | None = None, audio: str | None = None) -> UserSettings:
    us = await s.get(UserSettings, user_id)
    if us is None:
        us = UserSettings(user_id=user_id, quality=default_quality, audio=default_audio)
        s.add(us)
    if quality:
        us.quality = quality
    if audio:
        us.audio = audio
    return us


async def find_video_file(s: AsyncSession, video_id: str, quality: str, audio: str) -> VideoFile | None:
    q = select(VideoFile).where(VideoFile.video_id == video_id, VideoFile.quality == quality,
                                VideoFile.audio == audio).order_by(VideoFile.id.desc()).limit(1)
    return (await s.execute(q)).scalar_one_or_none()

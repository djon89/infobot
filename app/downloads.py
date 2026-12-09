"""Кнопки скачивания: какое качество скачается по умолчанию, сколько оно весит и есть ли уже готовый файл.

- Размер берётся из готового файла (точный) или из проверки форматов yt-dlp (примерный, «~»). Проверка
  делается в фоне сразу после присланной ссылки (задача card_sizes) и хранится в Redis сутки.
- ⚡ — такой файл уже отправляли в Telegram (кэш file_id): он придёт мгновенно, без скачивания.
  Если готов файл в другом качестве, чем по умолчанию, его тоже предлагаем отдельной кнопкой.
"""
import json
from dataclasses import dataclass

from sqlalchemy import select

from app import plans
from app.config import Settings
from app.db import repo
from app.db.models import VideoFile
from app.services.downloader import AUDIO_DEFAULTS, QUALITY_LABELS, human_size

PROBE_TTL = 24 * 3600     # размеры форматов видео не меняются — храним сутки
EXTRA_CACHED = 2          # сколько готовых вариантов в другом качестве предлагать дополнительно


def probe_key(video_id: str) -> str:
    return f"probe:{video_id}"


@dataclass
class DlOption:
    quality: str
    audio: str = "orig"
    size: int | None = None
    exact: bool = False       # размер точный: такой файл уже отправляли
    cached: bool = False      # файл уже есть в Telegram — придёт мгновенно

    def label(self) -> str:
        """«720p · ~85 МБ», «1080p · 210 МБ · Русская» — размер сразу после качества, чтобы его было видно
        даже на узкой кнопке."""
        text = QUALITY_LABELS.get(self.quality, self.quality)
        if self.size:
            text += f" · {'' if self.exact else '~'}{human_size(self.size)}"
        if self.quality != "audio" and self.audio != "orig":
            text += f" · {AUDIO_DEFAULTS.get(self.audio, self.audio)}"
        return text

    @property
    def icon(self) -> str:
        return "⚡" if self.cached else "⬇️"


async def cached_sizes(redis, video_id: str) -> dict[str, int] | None:
    """Размеры по качествам из прошлой проверки форматов (если она была за последние сутки)."""
    if redis is None:
        return None
    try:
        raw = await redis.get(probe_key(video_id))
        if isinstance(raw, (bytes, str)) and raw:
            sizes = json.loads(raw).get("sizes")
            return {k: int(v) for k, v in sizes.items()} if isinstance(sizes, dict) else None
    except Exception:  # noqa: BLE001 — нет размера — кнопка просто без него
        return None
    return None


async def options(s, settings: Settings, user_id: int, video_id: str,
                  sizes: dict[str, int] | None = None) -> tuple[DlOption, list[DlOption]]:
    """(вариант по умолчанию, готовые варианты в другом качестве) для этого человека и видео."""
    us = await repo.get_user_settings(s, user_id, settings.default_quality, settings.default_audio)
    plan = await plans.plan_for(s, settings, user_id)
    default = DlOption(plans.cap_quality(plan, us.quality), us.audio)
    files = (await s.execute(select(VideoFile).where(VideoFile.video_id == video_id)
                             .order_by(VideoFile.id.desc()))).scalars().all()
    ready: dict[tuple[str, str], int | None] = {}
    for f in files:
        ready.setdefault((f.quality, f.audio), f.size)
    if (default.quality, default.audio) in ready:
        default.cached = True
        default.size, default.exact = ready[(default.quality, default.audio)], True
    elif sizes and sizes.get(default.quality):
        default.size = sizes[default.quality]
    order = plans.QUALITY_ORDER + ["audio"]
    extras = [DlOption(q, a, size, exact=True, cached=True) for (q, a), size in ready.items()
              if (q, a) != (default.quality, default.audio) and plans.quality_allowed(plan, q)]
    extras.sort(key=lambda o: (o.quality == "audio", -order.index(o.quality) if o.quality in order else 0))
    return default, extras[:EXTRA_CACHED]


async def card_markup(s, settings: Settings, user_id: int, video_id: str, sizes: dict[str, int] | None = None,
                      from_library: bool = False):
    """Кнопки карточки видео → (клавиатура, вариант скачивания по умолчанию)."""
    from app import library
    from app.bot import keyboards as kb
    from app.db.models import Video
    from app.services import platforms
    from app.services.summarizer import load_summary
    if platforms.is_ext(video_id):
        dl, extras = await options(s, settings, user_id, video_id, sizes)
        return kb.ext_card(video_id, dl, extras), dl
    marks = (await library.marks_for(s, user_id, [video_id])).get(video_id, {})
    v = await s.get(Video, video_id)
    has_summary = "summary" in marks and bool(v and load_summary(v.summary))
    dl, extras = await options(s, settings, user_id, video_id, sizes)
    return kb.video_card(video_id, dl, extras, has_summary, from_library,
                         compare=user_id in settings.owner_ids), dl

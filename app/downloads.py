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
from app.db.models import DownloadLog, VideoFile
from app.services.downloader import AUDIO_DEFAULTS, QUALITY_LABELS, human_size

PROBE_TTL = 24 * 3600     # размеры форматов видео не меняются — храним сутки
EXTRA_CACHED = 2          # сколько готовых вариантов в другом качестве предлагать дополнительно


def probe_key(video_id: str) -> str:
    return f"probe2:{video_id}"   # 2 — размеры с поправкой на HLS (старые оценки в кэше были завышены)


def probe_fail_key(video_id: str) -> str:
    """Проверка форматов не удалась (видео недоступно и т.п.) — приложение перестаёт ждать размеры."""
    return f"probe_fail:{video_id}"


# ---------- поправка к примерным размерам (см. downloader.DEFAULT_RATIOS) ----------

RATIOS_KEY = "stat:size_ratios"     # {"YouTube": {"hls": 0.38}, "RuTube": {"hls": 0.6}}


async def size_ratios(redis) -> dict:
    """Выученные поправки: насколько настоящий файл меньше (или больше) примерной оценки — по площадкам."""
    if redis is None:
        return {}
    try:
        raw = await redis.get(RATIOS_KEY)
        data = json.loads(raw) if isinstance(raw, (bytes, str)) and raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — без поправки размеры просто будут по умолчанию
        return {}


async def learn_size(redis, site: str, f) -> float | None:
    """После скачивания: сравнить настоящий размер с оценкой и уточнить поправку для этой площадки.
    Учимся только когда примерной была одна часть оценки (иначе не понять, какую поправлять)."""
    approx = getattr(f, "est_approx", None) or {}
    if redis is None or getattr(f, "is_audio", False) or len(approx) != 1:
        return None
    (kind, raw), = approx.items()
    real = f.size - (getattr(f, "est_exact", 0) or 0)
    if raw <= 0 or real <= 0:
        return None
    sample = min(1.5, max(0.1, real / raw))
    ratios = await size_ratios(redis)
    site_r = ratios.get(site) if isinstance(ratios.get(site), dict) else {}
    old = site_r.get(kind)
    new = round(sample if not isinstance(old, (int, float)) else old * 0.6 + sample * 0.4, 3)
    ratios[site] = {**site_r, kind: new}
    try:
        await redis.set(RATIOS_KEY, json.dumps(ratios))
    except Exception:  # noqa: BLE001
        return None
    return new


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


async def cached_duration(redis, video_id: str) -> int | None:
    """Длительность видео из прошлой проверки форматов (карточка проверяет их сразу после ссылки)."""
    if redis is None:
        return None
    try:
        raw = await redis.get(probe_key(video_id))
        if isinstance(raw, (bytes, str)) and raw:
            d = json.loads(raw).get("duration")
            return int(d) if isinstance(d, (int, float)) and d > 0 else None
    except Exception:  # noqa: BLE001
        return None
    return None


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
        if sizes:   # размеры известны — сразу все качества, премиальные помечены 💎
            from app import limits
            plan = await plans.plan_for(s, settings, user_id)
            hd = plan.max_quality is not None and bool(await limits.hd_left(s, user_id))
            cached = {o.quality for o in (dl, *extras) if o.cached}
            return kb.ext_qualities(video_id, sizes, settings.max_download_bytes, plan.max_quality,
                                    settings.max_upload_bytes, hd, cached), dl
        return kb.ext_card(video_id, dl, extras), dl
    marks = (await library.marks_for(s, user_id, [video_id])).get(video_id, {})
    v = await s.get(Video, video_id)
    has_summary = "summary" in marks and bool(v and load_summary(v.summary))
    dl, extras = await options(s, settings, user_id, video_id, sizes)
    return kb.video_card(video_id, dl, extras, has_summary, from_library,
                         compare=user_id in settings.owner_ids), dl


# ---------- уже скачанное ----------

_BY_LABEL = {**{v: k for k, v in QUALITY_LABELS.items()}, "звук": "audio"}


async def ready_files(s, video_id: str) -> dict[str, VideoFile]:
    """Файлы этого видео, которые уже есть в Telegram: качество → самый свежий файл."""
    rows = (await s.execute(select(VideoFile).where(VideoFile.video_id == video_id)
                            .order_by(VideoFile.id.desc()))).scalars().all()
    out: dict[str, VideoFile] = {}
    for f in rows:
        out.setdefault(f.quality, f)
    return out


async def last_download(s, user_id: int, video_id: str, mark: str | None = None) -> str | None:
    """В каком качестве человек последний раз получил это видео; None — не скачивал.
    mark — отметка библиотеки («720p», «звук»): для скачиваний, которых нет в журнале."""
    q = (select(DownloadLog.quality).where(DownloadLog.user_id == user_id, DownloadLog.video_id == video_id,
                                           DownloadLog.ok.is_(True)).order_by(DownloadLog.id.desc()).limit(1))
    found = (await s.execute(q)).scalar_one_or_none()
    return found or (_BY_LABEL.get(mark) if mark else None)

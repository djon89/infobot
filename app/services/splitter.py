"""Нарезка большого видео или аудио на части, которые помещаются в лимит Telegram (50 МБ на файл для ботов).

Режем без перекодирования (ffmpeg -c copy): быстро и без потери качества. Каждая часть — самостоятельный
файл, который открывается и перематывается в Telegram.
"""
import asyncio
import glob
import logging
import math
import os
import subprocess
from dataclasses import dataclass

from app.services.downloader import DownloadError

log = logging.getLogger(__name__)


@dataclass
class Part:
    path: str
    duration: int
    size: int


def parts_needed(size: int, part_bytes: int) -> int:
    """Сколько примерно получится частей (с запасом на неровный битрейт)."""
    return max(2, math.ceil(size / (part_bytes * 0.85)))


def _duration(path: str) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=120).stdout.strip()
        return float(out)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def _split_sync(path: str, out_dir: str, part_bytes: int, duration: float, is_audio: bool) -> list[Part]:
    size = os.path.getsize(path)
    duration = duration or _duration(path)
    if duration <= 0:
        raise DownloadError("Не удалось определить длительность видео, чтобы разделить его на части.")
    ext = path.rsplit(".", 1)[-1]
    os.makedirs(out_dir, exist_ok=True)
    pattern = os.path.join(out_dir, f"part_%03d.{ext}")
    maps = ["-map", "0:a:0"] if is_audio else ["-map", "0:v:0", "-map", "0:a:0?"]
    # длительность части из среднего битрейта, с запасом: битрейт неровный, а резать можно только по ключевым кадрам
    seg = duration * part_bytes * 0.85 / size
    for _attempt in range(5):
        seg = max(2.0, seg)
        for old in glob.glob(os.path.join(out_dir, "part_*")):
            os.remove(old)
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", path, *maps, "-c", "copy", "-f", "segment",
               "-segment_time", f"{seg:.2f}", "-reset_timestamps", "1", "-segment_format", "mp4",
               "-segment_format_options", "movflags=+faststart", pattern]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=3000)
        files = sorted(glob.glob(os.path.join(out_dir, "part_*")))
        if res.returncode != 0 or not files:
            log.error("ffmpeg split failed: %s", res.stderr[-500:])
            raise DownloadError("Не удалось разделить видео на части.")
        if all(os.path.getsize(f) <= part_bytes for f in files):
            return [Part(f, int(round(_duration(f))), os.path.getsize(f)) for f in files]
        if seg <= 2.0:
            break
        seg *= 0.7  # какая-то часть вышла больше лимита — режем мельче
    raise DownloadError("Не удалось разделить видео на части подходящего размера — выберите качество ниже.")


async def split_media(path: str, out_dir: str, part_bytes: int, duration: float = 0, is_audio: bool = False) -> list[Part]:
    """Разрезать файл на части не больше part_bytes. Исходный файл не трогает."""
    return await asyncio.to_thread(_split_sync, path, out_dir, part_bytes, duration, is_audio)

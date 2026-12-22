"""Нарезка большого видео или аудио на части, которые помещаются в лимит Telegram на один файл от бота
(50 МБ, а со своим сервером Bot API — 2 ГБ).

Режем без перекодирования (ffmpeg -c copy): быстро и без потери качества. Каждая часть — самостоятельный
файл, который открывается и перематывается в Telegram.

Как выбираем места разреза: ffprobe перечисляет все кусочки (пакеты) видео и звука с их временем и весом, и мы
режем по ключевым кадрам так, чтобы каждая часть была как можно ближе к лимиту, — получается наименьшее число
частей, причём примерно равных. Резать просто «по времени» нельзя: сцены весят по-разному, и тогда частей
выходит в 1,5–2 раза больше нужного. Если ffprobe не справился — запасной способ по времени.
"""
import asyncio
import glob
import logging
import math
import os
import subprocess
from dataclasses import dataclass

from app.services.downloader import DownloadError
from app.services.errors import BUG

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


PAYLOAD_SHARE = 0.98   # содержимое части — до 98% лимита: остальное — служебные данные файла (оглавление mp4)


STEP = 0.5   # вес видео считаем по полусекундам: точности хватает, а памяти — пара мегабайт даже на фильм


class Weights:
    """Сколько весит видео до каждого момента: по полусекундам. Список пакетов не храним — у фильма их сотни тысяч."""

    def __init__(self, bins: list[int], step: float = STEP):
        self.step, self.cum = step, [0]
        for b in bins:
            self.cum.append(self.cum[-1] + b)

    @property
    def total(self) -> int:
        return self.cum[-1]

    def before(self, t: float) -> int:
        return self.cum[max(0, min(len(self.cum) - 1, int(t / self.step)))]

    @classmethod
    def from_packets(cls, packets, step: float = STEP) -> "Weights":
        bins: list[int] = []
        for when, size in packets:
            i = max(0, int(when / step))
            if i >= len(bins):
                bins.extend([0] * (i + 1 - len(bins)))
            bins[i] += size
        return cls(bins, step)


def _probe_packets(path: str, is_audio: bool) -> tuple[list[float], Weights] | None:
    """(времена ключевых кадров, вес видео по времени) — времена от начала файла, как их видит ffmpeg.
    Вывод ffprobe читаем построчно, не держа его целиком в памяти."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "packet=codec_type,stream_index,pts_time,dts_time,size,flags:format=start_time",
           "-of", "compact=p=0:nk=0", path]
    main_type = "audio" if is_audio else "video"
    start, main, keys, bins = 0.0, None, [], []
    try:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1 << 20) as proc:
            for line in proc.stdout:
                d = dict(kv.split("=", 1) for kv in line.rstrip("\n").split("|") if "=" in kv)
                kind = d.get("codec_type")
                if kind is None:
                    if "start_time" in d:
                        try:
                            start = float(d["start_time"])
                        except ValueError:
                            pass
                    continue
                if kind not in ("video", "audio"):
                    continue
                try:
                    when = float(d["pts_time"] if d.get("pts_time") not in (None, "N/A") else d["dts_time"])
                    size = int(d["size"])
                except (KeyError, ValueError):
                    continue
                i = max(0, int(when / STEP))
                if i >= len(bins):
                    if i > 10_000_000:          # больше 58 суток — что-то не так с временем, не разбираем
                        continue
                    bins.extend([0] * (i + 1 - len(bins)))
                bins[i] += size
                if kind == main_type:
                    main = d.get("stream_index") if main is None else main
                    if d.get("stream_index") == main and "K" in d.get("flags", ""):
                        keys.append(when)
            proc.wait(timeout=1800)
            if proc.returncode != 0:
                return None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if not bins or not keys:
        return None
    shift = int(start / STEP) if start > 0 else 0       # время от начала файла, как его видит ffmpeg при нарезке
    return sorted(k - start for k in set(keys)), Weights(bins[shift:])


def plan_cuts(keys: list[float], weights, budget: int) -> list[float] | None:
    """Где резать (по ключевым кадрам), чтобы каждая часть весила не больше budget: сначала наименьшее число
    частей, затем — по возможности равные части. None — не получается (между ключевыми кадрами больше budget).
    weights — Weights или список (время, вес) пакетов."""
    if not isinstance(weights, Weights):
        weights = Weights.from_packets(weights)
    total, bytes_before = weights.total, weights.before

    def greedy(limit: int) -> list[float] | None:
        cuts, start_bytes, best = [], 0, None
        for k in keys:
            if k <= 0:
                continue
            if bytes_before(k) - start_bytes <= limit:
                best = k
                continue
            if best is None or (cuts and best == cuts[-1]):
                return None
            cuts.append(best)
            start_bytes = bytes_before(best)
            if bytes_before(k) - start_bytes > limit:
                return None
            best = k
        if total - start_bytes > limit:
            if best is None or (cuts and best == cuts[-1]):
                return None
            cuts.append(best)
            if total - bytes_before(best) > limit:
                return None
        return cuts

    fewest = greedy(budget)
    if fewest is None:
        return None
    n = len(fewest) + 1
    for share in (1.01, 1.03, 1.06, 1.1, 1.2):          # те же n частей, но поровну — если ключевые кадры позволяют
        even = greedy(min(budget, int(total / n * share)))
        if even is not None and len(even) + 1 == n:
            return even
    return fewest


def _segment(path: str, out_dir: str, maps: list[str], args: list[str]) -> list[str]:
    ext = path.rsplit(".", 1)[-1]
    for old in glob.glob(os.path.join(out_dir, "part_*")):
        os.remove(old)
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", path, *maps, "-c", "copy", "-f", "segment", *args,
           "-reset_timestamps", "1", "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart",
           os.path.join(out_dir, f"part_%03d.{ext}")]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=3000)
    files = sorted(glob.glob(os.path.join(out_dir, "part_*")))
    if res.returncode != 0 or not files:
        log.error("ffmpeg split failed: %s", res.stderr[-500:])
        raise DownloadError("Не удалось разделить видео на части.", retry=BUG)
    return files


def _split_by_size(path: str, out_dir: str, part_bytes: int, maps: list[str], is_audio: bool) -> list[Part] | None:
    found = _probe_packets(path, is_audio)
    if not found:
        return None
    keys, weights = found
    budget = int(part_bytes * PAYLOAD_SHARE)
    for _attempt in range(3):
        cuts = plan_cuts(keys, weights, budget)
        if cuts is None:
            return None
        if not cuts:                                    # помещается целиком — режем не мы
            return None
        times = ",".join(f"{max(0.0, c - 0.001):.3f}" for c in cuts)   # чуть раньше кадра: разрез ровно на нём
        files = _segment(path, out_dir, maps, ["-segment_times", times])
        if all(os.path.getsize(f) <= part_bytes for f in files):
            return [Part(f, int(round(_duration(f))), os.path.getsize(f)) for f in files]
        budget = int(budget * 0.95)                     # служебных данных оказалось больше — чуть меньше части
    return None


def _split_sync(path: str, out_dir: str, part_bytes: int, duration: float, is_audio: bool) -> list[Part]:
    os.makedirs(out_dir, exist_ok=True)
    maps = ["-map", "0:a:0"] if is_audio else ["-map", "0:v:0", "-map", "0:a:0?"]
    try:
        parts = _split_by_size(path, out_dir, part_bytes, maps, is_audio)
    except DownloadError:
        parts = None
    if parts:
        return parts
    log.warning("split by size did not work for %s, falling back to split by time", path)
    return _split_by_time(path, out_dir, part_bytes, duration, is_audio)


def _split_by_time(path: str, out_dir: str, part_bytes: int, duration: float, is_audio: bool) -> list[Part]:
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
            raise DownloadError("Не удалось разделить видео на части.", retry=BUG)
        if all(os.path.getsize(f) <= part_bytes for f in files):
            return [Part(f, int(round(_duration(f))), os.path.getsize(f)) for f in files]
        if seg <= 2.0:
            break
        seg *= 0.7  # какая-то часть вышла больше лимита — режем мельче
    raise DownloadError("Не удалось разделить видео на части подходящего размера — выберите качество ниже.")


async def split_media(path: str, out_dir: str, part_bytes: int, duration: float = 0, is_audio: bool = False) -> list[Part]:
    """Разрезать файл на части не больше part_bytes. Исходный файл не трогает."""
    return await asyncio.to_thread(_split_sync, path, out_dir, part_bytes, duration, is_audio)

"""Скачивание видео/аудио с YouTube (и других площадок — app/services/platforms.py) через yt-dlp.

Против блокировок: PO-токены (сервис bgutil) + JS-рантайм node + опционально прокси.
Видео с других площадок качается по ссылке (url=…); без неё — YouTube по номеру видео.
"""
import asyncio
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import yt_dlp

from app.services import ytdlp_fixes
from app.services.errors import BUG, SHORT, TEMP, Retryable

log = logging.getLogger(__name__)
ytdlp_fixes.apply()   # заплатки к ошибкам yt-dlp, которые ещё не исправлены в нём самом

QUALITIES = ["360", "480", "720", "1080", "best", "audio"]
QUALITY_LABELS = {"360": "360p", "480": "480p", "720": "720p", "1080": "1080p",
                  "best": "Максимум", "audio": "Только звук"}
AUDIO_DEFAULTS = {"orig": "Оригинал", "ru": "Русская", "en": "Английская"}


class DownloadError(Retryable):
    """Ошибка, которую можно показать пользователю."""
    direct_blocked: bool = False


class Blocked(DownloadError):
    retry = TEMP


class PlaylistGone(DownloadError):
    """Плейлиста нет или он закрыт (личный)."""


@dataclass
class AudioTrack:
    lang: str
    name: str
    is_original: bool


@dataclass
class ProbeResult:
    video_id: str
    title: str
    duration: int
    sizes: dict[str, int] = field(default_factory=dict)  # quality -> примерный размер в байтах
    audio_tracks: list[AudioTrack] = field(default_factory=list)
    author: str | None = None


@dataclass
class DownloadedFile:
    path: str
    is_audio: bool
    title: str
    duration: int
    width: int | None
    height: int | None
    size: int
    via_proxy: bool = False
    direct_blocked: bool = False
    author: str | None = None
    description: str | None = None
    chapters: list | None = None  # [[начало в секундах, название], …] — главы, которые автор разметил на YouTube
    est_exact: int = 0            # из оценки до скачивания: точно известная часть размера…
    est_approx: dict = field(default_factory=dict)   # …и примерная по видам форматов {"hls": байт} — для поправки
    reserved: int = 0             # сколько места на диске обещано этому скачиванию (освободить: release_space)


def chapter_list(info: dict) -> list:
    """Главы видео из данных yt-dlp: [[начало в секундах, название], …]."""
    out = []
    for c in info.get("chapters") or []:
        try:
            out.append([int(c.get("start_time") or 0), str(c.get("title") or "").strip()])
        except (TypeError, ValueError, AttributeError):
            continue
    return [c for c in out if c[1]]


def format_selector(quality: str, audio: str, any_site: bool = False) -> str:
    """Строка выбора форматов yt-dlp. audio: 'orig' или код языка.
    any_site — не YouTube: там часто нет отдельной звуковой дорожки, звук берём из обычного видео."""
    if audio == "orig":
        # yt-dlp по умолчанию ставит оригинальную дорожку первой
        audios = ["ba[ext=m4a]", "ba"]
    else:
        audios = [f"ba[language^={audio}][ext=m4a]", f"ba[language^={audio}]", "ba[ext=m4a]", "ba"]
    if quality == "audio":
        return "/".join(audios + (["b[height<=480]", "w"] if any_site else []))
    if quality == "best":
        videos, fallback = ["bv*"], "b"
    else:
        h = int(quality)
        videos = [f"bv*[height<={h}][vcodec^=avc1]", f"bv*[height<={h}]"]
        fallback = f"b[height<={h}]/b"
    return "/".join(f"{v}+{a}" for v in videos for a in audios) + "/" + fallback


def _fmt_size(f: dict, duration: float) -> int:
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 1000 / 8 * duration
    return int(size or 0)


# Точный размер площадка сообщает не всегда. У HLS-потоков (YouTube всё чаще отдаёт именно их) есть только пиковая
# скорость потока, и размер по ней выходит в 2–3 раза больше настоящего. Поэтому примерную часть оценки умножаем
# на поправку: она уточняется после каждого скачивания (app/downloads.learn_size), а пока данных нет — берём эту.
DEFAULT_RATIOS = {"hls": 0.5, "approx": 1.0}


def approx_kind(f: dict) -> str | None:
    """None — размер точный; иначе вид примерной оценки: 'hls' (по пиковой скорости) или 'approx'."""
    if f.get("filesize"):
        return None
    return "hls" if str(f.get("protocol") or "").startswith("m3u8") else "approx"


def estimate(fmts: list[dict], duration: float, ratios: dict | None = None) -> tuple[int, int, dict[str, int]]:
    """(размер с поправкой, точная часть, примерная часть по видам) для набора форматов, которые будут скачаны."""
    exact, approx = 0, {}
    for f in fmts:
        size = _fmt_size(f, duration)
        kind = approx_kind(f)
        if kind is None:
            exact += size
        else:
            approx[kind] = approx.get(kind, 0) + size
    r = {**DEFAULT_RATIOS, **(ratios or {})}
    return int(exact + sum(v * r.get(k, 1.0) for k, v in approx.items())), exact, approx


def summarize_formats(info: dict) -> ProbeResult:
    formats = info.get("formats") or []
    duration = int(info.get("duration") or 0)
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    videos = [f for f in formats if f.get("vcodec") not in (None, "none") and f.get("height")]

    # аудиодорожки (у видео с дубляжом их несколько)
    tracks: dict[str, AudioTrack] = {}
    for f in audios:
        lang = f.get("language")
        if not lang:
            continue
        note = (f.get("format_note") or "").lower()
        is_orig = "original" in note or (f.get("language_preference") or 0) >= 10
        name = (f.get("format_note") or lang).split(",")[0].replace("original", "").replace("(default)", "").strip() or lang
        prev = tracks.get(lang)
        tracks[lang] = AudioTrack(lang, name, is_orig or (prev.is_original if prev else False))
    track_list = sorted(tracks.values(), key=lambda t: (not t.is_original, t.lang))

    best_audio = max((_fmt_size(f, duration) for f in audios if f.get("ext") == "m4a"), default=0) \
        or max((_fmt_size(f, duration) for f in audios), default=0)
    max_h = max((f["height"] for f in videos), default=0)
    sizes: dict[str, int] = {}
    for q in ("360", "480", "720", "1080"):
        h = int(q)
        if max_h < h and q != "360":
            continue
        cands = [f for f in videos if f["height"] <= h]
        avc = [f for f in cands if str(f.get("vcodec", "")).startswith("avc1")] or cands
        if avc:
            best = max(avc, key=lambda f: (f["height"], f.get("tbr") or 0))
            sizes[q] = _fmt_size(best, duration) + (best_audio if best.get("acodec") in (None, "none") else 0)
    if videos:
        top = max(videos, key=lambda f: (f["height"], f.get("tbr") or 0))
        sizes["best"] = _fmt_size(top, duration) + best_audio
    sizes["audio"] = best_audio
    return ProbeResult(info.get("id", ""), info.get("title") or "", duration, sizes, track_list)


def selected_formats(ydl, info: dict, quality: str, audio: str = "orig", any_site: bool = False) -> list[dict]:
    """Какие форматы yt-dlp реально скачает для этого качества (видео + звук), по тем же правилам выбора."""
    formats = info.get("formats") or []
    if not formats:
        return []
    ctx = {
        "formats": formats,
        "has_merged_format": any("none" not in (f.get("acodec"), f.get("vcodec")) for f in formats),
        "incomplete_formats": (all(f.get("vcodec") == "none" for f in formats)
                               or all(f.get("acodec") == "none" for f in formats)),
    }
    try:
        chosen = next(iter(ydl.build_format_selector(format_selector(quality, audio, any_site))(ctx)), None)
    except Exception:  # noqa: BLE001 — оценка не должна ломать выбор качества
        return []
    if not chosen:
        return []
    return chosen.get("requested_formats") or [chosen]


def selector_sizes(ydl, info: dict, any_site: bool = False, ratios: dict | None = None) -> dict[str, int]:
    """Размер каждого варианта ровно по тем форматам, которые будут скачаны.
    Качество, которое даёт тот же файл, что и вариант пониже (видео не бывает в таком разрешении), не показываем."""
    duration = info.get("duration") or 0
    sizes: dict[str, int] = {}
    seen: set[tuple] = set()
    for q in ("360", "480", "720", "1080", "best"):
        fmts = selected_formats(ydl, info, q, any_site=any_site)
        if not fmts:
            continue
        key = tuple(sorted(str(f.get("format_id")) for f in fmts))
        if key in seen:
            continue
        seen.add(key)
        sizes[q] = estimate(fmts, duration, ratios)[0]
    audio = selected_formats(ydl, info, "audio", any_site=any_site)
    if audio:
        sizes["audio"] = estimate(audio, duration, ratios)[0]
    return sizes


class OverallProgress:
    """yt-dlp качает видео и звук отдельными файлами и сообщает прогресс по каждому.
    Сводим в один общий: «скачано X из Y» по всему видео, а не по текущей дорожке."""

    def __init__(self, on_progress: Callable[[int, int], None] | None, expected: int = 0):
        self.on_progress, self.expected = on_progress, expected
        self.done: dict[str, int] = {}
        self.total: dict[str, int] = {}

    def __call__(self, d: dict) -> None:
        if not self.on_progress or d.get("status") not in ("downloading", "finished"):
            return
        name = d.get("filename") or ""
        total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        self.total[name] = total
        self.done[name] = total if d.get("status") == "finished" and total else int(d.get("downloaded_bytes") or 0)
        done = sum(self.done.values())
        self.on_progress(done, max(self.expected, sum(self.total.values()), done))


class Downloader:
    def __init__(self, downloads_dir: str, max_bytes: int, bgutil_url: str | None = None,
                 proxy: str | None = None):
        self.dir = downloads_dir
        self.max_bytes = max_bytes
        self.bgutil_url = bgutil_url
        self.proxy = proxy
        # поправки к примерным размерам: {"YouTube": {"hls": 0.4}, …} — воркер обновляет перед каждой задачей
        self.size_ratios: dict[str, dict] = {}
        os.makedirs(self.dir, exist_ok=True)

    def _ratios(self, url: str | None) -> dict:
        r = self.size_ratios.get(site_name(url)) if isinstance(self.size_ratios, dict) else None
        return r if isinstance(r, dict) else {}

    def _opts(self, use_proxy: bool) -> dict:
        o: dict = {
            "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
            "js_runtimes": {"node": {"path": None}},
            "retries": 5, "fragment_retries": 10, "concurrent_fragment_downloads": 4,
        }
        if self.bgutil_url:
            o["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [self.bgutil_url]}}
        if use_proxy and self.proxy:
            o["proxy"] = self.proxy
        return o

    def _with_fallback(self, fn, url: str | None = None):
        """Сначала напрямую (быстро и бесплатно), при отказе YouTube — через прокси.
        Возвращает (результат, через_прокси, напрямую_заблокировано)."""
        try:
            return fn(False), False, False
        except yt_dlp.utils.DownloadError as e:
            err = _user_error(e, url)
            blocked = isinstance(err, Blocked)
            if not self.proxy:
                err.direct_blocked = blocked
                raise err from e
            log.warning("direct yt-dlp failed (%s), retrying via proxy", e)
            try:
                return fn(True), True, blocked
            except yt_dlp.utils.DownloadError as e2:
                err2 = _user_error(e2, url)
                err2.direct_blocked = blocked
                raise err2 from e2

    # --- probe ---
    def _probe_sync(self, video_id: str, url: str | None = None) -> ProbeResult:
        def run(use_proxy):
            with yt_dlp.YoutubeDL(self._opts(use_proxy)) as ydl:
                info = ydl.extract_info(url or _url(video_id), download=False)
                return info, selector_sizes(ydl, info, any_site=bool(url), ratios=self._ratios(url))
        (info, sizes), *_ = self._with_fallback(run, url)
        result = summarize_formats(info)  # аудиодорожки и запасная оценка
        result.video_id = video_id
        if url:
            result.audio_tracks = []      # выбор дорожки — только у YouTube
            result.author = info.get("uploader") or info.get("channel") or None
        if sizes:
            result.sizes = sizes
        return result

    async def probe(self, video_id: str, url: str | None = None) -> ProbeResult:
        return await asyncio.to_thread(self._probe_sync, video_id, url)

    # --- список видео канала (для страниц дальше 15 последних из RSS) ---
    def _uploads_sync(self, channel_id: str, start: int, count: int) -> list[dict]:
        url = "https://www.youtube.com/playlist?list=UULF" + channel_id[2:]

        def run(use_proxy):
            o = {**self._opts(use_proxy), "extract_flat": "in_playlist",
                 "playlist_items": f"{start + 1}-{start + count}"}
            with yt_dlp.YoutubeDL(o) as ydl:
                return ydl.extract_info(url, download=False)
        info = self._with_fallback(run)[0]
        return [{"id": e["id"], "title": e.get("title") or e["id"], "duration": int(e["duration"]) if e.get("duration") else None}
                for e in (info.get("entries") or []) if e and e.get("id")]

    async def uploads(self, channel_id: str, start: int, count: int) -> list[dict]:
        return await asyncio.to_thread(self._uploads_sync, channel_id, start, count)

    # --- плейлист, за которым следит пользователь (app/playlists.py) ---
    def _playlist_sync(self, playlist_id: str, limit: int) -> tuple[str, list[str]]:
        url = f"https://www.youtube.com/playlist?list={playlist_id}"

        def run(use_proxy):
            o = {**self._opts(use_proxy), "extract_flat": "in_playlist", "playlistend": limit, "noplaylist": False}
            with yt_dlp.YoutubeDL(o) as ydl:
                return ydl.extract_info(url, download=False)
        try:
            info = run(False)
        except yt_dlp.utils.DownloadError as e:
            low = str(e).lower()
            if any(w in low for w in ("does not exist", "private", "unavailable", "not found", "404")):
                raise PlaylistGone("Плейлист не найден или закрыт.") from e
            if not self.proxy:
                raise _user_error(e) from e
            log.warning("playlist %s direct failed (%s), retrying via proxy", playlist_id, e)
            try:
                info = run(True)
            except yt_dlp.utils.DownloadError as e2:
                raise _user_error(e2) from e2
        ids, seen = [], set()
        for e in info.get("entries") or []:
            vid = e.get("id") if isinstance(e, dict) else None
            if vid and len(vid) == 11 and vid not in seen:
                seen.add(vid)
                ids.append(vid)
        return str(info.get("title") or playlist_id), ids

    async def playlist(self, playlist_id: str, limit: int = 500) -> tuple[str, list[str]]:
        """(название, номера видео по порядку плейлиста) — без скачивания самих видео."""
        return await asyncio.to_thread(self._playlist_sync, playlist_id, limit)

    # --- download ---
    def _download_sync(self, video_id: str, quality: str, audio: str,
                       on_progress: Callable[[int, int], None] | None, url: str | None = None) -> DownloadedFile:
        def run(use_proxy):
            o = self._opts(use_proxy)
            o["format"] = format_selector(quality, audio, any_site=bool(url))
            o["outtmpl"] = os.path.join(self.dir, f"{video_id.lstrip('.')}-{quality}-{audio}-{int(time.time())}.%(ext)s")
            if quality == "audio":
                o["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}]
            else:
                o["merge_output_format"] = "mp4"
            progress = OverallProgress(on_progress)
            o["progress_hooks"] = [progress]
            with yt_dlp.YoutubeDL(o) as ydl:
                info = ydl.extract_info(url or _url(video_id), download=False)
                est, est_exact, est_approx = estimate(info.get("requested_formats") or [info], info.get("duration") or 0,
                                                      self._ratios(url))
                progress.expected = est
                if est > self.max_bytes:
                    raise TooBig(est, self.max_bytes)
                # видео и звук по отдельности, склейка, потом ещё и нарезка; освобождает задача после отправки
                reserved = check_space(self.dir, est * 2.2, reserve=True)
                try:
                    info = ydl.process_ie_result(info, download=True)
                except BaseException:
                    release_space(reserved)
                    raise
            req = (info.get("requested_downloads") or [{}])[0]
            path = req.get("filepath") or req.get("_filename")
            if not path or not os.path.exists(path):
                release_space(reserved)
                raise DownloadError("Файл не скачался.", retry=TEMP)
            size = os.path.getsize(path)
            if size > self.max_bytes:
                os.remove(path)
                release_space(reserved)
                raise TooBig(size, self.max_bytes)
            return DownloadedFile(path, quality == "audio", info.get("title") or video_id,
                                  int(info.get("duration") or 0), info.get("width"), info.get("height"), size,
                                  author=info.get("channel") or info.get("uploader"),
                                  description=info.get("description"), chapters=chapter_list(info),
                                  est_exact=est_exact, est_approx=est_approx, reserved=reserved)
        f, via_proxy, blocked = self._with_fallback(run, url)
        f.via_proxy, f.direct_blocked = via_proxy, blocked
        return f

    async def download(self, video_id: str, quality: str, audio: str,
                       on_progress: Callable[[int, int], None] | None = None, url: str | None = None) -> DownloadedFile:
        return await asyncio.to_thread(self._download_sync, video_id, quality, audio, on_progress, url)

    def cleanup(self, older_than_s: int = 3600) -> None:
        now = time.time()
        for name in os.listdir(self.dir):
            p = os.path.join(self.dir, name)
            try:
                if now - os.path.getmtime(p) >= older_than_s:
                    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
            except OSError:
                pass


class TooBig(DownloadError):
    def __init__(self, size: int, limit: int = 0):
        self.size = size
        limit_text = f" — больше {human_size(limit)}" if limit else ""
        super().__init__(f"Файл получается {human_size(size)}{limit_text}: такое большое видео бот не скачивает "
                         "даже частями. Выберите качество пониже.")


NO_SPACE = ("На сервере сейчас не хватает места для такого большого видео. Выберите качество пониже "
            "или попробуйте позже.")

# Место, которое уже обещано идущим скачиваниям (их может быть несколько одновременно): иначе каждое по отдельности
# решит, что места хватает, а вместе они заполнят диск.
_space_lock = threading.Lock()
_reserved = 0


def reserved_space() -> int:
    return _reserved


def check_space(path: str, need: float, reserve: bool = False, own: int = 0) -> int:
    """Хватит ли места на диске с учётом других идущих скачиваний (own — уже обещанное этому же скачиванию).
    reserve=True — запомнить обещание и вернуть его размер (потом release_space). Нет места — понятная ошибка
    человеку, а владельцу — запись в журнал (придёт в Telegram)."""
    global _reserved
    if need <= 0:
        return 0
    with _space_lock:
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            return 0
        others = max(0, _reserved - own)
        if free - others < need:
            log.error("Мало места на диске для скачивания: нужно ~%s, свободно %s, обещано другим скачиваниям %s",
                      human_size(int(need)), human_size(free), human_size(others))
            raise DownloadError(NO_SPACE, retry=TEMP)
        if not reserve:
            return 0
        _reserved += int(need)
        return int(need)


def release_space(amount: int) -> None:
    global _reserved
    if amount > 0:
        with _space_lock:
            _reserved = max(0, _reserved - amount)


SITES = (("rutube.ru", "RuTube"), ("vk.com", "VK"), ("vk.ru", "VK"), ("vkvideo.ru", "VK"),
         ("instagram.com", "Instagram"), ("instagr.am", "Instagram"), ("tiktok.com", "TikTok"), ("x.com", "X"),
         ("twitter.com", "X"), ("dzen.ru", "Дзен"), ("zen.yandex.ru", "Дзен"), ("ok.ru", "Одноклассники"),
         ("likee.video", "Likee"), ("pinterest.com", "Pinterest"), ("pin.it", "Pinterest"),
         ("facebook.com", "Facebook"), ("fb.watch", "Facebook"), ("twitch.tv", "Twitch"))
STRICT_SITES = ("Instagram", "TikTok", "Facebook", "X")   # часто не отдают видео серверам без входа


def _url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def site_name(url: str | None) -> str:
    from urllib.parse import urlsplit
    host = (urlsplit(url or "").hostname or "").lower()
    for domain, name in SITES:
        if host == domain or host.endswith("." + domain):
            return name
    return "YouTube" if not url else "сайта"


def _other_site_error(msg: str, site: str) -> DownloadError:
    low = msg.lower()
    if "unsupported url" in low:
        return DownloadError("Эту ссылку скачать не получится — пришлите ссылку на само видео.")
    if "no video" in low or "there is no video" in low:
        return DownloadError("В этой публикации нет видео.")
    if site in STRICT_SITES and any(w in low for w in ("login", "log in", "rate-limit", "rate limit", "not available",
                                                       "cookies", "401", "403", "ip address", "blocked")):
        return Blocked(f"{site} не отдал это видео: закрытый профиль или {site} просит войти в аккаунт. "
                       "Попробуйте позже или другое видео.", retry=SHORT)
    if "registered users" in low or "login" in low or "sign in" in low or "authoriz" in low:
        return Blocked(f"Это видео доступно только после входа в аккаунт ({site}) — скачать не получится.",
                       retry=None)
    if "private" in low or ("access" in low and "denied" in low):
        return DownloadError("Видео закрыто автором — скачать нельзя.")
    if "live" in low and "not" not in low:
        return DownloadError("Прямые эфиры скачивать нельзя — дождитесь записи.")
    if any(w in low for w in ("not found", "404", "unavailable", "removed", "deleted")):
        return DownloadError("Видео не найдено — удалено или закрыто.")
    if "geo" in low or "country" in low:
        return DownloadError(f"Это видео недоступно в стране, где работает бот ({site}).")
    return DownloadError(f"Не удалось скачать видео ({site}). Попробуйте позже.", retry=BUG)


def _user_error(e: Exception, url: str | None = None) -> DownloadError:
    msg = str(e)
    if url:
        return _other_site_error(msg, site_name(url))
    if "Sign in to confirm" in msg or "bot" in msg.lower() or "403" in msg:
        return Blocked("YouTube временно не отдаёт это видео серверу.")
    if "Private video" in msg or "unavailable" in msg.lower():
        return DownloadError("Видео недоступно (удалено или приватное).")
    if "age" in msg.lower() and "confirm" in msg.lower():
        return DownloadError("Видео с возрастным ограничением — скачать нельзя.")
    if "live" in msg.lower():
        return DownloadError("Прямые эфиры скачивать нельзя — дождитесь записи.")
    return DownloadError("Не удалось скачать видео.", retry=BUG)


def human_size(n: int) -> str:
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} ГБ"
    return f"{max(1, round(n / 1024 ** 2))} МБ"

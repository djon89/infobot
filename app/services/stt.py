"""Распознавание речи: из видео или звука — текст с таймкодами. Нужен там, где нет субтитров: YouTube без
субтитров, Instagram, TikTok, VK и другие площадки, файлы и голосовые, которые присылают боту.

Как у сервисов-транскрибаторов: из файла вынимаем только звук (ffmpeg: моно, 16 кГц, mp3 32 кбит/с — час звука
≈ 14 МБ), режем на куски по 10 минут и распознаём их параллельно, потом склеиваем, сдвигая таймкоды.

Чем распознаём:
- по умолчанию — через OpenRouter (ключ уже есть): модель Google Gemini слушает звук и пишет текст с [мм:сс];
  примерно $0.1–0.2 за час звука. Модель выбирается сама (новейшая Gemini Flash со звуком), её можно задать
  настройкой stt_model (/set);
- если в .env есть WHISPER_API_KEY — Whisper по OpenAI-совместимому API (по умолчанию Groq,
  whisper-large-v3-turbo: около $0.04 за час и точные таймкоды). WHISPER_BASE_URL/WHISPER_MODEL — для другого сервиса.
"""
import asyncio
import base64
import glob
import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass

import httpx

from app import llm_usage

from app.services.errors import TEMP

from .transcript.base import Segment, Transcript, TranscriptError

log = logging.getLogger(__name__)

CHUNK_SEC = 600                 # кусок звука на один запрос: 10 минут
PARALLEL = 4                    # сколько кусков распознаём одновременно
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_MODEL = "google/gemini-2.5-flash"
TIMEOUT = httpx.Timeout(300, connect=20)
NO_SPEECH = "(нет речи)"

PROMPT = (
    "Расшифруй речь из этого аудио дословно, на языке оригинала. Не переводи, не пересказывай, не сокращай "
    "и ничего не добавляй от себя. Слова-паразиты и повторы можно убрать, смысл и формулировки — нет.\n"
    "Разбей текст на фразы по 1–3 предложения. Перед каждой фразой поставь время её начала от начала этого "
    "аудио в формате [мм:сс], каждую фразу — с новой строки. Если говорят несколько человек и это слышно, "
    "начинай реплику нового человека с новой строки.\n"
    f"Если речи нет (только музыка или тишина) — ответь одной строкой: [00:00] {NO_SPEECH}\n"
    "Отвечай только расшифровкой, без вступлений и пояснений."
)
_LINE = re.compile(r"^\s*\[(?:(\d{1,2}):)?(\d{1,3}):(\d{2})(?:[.,]\d+)?\]\s*(.*)$")


class SttError(TranscriptError):
    """Не получилось распознать речь (текст можно показать пользователю)."""


@dataclass
class Audio:
    """Звук, подготовленный к распознаванию: куски по CHUNK_SEC и общая длительность."""
    dir: str
    parts: list[str]
    duration: float

    def cleanup(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


# ---------- звук ----------

async def _run(*cmd: str, timeout: float = 1800) -> tuple[int, bytes]:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise SttError("Слишком долго обрабатывался звук.") from None
    return proc.returncode, out if proc.returncode == 0 else err


async def duration_of(path: str) -> float:
    code, out = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path,
                           timeout=120)
    try:
        return float(json.loads(out)["format"]["duration"]) if code == 0 else 0.0
    except (ValueError, KeyError, TypeError):
        return 0.0


async def prepare(src: str, workdir: str | None = None) -> Audio:
    """Вынуть звук из видео или аудио и нарезать на куски по 10 минут (один проход ffmpeg)."""
    d = tempfile.mkdtemp(prefix="stt-", dir=workdir)
    code, err = await _run("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                           "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
                           "-f", "segment", "-segment_time", str(CHUNK_SEC), "-reset_timestamps", "1",
                           os.path.join(d, "part%04d.mp3"))
    parts = sorted(glob.glob(os.path.join(d, "part*.mp3")))
    if code != 0 or not parts:
        shutil.rmtree(d, ignore_errors=True)
        low = err.decode(errors="replace").lower()
        log.warning("ffmpeg audio extract failed: %s", low[-500:])
        if "does not contain any stream" in low or "output file #0 does not contain" in low or "matches no streams" in low:
            raise SttError("В этом файле нет звука.")
        raise SttError("Не получилось достать звук из файла.")
    return Audio(d, parts, await duration_of(src) or len(parts) * CHUNK_SEC)


# ---------- распознавание ----------

def parse_lines(text: str, offset: float, limit: float | None = None) -> list[Segment]:
    """«[01:15] текст» → Segment(offset + 75, «текст»). Строки без времени дописываем к предыдущей фразе.
    Время за пределами куска (модель ошиблась) прижимаем к его концу."""
    out: list[Segment] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _LINE.match(line)
        if m:
            h, mm, ss, body = m.groups()
            t = int(h or 0) * 3600 + int(mm) * 60 + int(ss)
            if limit is not None:
                t = min(t, max(0, int(limit) - 1))
            body = body.strip()
            if body and body != NO_SPEECH:
                out.append(Segment(offset + t, body))
        elif out:
            out[-1] = Segment(out[-1].start, out[-1].text + " " + line)
        elif line != NO_SPEECH:
            out.append(Segment(offset, line))
    return out


def language_of(text: str) -> str:
    letters = [c for c in text[:4000] if c.isalpha()]
    if not letters:
        return "und"
    cyr = sum("а" <= c.lower() <= "я" or c.lower() == "ё" for c in letters) / len(letters)
    return "ru" if cyr > 0.5 else ("en" if all(c.isascii() for c in letters[:500]) else "und")


class OpenRouterStt:
    """Gemini через OpenRouter: звук — частью сообщения (input_audio), ответ — строки «[мм:сс] текст»."""

    def __init__(self, api_key: str, model: str, client: httpx.AsyncClient | None = None):
        self.key, self.model, self.client = api_key, model, client
        self.name = f"openrouter:{model}"

    async def chunk(self, path: str, offset: float, length: float) -> list[Segment]:
        with open(path, "rb") as f:
            data = base64.b64encode(f.read()).decode()
        body = {"model": self.model, "temperature": 0, "max_tokens": 16000,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": PROMPT},
                    {"type": "input_audio", "input_audio": {"data": data, "format": "mp3"}}]}]}
        headers = {"Authorization": f"Bearer {self.key}"}
        try:
            if self.client is not None:
                r = await self.client.post(OPENROUTER_URL, json=body, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=TIMEOUT) as c:
                    r = await c.post(OPENROUTER_URL, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise SttError("Сервис распознавания речи не ответил.", retry=TEMP) from e
        try:
            res = r.json()
        except ValueError:
            res = None
        err = (res or {}).get("error") if isinstance(res, dict) else None
        if r.status_code >= 400 or not isinstance(res, dict) or err:
            msg = str((err or {}).get("message") if isinstance(err, dict) else err or r.text[:200])
            log.error("openrouter stt %s: %s %s", self.model, r.status_code, msg[:300])
            if r.status_code == 402:
                raise SttError("На счёте OpenRouter закончились деньги — распознать речь не получилось.", retry=TEMP)
            raise SttError("Не получилось распознать речь.", retry=TEMP)
        u = res.get("usage") or {}
        llm_usage.report(self.model, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0),
                         cost_usd=float(u.get("cost") or 0.0), provider="openrouter")
        choice = (res.get("choices") or [{}])[0] or {}
        text = ((choice.get("message") or {}).get("content") or "")
        if isinstance(text, list):      # иногда содержимое приходит частями
            text = "".join(p.get("text", "") for p in text if isinstance(p, dict))
        return parse_lines(text, offset, length)


class WhisperStt:
    """Whisper по OpenAI-совместимому API (Groq, OpenAI и др.): точные таймкоды фраз."""

    def __init__(self, api_key: str, base_url: str, model: str, usd_per_hour: float = 0.04,
                 client: httpx.AsyncClient | None = None):
        self.key, self.url, self.model = api_key, base_url.rstrip("/") + "/audio/transcriptions", model
        self.usd_per_hour, self.client = usd_per_hour, client
        self.name = f"whisper:{model}"

    async def chunk(self, path: str, offset: float, length: float) -> list[Segment]:
        with open(path, "rb") as f:
            files = {"file": (os.path.basename(path), f.read(), "audio/mpeg")}
        data = {"model": self.model, "response_format": "verbose_json", "temperature": "0"}
        headers = {"Authorization": f"Bearer {self.key}"}
        try:
            if self.client is not None:
                r = await self.client.post(self.url, data=data, files=files, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=TIMEOUT) as c:
                    r = await c.post(self.url, data=data, files=files, headers=headers)
        except httpx.HTTPError as e:
            raise SttError("Сервис распознавания речи не ответил.", retry=TEMP) from e
        if r.status_code >= 400:
            log.error("whisper stt %s: %s %s", self.model, r.status_code, r.text[:300])
            raise SttError("Не получилось распознать речь.", retry=TEMP)
        res = r.json()
        llm_usage.report(self.model, cost_usd=self.usd_per_hour * length / 3600, provider="whisper")
        segs = [Segment(offset + float(s.get("start") or 0), str(s.get("text") or "").strip())
                for s in res.get("segments") or [] if str(s.get("text") or "").strip()]
        if not segs and str(res.get("text") or "").strip():
            segs = [Segment(offset, str(res["text"]).strip())]
        return segs


async def transcribe(engine, audio: Audio, video_id: str, progress=None) -> Transcript:
    """Распознать все куски (по PARALLEL одновременно) и склеить в одну расшифровку."""
    sem = asyncio.Semaphore(PARALLEL)
    done = 0

    async def one(i: int, path: str) -> list[Segment]:
        nonlocal done
        start = i * CHUNK_SEC
        length = min(CHUNK_SEC, max(1.0, audio.duration - start))
        async with sem:
            for attempt in range(2):           # один повтор: у моделей бывают случайные сбои
                try:
                    segs = await engine.chunk(path, start, length)
                    break
                except SttError:
                    if attempt:
                        raise
                    await asyncio.sleep(2)
        done += 1
        if progress is not None:
            try:
                await progress(done, len(audio.parts))
            except Exception:  # noqa: BLE001 — прогресс не должен мешать распознаванию
                pass
        return segs

    results = await asyncio.gather(*(one(i, p) for i, p in enumerate(audio.parts)))
    segments = [s for part in results for s in part]
    if not segments:
        raise SttError("В видео не нашлось речи — расшифровывать нечего.")
    text = " ".join(s.text for s in segments)
    return Transcript(video_id=video_id, language=language_of(text), is_generated=True, segments=segments,
                      source=f"stt:{engine.name}")


# ---------- выбор движка ----------

def pick_model(models) -> str:
    """Новейшая Gemini Flash, которая принимает звук и отвечает текстом (без «lite», картинок и живого голоса)."""
    good = [m for m in models or [] if m.id.startswith("google/") and "flash" in m.id and "audio" in m.inputs
            and m.text_only and not m.free and not re.search(r"lite|image|live|tts|native-audio|exp", m.id)]
    return max(good, key=lambda m: m.created).id if good else DEFAULT_MODEL


async def engine_for(settings, rt=None):
    """Чем распознавать: Whisper, если задан его ключ, иначе Gemini через OpenRouter. None — ключей нет."""
    if getattr(settings, "whisper_api_key", None):
        return WhisperStt(settings.whisper_api_key, settings.whisper_base_url, settings.whisper_model,
                          settings.whisper_usd_per_hour)
    if not settings.openrouter_api_key:
        return None
    model = (getattr(rt, "stt_model", "") or "").strip() if rt is not None else ""
    if not model:
        from app.services.llm import catalog
        try:
            model = pick_model(await catalog.fetch())
        except Exception:  # noqa: BLE001 — каталог недоступен: берём проверенную модель
            model = DEFAULT_MODEL
    return OpenRouterStt(settings.openrouter_api_key, model)

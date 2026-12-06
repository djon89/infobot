"""/costs для владельца: сколько бот потратил за последние 30 дней — токены нейросети (и сколько это стоило бы
по Claude API), трафик сервера и прокси, расходы на одного активного пользователя и запас сервера.

Токены за прошлое — оценка по размерам текстов в базе (расшифровка и готовый конспект): до версии 1.18 бот
их не записывал. С 1.18 каждый запрос к модели записывается точно (таблица llm_usage) — эти цифры показаны
отдельно и со временем заменят оценку.
"""
import os
import shutil
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, func, select

from app import llm_usage
from app.db.models import DownloadLog, Job, LlmUsage, Video
from app.services.downloader import human_size

DAYS = 30
# Сколько символов приходится на один токен (новый токенизатор Claude): русский текст дробится мельче.
CHARS_PER_TOKEN = {"ru": 2.6, "other": 3.8}
CYRILLIC = ("ru", "uk", "be", "kk", "bg", "sr")
PROMPT_OVERHEAD = 5300     # символов: инструкция, схема ответа, название и служебные строки — у каждого конспекта
THINKING = 3000            # токенов: размышления модели перед ответом (средний уровень усилия) — оплачиваются как выход
DEEP_OVERHEAD = 1700
DEEP_OUTPUT = 3200
TRANSCRIPT_VIA_PROXY_MB = (0.5, 1.0)   # сколько трафика прокси уходит на одну расшифровку (страница видео + субтитры)
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")


def _cpt(language: str | None) -> float:
    return CHARS_PER_TOKEN["ru" if (language or "").split("-")[0] in CYRILLIC else "other"]


def _transcript_chars(v: Video) -> int:
    return sum(len(str(t)) + 9 for _, t in (v.segments or []))   # «[12:34] » перед каждой строкой


def estimate_summary(v: Video) -> tuple[int, int]:
    """(входные, выходные) токены одного конспекта по размерам текстов."""
    inp = (_transcript_chars(v) + PROMPT_OVERHEAD) / _cpt(v.language)
    out = len(v.summary or "") / CHARS_PER_TOKEN["ru"] + THINKING   # конспект всегда на русском
    return int(inp), int(out)


def estimate_deep(v: Video) -> tuple[int, int]:
    sections = 8
    try:
        import json
        sections = max(1, len(json.loads(v.summary or "{}").get("sections") or [])) or 8
    except ValueError:
        pass
    inp = (len(v.summary or "") + _transcript_chars(v) / sections + DEEP_OVERHEAD) / _cpt(v.language)
    return int(inp), DEEP_OUTPUT


def _usd(x: float) -> str:
    return f"${x:,.2f}" if x >= 0.995 else f"${x:.3f}" if x >= 0.0095 else f"${x:.4f}"


def _k(n: float) -> str:
    return f"{n / 1_000_000:.2f} млн" if n >= 1_000_000 else f"{n / 1000:.0f} тыс."


def _prices(inp: float, out: float) -> str:
    return " · ".join(f"{llm_usage.TITLES[m]} {_usd(llm_usage.price(m, inp, out))}" for m in MODELS)


def server_now() -> list[str]:
    """Запас сервера прямо сейчас: диск, память, загрузка процессора."""
    out = []
    try:
        du = shutil.disk_usage("/")
        out.append(f"💽 Диск: свободно {human_size(du.free)} из {human_size(du.total)}")
    except OSError:
        pass
    try:
        mem = dict(line.split(":", 1) for line in open("/proc/meminfo").read().splitlines() if ":" in line)
        total = int(mem["MemTotal"].split()[0]) * 1024
        avail = int(mem["MemAvailable"].split()[0]) * 1024
        out.append(f"🧠 Память: свободно {human_size(avail)} из {human_size(total)}")
    except (OSError, KeyError, ValueError):
        pass
    try:
        load, cpus = os.getloadavg()[1], os.cpu_count() or 1
        out.append(f"⚙️ Процессор: загрузка {load:.1f} из {cpus} ядер (среднее за 5 минут)")
    except OSError:
        pass
    return out


async def build_costs(s, owner_ids: list[int], days: int = DAYS) -> str:
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    lines = [f"💰 <b>Расходы бота за {days} дней</b>", ""]

    # ---------- нейросеть ----------
    jobs = (await s.execute(select(Job.kind, Job.target, Job.llm_provider, Job.user_id).where(
        Job.kind.in_(("youtube_summary", "deep_dive")), Job.status == "done", Job.created_at >= since))).all()
    summaries = [j for j in jobs if j.kind == "youtube_summary"]
    deeps = [j for j in jobs if j.kind == "deep_dive"]
    by_model = [j for j in jobs if j.llm_provider]           # делала модель (остальное — из готового кэша)
    vids = {j.target[:11] for j in by_model}
    videos = {v.id: v for v in (await s.execute(select(Video).where(Video.id.in_(vids)))).scalars()} if vids else {}
    est_in = est_out = 0
    n_sum = n_deep = 0
    for j in by_model:
        v = videos.get(j.target[:11])
        if not v or not v.segments:
            continue
        i, o = estimate_summary(v) if j.kind == "youtube_summary" else estimate_deep(v)
        est_in, est_out = est_in + i, est_out + o
        n_sum += j.kind == "youtube_summary"
        n_deep += j.kind == "deep_dive"
    lines.append("<b>🤖 Нейросеть</b>")
    lines.append(f"📝 Конспектов: {len(summaries)} (написала модель: {sum(1 for j in summaries if j.llm_provider)}, "
                 f"остальные — готовые из кэша, бесплатно)")
    if deeps:
        lines.append(f"🔍 Разборов частей: {len(deeps)} (моделью: {sum(1 for j in deeps if j.llm_provider)})")
    if n_sum + n_deep:
        lines.append(f"Оценка по размерам текстов: вход ≈ {_k(est_in)} токенов, выход ≈ {_k(est_out)}")
        lines.append(f"По API это стоило бы: {_prices(est_in, est_out)}")
        if n_sum:
            per_in = sum(estimate_summary(videos[j.target[:11]])[0] for j in by_model
                         if j.kind == "youtube_summary" and j.target[:11] in videos and videos[j.target[:11]].segments)
            per_out = sum(estimate_summary(videos[j.target[:11]])[1] for j in by_model
                          if j.kind == "youtube_summary" and j.target[:11] in videos and videos[j.target[:11]].segments)
            lines.append(f"Один конспект в среднем: ≈ {_k(per_in / n_sum)} на входе и {_k(per_out / n_sum)} на выходе "
                         f"→ {_prices(per_in / n_sum, per_out / n_sum)}")
    exact = (await s.execute(select(
        func.count(), func.coalesce(func.sum(LlmUsage.input_tokens + LlmUsage.cache_read + LlmUsage.cache_write), 0),
        func.coalesce(func.sum(LlmUsage.output_tokens), 0), func.coalesce(func.sum(LlmUsage.cost_usd), 0),
        func.min(LlmUsage.created_at)).where(LlmUsage.created_at >= since))).one()
    if exact[0]:
        first = exact[4] if exact[4].tzinfo else exact[4].replace(tzinfo=timezone.utc)
        lines.append(f"✅ Точно, по данным самой модели (с {first:%d.%m}): {exact[0]} запросов, вход {_k(exact[1])}, "
                     f"выход {_k(exact[2])} токенов → {_usd(exact[3])} по ценам API")
    else:
        lines.append("<i>Точные цифры от модели бот записывает с версии 1.18 — появятся после первых новых конспектов.</i>")
    lines.append("")

    # ---------- трафик ----------
    dl = (await s.execute(select(
        func.count().filter(DownloadLog.ok & ~DownloadLog.cached),
        func.coalesce(func.sum(case((DownloadLog.ok & ~DownloadLog.cached, DownloadLog.bytes), else_=0)), 0),
        func.count().filter(DownloadLog.cached),
        func.coalesce(func.sum(case((DownloadLog.via_proxy, DownloadLog.bytes), else_=0)), 0),
        func.count().filter(DownloadLog.via_proxy)).where(DownloadLog.created_at >= since))).one()
    downloaded, size, from_cache, proxy_bytes, proxy_n = dl
    size, proxy_bytes = int(size or 0), int(proxy_bytes or 0)
    transcripts = (await s.execute(select(func.count()).select_from(Video).where(
        Video.created_at >= since, Video.segments.is_not(None)))).scalar_one()
    lo, hi = (transcripts * mb for mb in TRANSCRIPT_VIA_PROXY_MB)
    lines.append("<b>📦 Трафик</b>")
    lines.append(f"⬇️ Скачано с YouTube: {downloaded} видео, {human_size(size) if size else '0 МБ'}"
                 + (f" · ещё {from_cache} отправлены из кэша Telegram без трафика" if from_cache else ""))
    lines.append(f"🖥 Трафик сервера ≈ {human_size(size * 2) if size else '0 МБ'}: каждое видео проходит дважды — "
                 "с YouTube на сервер и с сервера в Telegram")
    lines.append(f"🛡 Прокси Webshare: расшифровок {transcripts} ≈ {lo:.0f}–{hi:.0f} МБ (оценка)"
                 + (f"; видео через прокси: {proxy_n}, {human_size(proxy_bytes)}" if proxy_n else "; видео через прокси не шли"))
    lines.append("")

    # ---------- на одного пользователя ----------
    active = (await s.execute(select(func.count(func.distinct(Job.user_id))).where(
        Job.created_at >= since, Job.status == "done", Job.user_id.not_in(owner_ids or [0])))).scalar_one()
    lines.append("<b>👥 На одного человека</b>")
    owner_jobs = [j for j in by_model if j.user_id in (owner_ids or [])]
    if active:
        users_dl = (await s.execute(select(func.coalesce(func.sum(DownloadLog.bytes), 0)).where(
            DownloadLog.created_at >= since, DownloadLog.ok, ~DownloadLog.cached,
            DownloadLog.user_id.not_in(owner_ids or [0])))).scalar_one()
        others = [j for j in by_model if j.user_id not in (owner_ids or [])]
        o_in = sum((estimate_summary if j.kind == "youtube_summary" else estimate_deep)(videos[j.target[:11]])[0]
                   for j in others if j.target[:11] in videos and videos[j.target[:11]].segments)
        o_out = sum((estimate_summary if j.kind == "youtube_summary" else estimate_deep)(videos[j.target[:11]])[1]
                    for j in others if j.target[:11] in videos and videos[j.target[:11]].segments)
        lines.append(f"Активных пользователей (кроме вас): {active}")
        lines.append(f"В среднем на человека: модель — {_prices(o_in / active, o_out / active)}; "
                     f"трафик сервера ≈ {human_size(int(users_dl) * 2 // active) if users_dl else '0 МБ'}")
    else:
        lines.append("Пока ботом пользуетесь только вы.")
    if owner_jobs:
        lines.append(f"Ваши конспекты и разборы моделью: {len(owner_jobs)} — на подписке Claude они бесплатны")
    lines.append("")

    # ---------- сервер ----------
    lines.append("<b>🖥 Сервер сейчас</b>")
    lines += server_now() or ["Нет данных о сервере."]
    lines += ["", "<i>Оценка токенов — по размерам текстов, точность ±40%. Цены — Claude API за 1 млн токенов: "
              "Opus 5.5 $4/$20, Sonnet 5.5 $2/$10, Haiku 5.5 $0.10/$0.50 (вход/выход).</i>"]
    return "\n".join(lines)

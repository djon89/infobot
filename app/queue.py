"""Очередь задач: Премиум — без очереди; бесплатным, когда бот загружен, честно говорим про очередь.

arq берёт задачи по «оценке» в Redis — времени постановки. Задаче Премиума ставим оценку на AHEAD раньше:
она встаёт впереди всех ждущих задач бесплатных (между собой задачи Премиума — по порядку).
Сколько ждут: в очереди лежат и выполняемые задачи — их не больше SLOTS (max_jobs воркера), остальные ждут.
"""
import logging
from datetime import datetime, timedelta, timezone

from arq.constants import default_queue_name

from app import plans
from app.config import DOWNLOAD_QUEUE, Settings

log = logging.getLogger(__name__)

MAIN_QUEUE = default_queue_name
SLOTS = {MAIN_QUEUE: 8, DOWNLOAD_QUEUE: 3}        # как max_jobs в app/worker/main.py
AHEAD = timedelta(hours=1)


async def has_priority(s, settings: Settings, user_id: int) -> bool:
    """Премиум (и владелец) — без очереди."""
    return await plans.plan_key_for(s, settings, user_id) in ("premium", "owner")


def priority_kw(priority: bool) -> dict:
    """Параметры для arq.enqueue_job: задача Премиума — впереди ждущих."""
    return {"_defer_until": datetime.now(timezone.utc) - AHEAD} if priority else {}


async def waiting(arq, queue: str = MAIN_QUEUE) -> int:
    """Сколько задач ждут своей очереди (без тех, что уже выполняются)."""
    try:
        n = await arq.zcard(queue)
        return max(0, int(n) - SLOTS.get(queue, 1))
    except Exception:  # noqa: BLE001 — не знаем — не пугаем очередью
        return 0


def note(ahead: int, priority: bool) -> str:
    """Строка к сообщению «⏳ в очереди»; пусто, если ждать не придётся."""
    if ahead <= 0:
        return ""
    if priority:
        return "\n⚡ Премиум — без очереди: ваше видео пойдёт первым."
    return (f"\n🕐 Сейчас очередь: перед вами примерно {ahead}. "
            "В Премиуме видео обрабатываются без очереди — /premium")

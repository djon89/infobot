"""«Уже чиню — пришлю сам»: сбой по нашей вине не заканчивается отказом.

Задача сорвалась (YouTube ограничил запросы, сервис не ответил, ошибка в боте, бот обновлялся) — человек видит не
«❌ не получилось», а «🛠 уже чиню, займёт дольше обычного, пришлю сам». Бот повторяет задачу с растущими паузами,
а как только на сервере появилась новая версия (исправление) — сразу перезапускает всё, что ждёт. Результат приходит
как обычно. Лимит тратится один раз — когда получилось.

Какие ошибки чинятся повтором, знает сама ошибка (app/services/errors.py); неизвестное исключение — это BUG.
Задачи зовут postpone() в обработчике ошибок; tick() раз в минуту запускает то, чему пора, и подводит итоги.
Владельцу: одно сообщение о сбое, одно — когда починилось, и одно — если за GIVE_UP так и не вышло.
"""
import logging
from datetime import timedelta

from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from sqlalchemy import func, select

from app import texts
from app.changelog import VERSION
from app.config import DOWNLOAD_QUEUE
from app.db import repo
from app.db.models import Job, PendingRetry, utcnow
from app.limits import _aware
from app.services.errors import BUG, SHORT, TEMP

log = logging.getLogger(__name__)

RESTART = "restart"       # воркер остановили посреди задачи (обновление бота)
# через сколько минут повторять; список кончился: BUG ждёт новую версию, остальные — отказ с причиной
DELAYS = {TEMP: (1, 5, 20, 60, 180, 360, 720), SHORT: (2, 15, 60), BUG: (1, 10), RESTART: (1, 1, 5)}
GIVE_UP = timedelta(hours=48)     # дольше не ждём даже новую версию
LEASE = timedelta(hours=3)        # задача запущена: если за это время ни ответа, ни ошибки — запускаем ещё раз
ALERT_AFTER = 2                   # о временном сбое пишем владельцу, только если не помогли столько повторов
PER_TICK = 10                     # после обновления не запускаем всё ожидающее разом


def policy_of(e: BaseException) -> str | None:
    if isinstance(e, TelegramForbiddenError):
        return None               # человек остановил бота — присылать некуда
    return getattr(e, "retry", BUG)


async def postpone(ctx, task: str, e: BaseException, *, policy: str | None = "auto", **kw) -> bool:
    """Сорвавшуюся задачу — на повтор; человеку — «уже чиню». kw — аргументы задачи. False — чинить нечего или
    повторы кончились: вызывающий сообщает об ошибке как обычно."""
    policy = policy_of(e) if policy == "auto" else policy
    try:
        return await _postpone(ctx, task, e, policy, kw)
    except Exception:  # noqa: BLE001 — не вышло отложить — человек получит обычное сообщение об ошибке
        log.exception("could not postpone job %s", kw.get("job_id"))
        return False


async def _postpone(ctx, task: str, e: BaseException, policy: str | None, kw: dict) -> bool:
    bot, job_id, chat_id, msg_id = ctx["bot"], kw["job_id"], kw["chat_id"], kw["status_message_id"]
    now = utcnow()
    replaced: list[int] = []
    async with ctx["sessionmaker"]() as db:
        job = await db.get(Job, job_id)
        row = await db.get(PendingRetry, job_id)
        if job is None or (row is not None and row.state == "cancelled"):
            return row is not None
        if job.status == "done":      # результат уже у человека, сорвалось что-то после (подсказка, статистика)
            log.error("%s: сбой уже после отправки результата", _what(task, kw), exc_info=e)
            return True
        tries = row.attempts if row else 0
        delays = DELAYS.get(policy, ())
        expired = row is not None and now - _aware(row.created_at) > GIVE_UP
        if policy is None or expired or (tries >= len(delays) and policy != BUG):
            if row is not None:
                row.state, row.error = "gave_up", repr(e)[:1000]
                await db.commit()
                if policy is not None:
                    log.error("%s: не вышло и после %d повторов, человеку сообщил — %s", _what(task, kw), tries, e)
                await _gave_up_note(bot, chat_id, msg_id, task, tries)
            return False
        delay = delays[tries] if tries < len(delays) else None
        if row is None:
            row = PendingRetry(job_id=job_id, user_id=kw["user_id"], task=task, kwargs=kw, version=VERSION, attempts=0)
            db.add(row)
            replaced = await _replace_older(db, row, job)
        row.state, row.error, row.version = "waiting", repr(e)[:1000], VERSION
        row.next_at = now + timedelta(minutes=delay) if delay else None
        loud = policy == BUG or (policy in (TEMP, SHORT) and tries >= ALERT_AFTER)
        alert = loud and row.alerted != VERSION
        if alert:
            row.alerted = VERSION
        await db.commit()
    for old in replaced:
        await _quietly(bot.delete_message(chat_id, old))
    if alert:      # ошибки из журнала приходят владельцу в Telegram (app/alerts.py)
        log.error("%s: сбой. Человеку написал, что уже чиню; %s", _what(task, kw),
                  f"сам повторю через {delay} мин" if delay else "повторю, как только выйдет новая версия",
                  exc_info=e)
    else:
        log.warning("%s postponed (%s, try %d, next in %s min): %r", _what(task, kw), policy, tries, delay, e)
    from app.bot import keyboards as kb
    await _quietly(bot.edit_message_text(texts.repairing(task, delay, restart=policy == RESTART),
                                         chat_id=chat_id, message_id=msg_id, reply_markup=kb.stop_waiting(job_id)))
    return True


async def _replace_older(db, row: PendingRetry, job: Job) -> list[int]:
    """Человек прислал то же самое ещё раз, пока чиним, — ждёт только новый запрос. Вернуть старые сообщения."""
    out = []
    for old in (await db.execute(select(PendingRetry).where(
            PendingRetry.user_id == row.user_id, PendingRetry.task == row.task, PendingRetry.state == "waiting",
            PendingRetry.job_id != row.job_id))).scalars():
        other = await db.get(Job, old.job_id)
        if other is not None and other.target == job.target and old.kwargs.get("idx") == row.kwargs.get("idx"):
            old.state = "cancelled"
            await repo.finish_job(db, old.job_id, False, None, "заменено новым запросом")
            out.append(old.kwargs["status_message_id"])
    return out


async def cancel(s, user_id: int, job_id: int) -> bool:
    """«Не ждать»: больше не повторять. False — уже нечего отменять (пришло или чужое)."""
    row = await s.get(PendingRetry, job_id)
    if row is None or row.user_id != user_id or row.state != "waiting":
        return False
    row.state = "cancelled"
    await repo.finish_job(s, job_id, False, None, "человек не стал ждать")
    return True


async def waiting(s) -> int:
    """Сколько запросов бот сейчас чинит (для /admin)."""
    return (await s.execute(select(func.count()).select_from(PendingRetry)
                            .where(PendingRetry.state == "waiting"))).scalar_one()


# ---------- раз в минуту ----------

async def tick(ctx) -> int:
    """Запустить повторы, которым пора (или всё ожидающее — после обновления бота), и подвести итоги."""
    sm, started = ctx["sessionmaker"], 0
    async with sm() as db:
        ids = (await db.execute(select(PendingRetry.job_id).where(PendingRetry.state == "waiting")
                                .order_by(PendingRetry.created_at).limit(500))).scalars().all()
    for job_id in ids:
        try:
            started += await _step(ctx, job_id, launch=started < PER_TICK)
        except Exception:  # noqa: BLE001 — одна запись не должна мешать остальным
            log.exception("repair step for job %s failed", job_id)
    return started


async def _step(ctx, job_id: int, launch: bool) -> int:
    bot, now = ctx["bot"], utcnow()
    async with ctx["sessionmaker"]() as db:
        row = await db.get(PendingRetry, job_id)
        job = await db.get(Job, job_id)
        if row is None or row.state != "waiting":
            return 0
        task, kw, tries = row.task, dict(row.kwargs), row.attempts
        if job is None or job.status != "queued":           # задача закончилась
            ok = job is not None and job.status == "done"
            row.state = "done" if ok else "gave_up"
            told = row.alerted is not None
            await db.commit()
            if ok and told:
                await _tell_owners(ctx, f"✅ Починилось: {_what(task, kw)} — человек получил результат "
                                        f"(повторов: {tries}).")
            return 0
        if await _got_it_already(db, row, job):
            row.state = "done"
            await repo.finish_job(db, job_id, False, None, "получено другим запросом")
            await db.commit()
            await _quietly(bot.delete_message(kw["chat_id"], kw["status_message_id"]))
            return 0
        if now - _aware(row.created_at) > GIVE_UP and not (row.next_at and _aware(row.next_at) > now):
            row.state, error = "gave_up", row.error
            await repo.finish_job(db, job_id, False, None, error)
            await db.commit()
            log.error("%s: за двое суток так и не вышло, человеку сообщил — %s", _what(task, kw), error)
            await _quietly(bot.edit_message_text(texts.REPAIR_FAILED, chat_id=kw["chat_id"],
                                                 message_id=kw["status_message_id"]))
            await _gave_up_note(bot, kw["chat_id"], kw["status_message_id"], task, tries)
            return 0
        due = (row.next_at is not None and _aware(row.next_at) <= now) or row.version != VERSION
        if not due or not launch:
            return 0
        row.attempts, row.version, row.next_at = tries + 1, VERSION, now + LEASE
        await db.commit()
    queue = {"_queue_name": DOWNLOAD_QUEUE} if task == "download_video" else {}
    try:
        await ctx["redis"].enqueue_job(task, **queue, **kw)
    except Exception:
        async with ctx["sessionmaker"]() as db:             # очередь не приняла — попробуем через минуту
            row = await db.get(PendingRetry, job_id)
            row.attempts, row.next_at = tries, now + timedelta(minutes=1)
            await db.commit()
        raise
    return 1


async def _got_it_already(db, row: PendingRetry, job: Job) -> bool:
    """Пока чинили, человек получил то же самое другим запросом — второй раз не присылаем."""
    q = select(Job.id).where(Job.user_id == job.user_id, Job.kind == job.kind, Job.target == job.target,
                             Job.status == "done", Job.id != job.id, Job.finished_at >= row.created_at).limit(1)
    return (await db.execute(q)).first() is not None


# ---------- мелочи ----------

def _what(task: str, kw: dict) -> str:
    return f"{texts.REPAIR_WHAT.get(task, (task,))[0]} {kw.get('video_id', '')}"


async def _quietly(coro) -> None:
    try:
        await coro
    except TelegramAPIError:
        pass       # сообщение удалили, бота остановили


async def _gave_up_note(bot, chat_id: int, msg_id: int, task: str, tries: int) -> None:
    """Правка старого сообщения уведомления не даёт — говорим отдельным сообщением, что ждать больше не нужно."""
    if tries:
        from aiogram.types import ReplyParameters
        await _quietly(bot.send_message(chat_id, texts.gave_up(task), reply_parameters=ReplyParameters(
            message_id=msg_id, allow_sending_without_reply=True)))


async def _tell_owners(ctx, text: str) -> None:
    for uid in ctx["settings"].owner_ids:
        await _quietly(ctx["bot"].send_message(uid, text))

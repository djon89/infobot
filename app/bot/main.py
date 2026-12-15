import asyncio
import logging

from aiogram import Dispatcher
from aiogram.types import BotCommand
from arq import create_pool
from arq.connections import RedisSettings

from app import alerts, library, limits, texts, runtime
from app.config import get_settings
from app.db.session import init_db, make_engine, make_sessionmaker
from app.telegram_client import make_bot

from . import admin, elsewhere, inline, invite, onboarding, premium
from .announce import announce_update
from . import files
from .handlers import router
from .middlewares import AccessMiddleware


async def _migrate(sessionmaker):
    """Разовые переносы данных между версиями (схема сама создаётся в init_db)."""
    try:
        async with sessionmaker() as db:
            n = await library.backfill_marks(db)
            await db.commit()
        if n:
            logging.info("library: marked %s old summaries", n)
    except Exception:  # noqa: BLE001 — не мешаем запуску бота
        logging.exception("library backfill failed")
    try:
        async with sessionmaker() as db:
            n = await limits.migrate(db)
            await db.commit()
        if n:
            logging.info("limits: moved old bonuses of %s users", n)
    except Exception:  # noqa: BLE001
        logging.exception("limits migration failed")
    try:
        async with sessionmaker() as db:
            if await runtime.open_once(db, "open_public_1_35"):
                logging.info("access: the bot is open for everyone again (one-time, v1.35.0)")
            await db.commit()
    except Exception:  # noqa: BLE001
        logging.exception("open-once migration failed")


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = get_settings()
    engine = make_engine(s.database_url)
    await init_db(engine)
    await _migrate(make_sessionmaker(engine))
    arq = await create_pool(RedisSettings.from_dsn(s.redis_url))

    bot = make_bot(s)
    alerts.install(bot, s.owner_ids, "бот")
    sessionmaker = make_sessionmaker(engine)
    dp = Dispatcher(settings=s, sessionmaker=sessionmaker, arq=arq)
    for observer in (dp.message, dp.callback_query, dp.inline_query, dp.chosen_inline_result, dp.guest_message):
        observer.middleware(AccessMiddleware(s))
    # порядок важен: основной router последним — в нём обработчик «любой текст»
    dp.include_routers(admin.router, premium.router, onboarding.router, invite.router, inline.router, files.router, router)
    if s.webapp_url:   # приложение внутри Telegram — кнопкой слева от поля ввода (deploy/enable-app.sh)
        try:
            from aiogram.types import MenuButtonWebApp, WebAppInfo
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Приложение",
                                                                         web_app=WebAppInfo(url=s.webapp_url)))
        except Exception:  # noqa: BLE001 — без кнопки бот работает как раньше
            logging.exception("cannot set the app menu button")
    await bot.set_my_commands([BotCommand(command="digest", description="Что нового на каналах"),
                               BotCommand(command="library", description="Мои конспекты"),
                               BotCommand(command="channels", description="За кем я слежу"),
                               BotCommand(command="playlists", description="Плейлисты для автозагрузки"),
                               BotCommand(command="premium", description="Тариф и лимиты"),
                               BotCommand(command="invite", description="Пригласить друга — бонусы"),
                               BotCommand(command="settings", description="Настройки"),
                               BotCommand(command="help", description="Что умеет бот"),
                               BotCommand(command="menu", description="Показать меню кнопок"),
                               BotCommand(command="terms", description="Условия"),
                               BotCommand(command="paysupport", description="Помощь с оплатой")])
    try:  # экран, который человек видит до нажатия «Старт»: заполняем, если владелец не задал своё описание
        if not (await bot.get_my_description()).description:
            await bot.set_my_description(description=texts.BOT_DESCRIPTION)
        if not (await bot.get_my_short_description()).short_description:
            await bot.set_my_short_description(short_description=texts.BOT_SHORT_DESCRIPTION)
    except Exception:  # noqa: BLE001
        logging.exception("cannot set bot description")
    # бот в чужих чатах: «@бот ссылка» (inline) и вызов через @ там, где бота нет (гостевой режим) — по отдельности
    await elsewhere.enable(bot, sessionmaker)
    try:
        await announce_update(bot, sessionmaker, s.owner_ids)
    except Exception:  # noqa: BLE001 — объявление не должно мешать запуску
        logging.exception("update announcement failed")
    # при перезапуске даём начатым обработчикам (например, учёту оплаты) до 20 секунд, чтобы закончить
    await dp.start_polling(bot, tasks_shutdown_timeout=20)


if __name__ == "__main__":
    asyncio.run(main())

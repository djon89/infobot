"""Меню команд Telegram (кнопка «/» у поля ввода): общее и для маркетолога — со ссылками и акциями сверху."""
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat

COMMANDS = [BotCommand(command="digest", description="Что нового на каналах"),
            BotCommand(command="library", description="Мои конспекты"),
            BotCommand(command="channels", description="За кем я слежу"),
            BotCommand(command="playlists", description="Плейлисты для автозагрузки"),
            BotCommand(command="premium", description="Тариф и лимиты"),
            BotCommand(command="invite", description="Пригласить друга — бонусы"),
            BotCommand(command="settings", description="Настройки"),
            BotCommand(command="help", description="Что умеет бот"),
            BotCommand(command="menu", description="Показать меню кнопок"),
            BotCommand(command="terms", description="Условия"),
            BotCommand(command="paysupport", description="Помощь с оплатой")]
MARKETING = [BotCommand(command="marketing", description="Рекламные ссылки и акции"),
             BotCommand(command="links", description="Что дали мои ссылки")]


async def marketer_menu(bot, user_id: int, on: bool) -> None:
    """Команды маркетолога видит только он сам. Не вышло (человек ещё не запускал бота) — не страшно."""
    scope = BotCommandScopeChat(chat_id=user_id)
    try:
        if on:
            await bot.set_my_commands(MARKETING + COMMANDS, scope=scope)
        else:
            await bot.delete_my_commands(scope=scope)
    except TelegramAPIError:
        pass

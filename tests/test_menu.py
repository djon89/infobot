"""Меню под полем ввода: кнопки основных разделов ведут туда же, что и команды."""
from unittest.mock import AsyncMock

import pytest
from aiogram.types import ReplyKeyboardMarkup

from app.bot import handlers
from app.bot import keyboards as kb
from app.config import Settings
from tests.helpers import make_db, msg

ST = Settings(bot_token="1:x", owner_ids=[1])


@pytest.fixture
async def sm():
    engine, sm = await make_db(users=(1, 2))
    yield sm
    await engine.dispose()


def test_menu_layout():
    menu = kb.main_menu()
    assert isinstance(menu, ReplyKeyboardMarkup) and menu.resize_keyboard and not menu.is_persistent
    labels = [b.text for row in menu.keyboard for b in row]
    assert labels == list(kb.MENU_TEXTS)
    with_app = kb.main_menu("https://app.example.org/")
    assert with_app.keyboard[0][0].web_app.url == "https://app.example.org/"


@pytest.mark.parametrize("label, expect", [
    ("📚 Библиотека", "Библиотека"), ("📺 Каналы", "канал"), ("📋 Плейлисты", "Плейлисты для автозагрузки"),
    ("⭐ Премиум", "Премиум"), ("⚙️ Настройки", "Настройки"), ("❓ Помощь", "Версия бота"),
])
async def test_menu_buttons_open_sections(sm, label, expect):
    m = msg(label, uid=2)
    m.bot.create_invoice_link.return_value = "https://t.me/$inv"
    await handlers.menu_button(m, ST, sm, AsyncMock())
    assert any(expect.lower() in (c.args[0] if c.args else "").lower() for c in m.answer.await_args_list), label


async def test_menu_command(sm):
    m = msg("/menu", uid=2)
    await handlers.menu_cmd(m)
    assert isinstance(m.answer.await_args.kwargs["reply_markup"], ReplyKeyboardMarkup)

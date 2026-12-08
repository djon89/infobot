"""Подключение YouTube-аккаунта (/import): где его предлагать и что сказать, если владелец ещё не добавил ключи Google.

Кнопку «🔗 Подключить YouTube» показываем в списке каналов, в сводке новых видео и в /help — только когда ключи
Google заданы и человек ещё не подключал свой YouTube. Без ключей пользователь получает понятный ответ, а владелец —
пошаговую инструкцию.
"""
from aiogram.types import InlineKeyboardButton as B

from app.db.models import GoogleAccount

BUTTON = "🔗 Подключить YouTube"
CALLBACK = "yti"
OFFER = "подключите свой YouTube — буду следить за всеми вашими подписками сам"

NOT_READY = ("Подключение YouTube-аккаунта пока недоступно.\n\n"
             "Добавляйте каналы по одному: пришлите ссылку на канал (например, <code>youtube.com/@channel</code>) "
             "или нажмите «➕ Следить за каналом» под конспектом.")

OWNER_SETUP = (
    "🔧 <b>Как включить подключение YouTube</b> (один раз, ~15 минут)\n\n"
    "1. Откройте console.cloud.google.com и создайте проект (любое имя).\n"
    "2. APIs &amp; Services → Library → найдите <b>YouTube Data API v3</b> → Enable.\n"
    "3. Google Auth Platform (OAuth consent screen) → Get started: имя приложения, ваша почта, тип "
    "<b>External</b>. В разделе Data Access добавьте доступ <code>youtube.readonly</code>.\n"
    "4. Audience → <b>Publish app</b> (статус «In production»). Иначе войти смогут только тестовые "
    "пользователи, а доступ будет слетать через 7 дней.\n"
    "5. Clients → Create client → тип <b>TVs and Limited Input devices</b> → Create. Скопируйте Client ID "
    "и Client secret.\n"
    "6. На сервере по очереди — команду копируйте целиком, значение в неё не вставляйте: после Enter скрипт сам попросит значение:\n"
    "<code>cd /opt/infobot && bash deploy/setenv.sh GOOGLE_CLIENT_ID</code>\n"
    "<code>cd /opt/infobot && bash deploy/setenv.sh GOOGLE_CLIENT_SECRET</code>\n\n"
    "После этого кнопка «🔗 Подключить YouTube» появится у пользователей сама.\n\n"
    "⚠️ Пока Google не проверил приложение, при входе люди увидят предупреждение «Google не проверил это "
    "приложение» (нужно нажать «Дополнительно» → «Перейти»), и подключиться смогут не больше 100 человек. "
    "Чтобы снять ограничение — Verification Center в той же консоли: нужна страница с политикой "
    "конфиденциальности, проверка занимает от нескольких дней."
)


def ready(settings) -> bool:
    return bool(settings.google_client_id and settings.google_client_secret)


async def can_offer(s, settings, user_id: int) -> bool:
    """Предлагать ли подключить YouTube: ключи есть, а человек ещё не подключал."""
    return ready(settings) and await s.get(GoogleAccount, user_id) is None


def button_row() -> list:
    return [B(text=BUTTON, callback_data=CALLBACK)]

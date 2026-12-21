"""Файлы, присланные боту, со своего сервера Bot API — для воркера, по внутренней сети docker, только чтение.

Свой сервер Bot API (профиль localapi) хранит присланные файлы «только для себя»: папки 0700, файлы 0600,
пользователь 101. Воркер работает под другим пользователем и прочитать их не может («Permission denied»).
Этот маленький сервис запускается под тем же пользователем 101 (docker-compose: tgfiles) и отдаёт файл по его пути.

Безопасность: порт наружу не открыт; списков папок нет; отдаются только папки с медиа (голосовые, видео, звук,
документы) — служебные данные сервера Bot API (сессия бота) недоступны.
"""
import logging
import os

from aiohttp import web

ROOT = os.path.realpath(os.environ.get("TGFILES_ROOT", "/var/lib/telegram-bot-api"))
PORT = int(os.environ.get("TGFILES_PORT", "8090"))
# <токен бота>/<папка>/<файл>: папки, куда сервер Bot API кладёт присланные файлы
MEDIA_DIRS = {"voice", "videos", "video_notes", "music", "documents", "animations"}


def resolve(rel: str) -> str | None:
    """Путь внутри ROOT к медиафайлу или None (чужая папка, выход за пределы, не файл)."""
    path = os.path.realpath(os.path.join(ROOT, rel.lstrip("/")))
    parts = os.path.relpath(path, ROOT).split(os.sep)
    if path == ROOT or parts[0] == ".." or len(parts) != 3 or parts[1] not in MEDIA_DIRS:
        return None
    return path if os.path.isfile(path) else None


async def get_file(request: web.Request) -> web.StreamResponse:
    path = resolve(request.match_info["path"])
    if path is None:
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def health(_request) -> web.Response:
    return web.Response(text="ok")


def build() -> web.Application:
    app = web.Application()
    app.add_routes([web.get("/health", health), web.get("/{path:.+}", get_file)])
    return app


def main():
    logging.basicConfig(level=logging.INFO)
    web.run_app(build(), host="0.0.0.0", port=PORT, access_log=None)


if __name__ == "__main__":
    main()

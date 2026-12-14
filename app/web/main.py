"""Сервер приложения внутри Telegram: страница (static/) и API (api.py). Снаружи — через Caddy с https
(deploy/Caddyfile, включается командой deploy/enable-app.sh)."""
import importlib
import logging
import os

from aiohttp import web
from arq import create_pool
from arq.connections import RedisSettings

from app.config import get_settings
from app.db.session import init_db, make_engine, make_sessionmaker
from app.telegram_client import make_bot
from app.web.api import Api, routes

STATIC = os.path.join(os.path.dirname(__file__), "static")
log = logging.getLogger(__name__)


_INDEX: str | None = None


async def index(request):
    """Страница приложения; версия в ссылках на скрипт и стили — чтобы после обновления не было старого из кэша."""
    global _INDEX
    if _INDEX is None:
        from app.changelog import VERSION
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
            _INDEX = f.read().replace("{{v}}", VERSION)
    return web.Response(text=_INDEX, content_type="text/html", headers={"Cache-Control": "no-cache"})


async def health(request):
    return web.json_response({"ok": True})


def build(api: Api) -> web.Application:
    app = web.Application(client_max_size=64 * 1024)
    app.add_routes([web.get("/", index), web.get("/api/health", health), *routes(api),
                    web.static("/static", STATIC)])
    return app


async def make_app() -> web.Application:
    s = get_settings()
    importlib.import_module("app.worker.tasks")   # заранее: «Видео в чат» отвечает сразу, а не через секунду
    engine = make_engine(s.database_url)
    await init_db(engine)
    arq = await create_pool(RedisSettings.from_dsn(s.redis_url))
    bot = make_bot(s)
    app = build(Api(s, make_sessionmaker(engine), arq, bot))

    async def close(_app):
        await bot.session.close()
        await arq.close()
        await engine.dispose()
    app.on_cleanup.append(close)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    web.run_app(make_app(), host="0.0.0.0", port=8080, access_log=None)


if __name__ == "__main__":
    main()

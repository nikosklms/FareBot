import fcntl
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import IO, Optional

import httpx
from telegram import BotCommandScopeChat, LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import Application, ApplicationBuilder, Defaults
from telegram.request import BaseRequest, HTTPXRequest

from bot.auth import admin_id
from bot.handlers import ADMIN_COMMANDS, BOT_COMMANDS, register_handlers
from bot.lifecycle import install_stop_signals
from bot.services import SERVICES_KEY, Services
from config import DB_PATH, TELEGRAM_BOT_TOKEN, check_config, get_flight_provider, get_timezone
from daemon.scheduler import register_jobs, stop_wall_clock_watcher
from database.db import Database
from providers.factory import create_provider, normalize_provider_name
from services.resolver import LocationResolver

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
# Log times in the bot's TIMEZONE, like digest times, not the machine's clock (UTC in a container).
_LOG_TIMEZONE = get_timezone()
logging.Formatter.converter = staticmethod(lambda seconds: datetime.fromtimestamp(seconds, _LOG_TIMEZONE).timetuple())
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

TELEGRAM_CONNECT_RETRIES = 3


def acquire_instance_lock() -> IO[str]:
    """Exit if another FareBot process already holds the lock: two pollers would fight over updates."""
    # Next to the database, the one folder the bot must be able to write (in Docker, the code is read-only).
    lock_file = open(Path(DB_PATH).parent / "farebot.lock", "w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.error("Another FareBot instance is already running. Exiting.")
        sys.exit(1)
    return lock_file


async def on_startup(app: Application) -> None:
    services: Services = app.bot_data[SERVICES_KEY]
    await services.db.migrate()
    # The command menus are a convenience: if Telegram refuses (e.g. the admin never opened the
    # bot, so their chat doesn't exist yet), keep going rather than stop the bot.
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
        if admin_id():  # the admin's menu also lists /users, /limits and /stats
            await app.bot.set_my_commands(BOT_COMMANDS + ADMIN_COMMANDS, scope=BotCommandScopeChat(admin_id()))
    except TelegramError:
        logger.warning("Couldn't set the command menus; commands still work when typed", exc_info=True)
    await register_jobs(app)
    install_stop_signals(app)


async def on_shutdown(app: Application) -> None:
    await stop_wall_clock_watcher(app)
    await app.bot_data[SERVICES_KEY].provider.close()


def telegram_request(connections: int) -> HTTPXRequest:
    """Tries again when a connection to Telegram can't be opened, so one bad moment doesn't lose a user's
    command. Only opening it is retried, before anything is sent, so no message can arrive twice."""
    limits = httpx.Limits(max_connections=connections, max_keepalive_connections=connections)
    return HTTPXRequest(httpx_kwargs={
        "transport": httpx.AsyncHTTPTransport(retries=TELEGRAM_CONNECT_RETRIES, limits=limits)})


def build_application(services: Services, token: str = TELEGRAM_BOT_TOKEN,
                      request: Optional[BaseRequest] = None) -> Application:
    defaults = Defaults(parse_mode=ParseMode.HTML, link_preview_options=LinkPreviewOptions(is_disabled=True))
    builder = ApplicationBuilder().token(token).defaults(defaults).post_init(on_startup).post_shutdown(on_shutdown)
    # The same pool sizes python-telegram-bot uses by default.
    builder = builder.request(request or telegram_request(256)).get_updates_request(request or telegram_request(1))
    app = builder.build()
    app.bot_data[SERVICES_KEY] = services
    register_handlers(app)
    return app


def main() -> None:
    lock = acquire_instance_lock()  # noqa: F841 - held open for the life of the process
    check_config()
    provider_name = normalize_provider_name(get_flight_provider())
    services = Services(
        db=Database(DB_PATH),
        provider=create_provider(provider_name),
        resolver=LocationResolver(),
        timezone=get_timezone(),
    )
    logger.info("FareBot is starting (provider: %s)", provider_name)
    # Stop signals are handled by install_stop_signals, which cancels running searches first.
    build_application(services).run_polling(drop_pending_updates=True, stop_signals=None)


if __name__ == "__main__":
    main()

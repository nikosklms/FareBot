import logging
import os
import re
from datetime import datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values, load_dotenv

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.getenv("FAREBOT_DB_PATH", str(BASE_DIR / "farebot.db"))

MIN_POLL_INTERVAL_HOURS = 6
MAX_TRACKERS_PER_USER = 20
# Everyone except the admin (the first ALLOWED_USERS ID) gets lower limits.
MEMBER_MAX_ACTIVE = 3        # active trackers plus digests
MEMBER_MAX_RANGE_DAYS = 180  # longest date range or days ahead (the admin can use MAX_RANGE_DAYS)
# A digest's window, for everyone: a 60-day Europe digest is ~2,300 searches every week. Google blocked
# the bot after ~25,000 searches in a row, which a few 180-day digests at the same hour would pass.
DIGEST_MAX_DAYS = 60
MAX_CONSECUTIVE_FAILURES = 3


def get_timezone() -> tzinfo:
    """Timezone for digest delivery times: TIMEZONE env var, else the server's named zone.

    A named zone (e.g. Europe/Athens) follows daylight saving time; the fixed-offset
    fallback does not, so set TIMEZONE on hosts without /etc/localtime.
    """
    name = os.getenv("TIMEZONE")
    if name:
        return ZoneInfo(name)
    localtime = Path("/etc/localtime")
    if localtime.is_symlink() and "zoneinfo/" in str(localtime.resolve()):
        try:
            return ZoneInfo(str(localtime.resolve()).split("zoneinfo/", 1)[1])
        except (ValueError, KeyError, OSError):
            pass
    return datetime.now().astimezone().tzinfo


_warned_about: set[str] = set()


def _is_user_id(text: str) -> bool:
    return text.isascii() and text.isdecimal()  # isdigit() also accepts '²', which int() rejects


def _entries(raw: str) -> list[str]:
    return [part for part in re.split(r"[,;\s]+", raw) if part]


def allowed_users_problem(raw: str) -> str | None:
    """What's wrong with an ALLOWED_USERS value, or None."""
    entries = _entries(raw)
    bad = [part for part in entries if not _is_user_id(part)]
    if entries and not _is_user_id(entries[0]):
        return (f"ALLOWED_USERS starts with '{entries[0]}', which isn't a Telegram user ID. The first ID is "
                "the admin, so nobody can use the bot until it's fixed.")
    if bad:
        return f"ALLOWED_USERS has entries that aren't Telegram user IDs, which are ignored: {', '.join(bad)}"
    return None


def get_allowed_users() -> list[int]:
    """Read ALLOWED_USERS fresh on every call so edits to .env apply without a restart.

    IDs can be separated by commas, spaces or semicolons. Entries that aren't IDs are ignored,
    except the first: it's the admin, so a typo there empties the list rather than making the
    next person admin.
    """
    raw = dotenv_values(BASE_DIR / ".env").get("ALLOWED_USERS") or os.getenv("ALLOWED_USERS", "")
    problem = allowed_users_problem(raw)
    if problem and raw not in _warned_about:
        _warned_about.add(raw)
        logger.error(problem)
    entries = _entries(raw)
    if entries and not _is_user_id(entries[0]):
        return []
    return [int(part) for part in entries if _is_user_id(part)]


def get_flight_provider() -> str:
    """Selected flight provider name from FLIGHT_PROVIDER (defaults to 'google')."""
    raw = os.getenv("FLIGHT_PROVIDER", "").strip().lower()
    return raw or "google"


def check_config() -> None:
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN is not set. Add it to .env or the environment.")
    if not get_allowed_users():
        logger.warning("ALLOWED_USERS is empty: there's no admin to approve users, so nobody can use the bot.")
    from providers.factory import provider_config_problem
    problem = provider_config_problem(get_flight_provider())
    if problem:
        logger.warning(problem)

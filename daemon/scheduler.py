"""Background jobs: tracker price checks, weekly digests, nightly cleanup and a daily health check."""
import asyncio
import contextlib
from dataclasses import dataclass, field
import html
import logging
import time as time_module
from datetime import datetime, time, timedelta, timezone, tzinfo
from typing import Optional

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import Application, ContextTypes, JobQueue

from bot.formatting import (
    SEARCH_UNREACHABLE, budget_text, deal_report, digest_window_text, eur, explore_notes, flight_type_label,
    offers_block, progress_text, query_scope, short_window, split_message,
)
from bot import auth
from bot.deal_buttons import COLLAPSED, remember_deal_buttons
from bot.delivery import deliver, send_resilient
from bot.keyboards import button
from bot.lifecycle import track_task
from bot.services import Services, get_services
from config import MAX_CONSECUTIVE_FAILURES
from database.models import ACTIVE, EXPIRED, PAUSED, Digest, Tracker
from providers.base import FlightSearchError, PartialSearchError
from providers.fast_flights import build_google_flights_url
from providers.slots import search_job
from services.airports_data import region_display_name
from services.explore_engine import DealSection, KnownDeals, confirm_deals, find_deals, rank_deals
from utils.date_parser import describe_window, is_past, now_local, today_local

logger = logging.getLogger(__name__)

# python-telegram-bot numbers weekdays from Sunday = 0.
PTB_WEEKDAYS = {"Sunday": 0, "Monday": 1, "Tuesday": 2, "Wednesday": 3, "Thursday": 4, "Friday": 5, "Saturday": 6}
STARTUP_STAGGER_SECONDS = 20
HEALTH_CHECK_TIME = time(9, 0)
# After a restart while the last check had failed (usually to deploy a parser fix), check again
# soon rather than the next morning.
HEALTH_RECHECK_SECONDS = 5 * 60
# A check that couldn't run (blocked, offline) is tried again every hour, up to 3 times.
HEALTH_RETRIES = 3
HEALTH_RETRY_SECONDS = 60 * 60
HEALTH_STATE_KEY = "health_problem"
WALL_CLOCK_CHECK_SECONDS = 30.0
WALL_CLOCK_JUMP_SECONDS = 5.0
WALL_CLOCK_TASK_KEY = "wall_clock_task"
# A digest that fails due to network/Google/Telegram outage retries every 15m for up to 2h.
DIGEST_RETRIES = 8
DIGEST_RETRY_SECONDS = 15 * 60
DIGEST_RETRY_WINDOW = timedelta(hours=2, minutes=15)


@dataclass
class PreparedDigest:
    chunks: list[str]
    sections: list[DealSection]
    direct_only: bool


@dataclass
class DigestRetry:
    digest_id: int
    attempt: int
    deadline: datetime
    prepared: Optional[PreparedDigest] = None
    status: Optional[Message] = None  # the one progress message, edited on every retry
    found: KnownDeals = field(default_factory=dict)  # searches that worked, so a retry runs only the others


@dataclass
class DigestAttemptResult:
    keep_scheduled: bool
    needs_retry: bool = False
    prepared: Optional[PreparedDigest] = None
    user_id: Optional[int] = None
    status: Optional[Message] = None
    found: KnownDeals = field(default_factory=dict)


def tracker_job_name(tracker_id: int) -> str:
    return f"tracker_job_{tracker_id}"


def digest_job_name(digest_id: int) -> str:
    return f"digest_job_{digest_id}"


def digest_retry_name(digest_id: int) -> str:
    return f"digest_retry_{digest_id}"


def _remove_jobs(job_queue: Optional[JobQueue], name: str) -> None:
    if job_queue:
        for job in job_queue.get_jobs_by_name(name):
            job.schedule_removal()


def schedule_tracker(job_queue: Optional[JobQueue], tracker: Tracker, first_seconds: float = 10) -> None:
    if not job_queue:
        return
    _remove_jobs(job_queue, tracker_job_name(tracker.id))
    job_queue.run_repeating(
        tracker_job,
        interval=tracker.frequency_hours * 3600,
        first=first_seconds,
        data=tracker.id,
        name=tracker_job_name(tracker.id),
    )


def unschedule_tracker(job_queue: Optional[JobQueue], tracker_id: int) -> None:
    _remove_jobs(job_queue, tracker_job_name(tracker_id))


def schedule_digest(job_queue: Optional[JobQueue], digest: Digest, tz: tzinfo) -> None:
    if not job_queue:
        return
    unschedule_digest(job_queue, digest.id)
    hour, minute = (int(part) for part in digest.delivery_time.split(":"))
    job_queue.run_daily(
        digest_job,
        time=time(hour, minute, tzinfo=tz),
        days=(PTB_WEEKDAYS[digest.delivery_day],),
        data=digest.id,
        name=digest_job_name(digest.id),
        user_id=digest.user_id,
        chat_id=digest.user_id,
    )


def unschedule_digest(job_queue: Optional[JobQueue], digest_id: int) -> None:
    _remove_jobs(job_queue, digest_job_name(digest_id))
    _remove_jobs(job_queue, digest_retry_name(digest_id))


def first_check_in(tracker: Tracker, stagger: float, now: datetime) -> float:
    """Seconds until a tracker's first check after a restart: when it was due anyway, and at
    least the stagger, so restarting (or a crash loop) never checks every tracker at once."""
    if not tracker.last_checked_at:
        return stagger
    try:
        last = datetime.strptime(tracker.last_checked_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return stagger
    due = last + timedelta(hours=tracker.frequency_hours)
    return max(stagger, (due - now).total_seconds())


async def register_jobs(application: Application) -> None:
    """Schedule every active tracker and digest at startup, spreading out the first checks."""
    services: Services = application.bot_data["services"]
    trackers = await services.db.active_trackers()
    now = datetime.now(timezone.utc)
    for index, tracker in enumerate(trackers):
        first = first_check_in(tracker, 10 + index * STARTUP_STAGGER_SECONDS, now)
        schedule_tracker(application.job_queue, tracker, first_seconds=first)
    digests = await services.db.active_digests()
    for digest in digests:
        schedule_digest(application.job_queue, digest, services.timezone)
    application.job_queue.run_daily(cleanup_job, time=time(0, 0, tzinfo=services.timezone), name="daily_cleanup")
    application.job_queue.run_daily(health_job, time=HEALTH_CHECK_TIME.replace(tzinfo=services.timezone),
                                    name="daily_health_check")
    if await services.db.get_state(HEALTH_STATE_KEY):
        application.job_queue.run_once(health_job, when=HEALTH_RECHECK_SECONDS, name="health_recheck")
    start_wall_clock_watcher(application)
    logger.info("Scheduled %d trackers and %d digests", len(trackers), len(digests))


async def watch_wall_clock(application: Application, *, wall_clock=time_module.time,
                           mono_clock=time_module.monotonic) -> None:
    """Wake APScheduler after OS suspend or clock jumps.

    asyncio.call_later tracks CLOCK_MONOTONIC, which freezes during Linux PM: suspend;
    nudging wakeup() recomputes timers against the current wall clock.
    """
    last_wall = wall_clock()
    last_mono = mono_clock()
    while True:
        await asyncio.sleep(WALL_CLOCK_CHECK_SECONDS)
        now_wall = wall_clock()
        now_mono = mono_clock()
        jump = (now_wall - last_wall) - (now_mono - last_mono)
        last_wall, last_mono = now_wall, now_mono
        if abs(jump) > WALL_CLOCK_JUMP_SECONDS:
            job_queue = application.job_queue
            if job_queue and job_queue.scheduler.running:
                logger.info("System clock jumped by %.1fs (host woke from sleep); waking scheduler", jump)
                job_queue.scheduler.wakeup()


def start_wall_clock_watcher(application: Application) -> asyncio.Task:
    existing = application.bot_data.get(WALL_CLOCK_TASK_KEY)
    if existing and not existing.done():
        return existing
    task = asyncio.create_task(watch_wall_clock(application), name="wall_clock_watcher")
    application.bot_data[WALL_CLOCK_TASK_KEY] = task
    return task


async def stop_wall_clock_watcher(application: Application) -> None:
    task = application.bot_data.pop(WALL_CLOCK_TASK_KEY, None)
    if task and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ----------------------------------------------------------------------
# Trackers
# ----------------------------------------------------------------------

async def tracker_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    track_task(context.application)
    try:
        keep_running = await check_tracker(get_services(context), context.bot, context.job.data)
    except asyncio.CancelledError:
        return  # shutting down; the next start checks it again
    if not keep_running and not context.job.removed:  # pausing or deleting it already removed the job
        context.job.schedule_removal()


def _search_settings(tracker: Tracker) -> tuple:
    return (tracker.origin_code, tracker.destination_code, tracker.departure_date, tracker.departure_date_end,
            tracker.direct_only, tracker.max_budget)


async def check_tracker(services: Services, bot: Bot, tracker_id: int) -> bool:
    """Check one tracker's price. Returns False when it no longer needs polling."""
    db = services.db
    tracker = await db.get_tracker(tracker_id)
    if not tracker or tracker.status != ACTIVE:
        return False
    if not await auth.is_allowed(db, tracker.user_id):
        logger.info("[TRACKER] #%d belongs to user %s, who is no longer allowed; pausing", tracker.id, tracker.user_id)
        await db.set_tracker_status(tracker.id, PAUSED)
        return False

    route = f"<b>{tracker.origin_code} ✈️ {tracker.destination_code}</b>"
    dates = describe_window(tracker.departure_date, tracker.departure_date_end)

    if is_past(tracker.last_departure_date, today_local(services.timezone)):
        await db.set_tracker_status(tracker.id, EXPIRED)
        await _notify(services, bot, tracker, f"ℹ️ Your tracker for {route} on <b>{dates}</b> expired: the departure date has passed.")
        return False

    partial = False
    try:
        with search_job(f"tracker #{tracker.id}", interactive=False):
            if tracker.departure_date_end:
                offers = await services.provider.search_flights_range(
                    origin=tracker.origin_code, destination=tracker.destination_code,
                    start_date=max(tracker.departure_date, today_local(services.timezone).isoformat()),  # days already gone are skipped
                    end_date=tracker.departure_date_end, direct_only=tracker.direct_only,
                )
            else:
                offers = await services.provider.search_flights(
                    origin=tracker.origin_code, destination=tracker.destination_code,
                    departure_date=tracker.departure_date, direct_only=tracker.direct_only,
                )
    except PartialSearchError as e:
        offers, partial = e.offers, True
    except FlightSearchError as e:
        logger.warning("[TRACKER] #%d search failed: %s", tracker.id, e)
        offers = None

    # A range search can take minutes; the user may have paused, deleted or edited the tracker meanwhile.
    current = await db.get_tracker(tracker.id)
    if not current or current.status != ACTIVE:
        return False
    if _search_settings(current) != _search_settings(tracker):
        return True  # the next check uses the new settings

    if offers is None:
        failures = await db.record_failure(tracker.id)
        if failures >= MAX_CONSECUTIVE_FAILURES:
            await db.set_tracker_status(tracker.id, PAUSED)
            await _notify(services, bot, tracker,
                          f"⚠️ I couldn't get prices for {route} after {failures} attempts, so the tracker is paused. "
                          "Resume it from /mytracks.")
            return False
        return True

    if not offers:
        if not partial:
            await db.record_no_flights(tracker.id)
        return True

    offers.sort(key=lambda o: o.price)
    top = offers[:5]
    lowest = top[0]
    if partial and lowest.price >= tracker.max_budget:
        return True  # some days couldn't be searched, so this may not be the real lowest price: don't record it
    await db.record_price(tracker.id, lowest.price)
    logger.info("[TRACKER] #%d %s -> %s lowest %s (budget %s)", tracker.id, tracker.origin_code,
                tracker.destination_code, eur(lowest.price), eur(tracker.max_budget))
    if lowest.price >= tracker.max_budget:
        return True

    text = "\n".join([
        "🚨 <b>PRICE DROP ALERT!</b> 🚨",
        "",
        f"📍 <b>Route</b>: {route}",
        f"📅 <b>Date</b>: {dates}",
        f"🎯 <b>Target budget</b>: {eur(tracker.max_budget)}",
        f"⚙️ <b>Flights</b>: {flight_type_label(tracker.direct_only)}",
        "",
        f"✈️ <b>Top {len(top)} offers:</b>",
        offers_block(top, show_date=bool(tracker.departure_date_end), direct_only=tracker.direct_only,
                     searched=(tracker.origin_code, tracker.destination_code)),
        "",
        "The tracker is paused so you don't get repeat alerts. Set a lower budget to keep watching.",
    ])
    best_url = lowest.booking_url or build_google_flights_url(
        lowest.origin, lowest.destination, lowest.departure_date, direct_only=tracker.direct_only)
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 View Best Offer on Google Flights", url=best_url)],
        [button("✏️ Set Lower Budget", f"dash:budget:t:{tracker.id}"), button("🗑️ Delete", f"dash:del:t:{tracker.id}")],
    ])
    if not await _notify(services, bot, tracker, text, buttons):
        return True  # not delivered: stay active and alert at the next check
    await db.set_tracker_status(tracker.id, PAUSED)
    return False


async def _notify(services: Services, bot: Bot, tracker: Tracker, text: str,
                  reply_markup: Optional[InlineKeyboardMarkup] = None) -> bool:
    """Send a tracker message; True if it was delivered."""
    try:
        await bot.send_message(chat_id=tracker.user_id, text=text, reply_markup=reply_markup)
        return True
    except Forbidden:
        current = await services.db.get_tracker(tracker.id)
        if current and current.status == ACTIVE:  # an expired tracker stays expired
            logger.warning("User %s blocked the bot; pausing tracker #%d", tracker.user_id, tracker.id)
            await services.db.set_tracker_status(tracker.id, PAUSED)
    except TelegramError:
        logger.exception("Failed to send tracker #%d notification", tracker.id)
    return False


# ----------------------------------------------------------------------
# Digests
# ----------------------------------------------------------------------

async def digest_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    track_task(context.application)
    services = get_services(context)
    job_queue = getattr(context, "job_queue", None)
    data = context.job.data
    if isinstance(data, DigestRetry):
        digest_id, attempt, deadline, prepared = data.digest_id, data.attempt, data.deadline, data.prepared
        status, found = data.status, data.found
        if now_local(services.timezone) > deadline:  # e.g. the host slept through the retry
            logger.info("[DIGEST] #%d retry window expired (attempt %d); skipping until next week", digest_id, attempt)
            digest = await services.db.get_digest(digest_id)
            if digest:  # the message still promises another try
                await _edit(status, f"{_digest_title(digest)}\n\n⚠️ This week's digest couldn't be finished in time. "
                                    f"It runs again next {digest.delivery_day} at {digest.delivery_time}.")
            return
    else:
        digest_id, attempt, prepared, status, found = data, 0, None, None, {}
        today = today_local(services.timezone)
        if services.digest_runs.get(digest_id) == today:
            return  # the clocks went back, so tonight this delivery time came round twice
        services.digest_runs[digest_id] = today
        deadline = now_local(services.timezone) + DIGEST_RETRY_WINDOW

    retry_deadline = deadline if attempt < DIGEST_RETRIES and job_queue is not None else None
    try:
        result = await _attempt_digest(services, context.bot, digest_id, context.user_data,
                                       retry_deadline=retry_deadline, prepared=prepared, status=status, found=found)
    except asyncio.CancelledError:
        return  # shutting down; _attempt_digest already told the user

    if not result.keep_scheduled:
        _remove_jobs(job_queue, digest_retry_name(digest_id))
        if attempt == 0:
            if not context.job.removed:
                context.job.schedule_removal()
        else:
            unschedule_digest(job_queue, digest_id)
        return

    if result.needs_retry:
        next_attempt = attempt + 1
        _remove_jobs(job_queue, digest_retry_name(digest_id))
        logger.info("[DIGEST] #%d retrying in %d minutes (retry %d of %d)",
                    digest_id, DIGEST_RETRY_SECONDS // 60, next_attempt, DIGEST_RETRIES)
        job_queue.run_once(
            digest_job,
            when=DIGEST_RETRY_SECONDS,
            data=DigestRetry(digest_id, next_attempt, deadline, result.prepared, result.status, result.found),
            name=digest_retry_name(digest_id),
            user_id=result.user_id,
            chat_id=result.user_id,
        )


async def send_digest(services: Services, bot: Bot, digest_id: int, user_data: Optional[dict] = None) -> bool:
    """Run one digest and send the report. Returns False when it no longer needs scheduling.

    With user_data, the report ends with a 'Track a deal' button that expands into per-deal buttons.
    """
    result = await _attempt_digest(services, bot, digest_id, user_data)
    return result.keep_scheduled


def _digest_title(digest: Digest) -> str:
    return (f"🗞️ <b>Weekly Flight Digest: {digest.origin_code} → {region_display_name(digest.region)}</b>"
            + (" · direct only" if digest.direct_only else ""))


async def _attempt_digest(services: Services, bot: Bot, digest_id: int, user_data: Optional[dict] = None,
                          *, retry_deadline: Optional[datetime] = None,
                          prepared: Optional[PreparedDigest] = None,
                          status: Optional[Message] = None,
                          found: Optional[KnownDeals] = None) -> DigestAttemptResult:
    """Search and send one digest. With retry_deadline, a failed attempt asks for a retry if one fits before it."""
    found = {} if found is None else found

    def retry_time() -> Optional[datetime]:
        """When a retry would run, or None. Ask after searching: a search can take many minutes."""
        at = now_local(services.timezone) + timedelta(seconds=DIGEST_RETRY_SECONDS)
        return at if retry_deadline and at <= retry_deadline else None

    digest = await services.db.get_digest(digest_id)
    if not digest or digest.status != ACTIVE:
        return DigestAttemptResult(keep_scheduled=False)
    if not await auth.is_allowed(services.db, digest.user_id):
        logger.info("[DIGEST] #%d belongs to user %s, who is no longer allowed; pausing", digest.id, digest.user_id)
        await services.db.set_digest_status(digest.id, PAUSED)
        return DigestAttemptResult(keep_scheduled=False)

    title = _digest_title(digest)
    today = today_local(services.timezone)
    start, end = digest.window(today)
    if is_past(end or start, today):
        await services.db.set_digest_status(digest.id, EXPIRED)
        await _send(bot, digest.user_id, f"{title}\n\nℹ️ The travel dates for this digest have passed, so it has been stopped.")
        return DigestAttemptResult(keep_scheduled=False)
    if is_past(start, today):
        start = today.isoformat()

    searching = f"{title}\n\n⏳ Searching deals for {digest_window_text(digest)}…"
    if prepared is None:
        try:
            if status is not None:
                # A retry edits the message it already sent: edits don't notify and nothing vanishes.
                status = await _edit(status, searching)
            if status is None:
                # Silent: the results message that replaces it is the one worth a notification.
                status = await send_resilient(bot, digest.user_id, searching, disable_notification=True)
        except Forbidden:
            logger.warning("User %s blocked the bot; pausing digest #%d", digest.user_id, digest.id)
            await services.db.set_digest_status(digest.id, PAUSED)
            return DigestAttemptResult(keep_scheduled=False)  # don't run a whole explore for someone who can't receive it
        except TelegramError:
            logger.warning("Failed to send digest #%d start message; skipping search", digest.id, exc_info=True)
            return DigestAttemptResult(keep_scheduled=True, needs_retry=retry_time() is not None,
                                       user_id=digest.user_id, found=found)

        when = short_window(start, end)

        async def progress(done: int, total: int, seconds: float, airports: int, days: int) -> None:
            await _edit(status, progress_text(title, f"{when} · {query_scope(airports, days)}", done, total, seconds))

        try:
            with search_job(f"digest #{digest.id}", interactive=False):
                search = await find_deals(services.provider, digest.origin_code, digest.region, start, end,
                                          max_budget=digest.max_budget, on_progress=progress,
                                          direct_only=digest.direct_only, known=found)
                mostly_failed = search.failed_queries > search.total_queries / 2
                retry_at = retry_time() if mostly_failed else None
                sections = [] if retry_at else await confirm_deals(
                    services.provider, rank_deals(search.deals, digest.sort_mode, digest.max_results, digest.region),
                    digest.max_budget, digest.direct_only)
        except asyncio.CancelledError:
            await _edit(status, f"{title}\n\n⏹ This week's digest was interrupted because the bot restarted. "
                                f"It runs again next {digest.delivery_day} at {digest.delivery_time}.")
            raise

        if retry_at:
            status = await _edit(status, f"{title}\n\n⚠️ Most searches failed (I may be sending too many requests right "
                                         f"now), so this week's digest isn't ready yet. I'll try again at "
                                         f"{retry_at:%H:%M} and keep what I found so far.") or status
            return DigestAttemptResult(keep_scheduled=True, needs_retry=True, user_id=digest.user_id, status=status,
                                       found=found)

        note = explore_notes(search)
        if not sections:
            if mostly_failed:
                text = f"{title}\n\n{SEARCH_UNREACHABLE} This week's digest couldn't run."
            else:
                text = (f"{title}\n\nℹ️ No deals found this week (budget: {budget_text(digest.max_budget)}).\n"
                        "You can change the budget in /mytracks." + (f"\n\n{note}" if note else ""))
            prepared = PreparedDigest(chunks=[text], sections=[], direct_only=digest.direct_only)
        else:
            report = deal_report(f"{title}\n📅 {when}", sections, direct_only=digest.direct_only) + (f"\n\n{note}" if note else "")
            prepared = PreparedDigest(chunks=split_message(report), sections=sections, direct_only=digest.direct_only)

    track_markup = COLLAPSED if (user_data is not None and prepared.sections) else None
    last_message = await deliver(bot, digest.user_id, status, prepared.chunks, track_markup)
    if last_message is None:
        # Keep the progress message: the retry edits or replaces it, instead of messages appearing and vanishing.
        if retry_time():
            return DigestAttemptResult(keep_scheduled=True, needs_retry=True, prepared=prepared,
                                       user_id=digest.user_id, status=status)
        logger.warning("[DIGEST] #%d final report could not be delivered", digest.id)
        return DigestAttemptResult(keep_scheduled=True, needs_retry=False, user_id=digest.user_id)

    if user_data is not None and prepared.sections:
        remember_deal_buttons(user_data, last_message.message_id, prepared.sections, prepared.direct_only)
    return DigestAttemptResult(keep_scheduled=True, needs_retry=False, user_id=digest.user_id)


async def _send(bot: Bot, chat_id: int, text: str,
                reply_markup: Optional[InlineKeyboardMarkup] = None) -> Optional[Message]:
    try:
        return await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
    except TelegramError:
        logger.exception("Failed to send message to %s", chat_id)
        return None


async def _edit(message: Optional[Message], text: str,
                reply_markup: Optional[InlineKeyboardMarkup] = None) -> Optional[Message]:
    """The edited message, or None if it couldn't be edited."""
    if not message:
        return None
    try:
        edited = await message.edit_text(text, reply_markup=reply_markup)
        return edited if isinstance(edited, Message) else message
    except BadRequest as e:
        return message if "not modified" in str(e) else None
    except TelegramError:
        logger.warning("Failed to edit digest message", exc_info=True)
        return None


# ----------------------------------------------------------------------
# Cleanup
# ----------------------------------------------------------------------

async def cleanup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    services = get_services(context)
    result = await services.db.purge_stale(today_local(services.timezone))
    for tracker in result.expired_trackers:
        unschedule_tracker(context.job_queue, tracker.id)
        dates = describe_window(tracker.departure_date, tracker.departure_date_end)
        await _notify(services, context.bot, tracker,
                      f"ℹ️ Your tracker for <b>{tracker.origin_code} ✈️ {tracker.destination_code}</b> on "
                      f"<b>{dates}</b> expired: the departure date has passed.")
    for digest in result.expired_digests:
        unschedule_digest(context.job_queue, digest.id)
        await _send(context.bot, digest.user_id,
                    f"🗞️ <b>Weekly Flight Digest: {digest.origin_code} → {region_display_name(digest.region)}</b>"
                    "\n\nℹ️ The travel dates for this digest have passed, so it has been stopped.")
    logger.info("Daily cleanup: %d trackers and %d digests expired, %d deleted",
                len(result.expired_trackers), len(result.expired_digests), result.purged)


# ----------------------------------------------------------------------
# Health check
# ----------------------------------------------------------------------

async def health_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    track_task(context.application)
    try:
        checked = await check_health(get_services(context), context.bot)
    except asyncio.CancelledError:
        return  # shutting down; it runs again tomorrow
    retries = context.job.data or 0
    if checked:
        return
    if retries < HEALTH_RETRIES:
        logger.info("[HEALTH] Trying again in an hour (retry %d of %d)", retries + 1, HEALTH_RETRIES)
        context.job_queue.run_once(health_job, when=HEALTH_RETRY_SECONDS, data=retries + 1, name="health_retry")
    else:
        logger.warning("[HEALTH] Still couldn't check after %d retries; next try is the daily check", HEALTH_RETRIES)


async def check_health(services: Services, bot: Bot) -> bool:
    """Tell the admin when Google Flights results can't be read, every day until they can again.
    False if the check couldn't run, e.g. Google was unreachable."""
    try:
        problem = await services.provider.check_health()
    except FlightSearchError as e:
        logger.warning("[HEALTH] Couldn't check Google Flights this time: %s", e)
        return False
    admin = auth.admin_id()
    if problem:
        logger.error("[HEALTH] Google Flights results couldn't be read:\n%s", problem)
        await services.db.set_state(HEALTH_STATE_KEY, problem)
        if admin:
            await _send(bot, admin, "🩺 <b>Health check: Google Flights may have changed</b>\n\n"
                        "I searched routes that always have flights and couldn't read the results:\n"
                        + "\n".join(f"• {html.escape(line)}" for line in problem.splitlines())
                        + "\n\nSearches may come back empty until the parser in providers/fast_flights.py is updated.")
    elif await services.db.get_state(HEALTH_STATE_KEY):
        logger.info("[HEALTH] Google Flights results can be read again")
        # Kept until the admin is told, so a failed message is sent again at the next check.
        if not admin or await _send(bot, admin, "✅ <b>Health check passed</b>: Google Flights results can be read again."):
            await services.db.set_state(HEALTH_STATE_KEY, None)
    else:
        logger.info("[HEALTH] Google Flights results can be read")
    return True

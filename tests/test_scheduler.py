from datetime import timezone

from database.models import ACTIVE, EXPIRED, PAUSED
from daemon.scheduler import check_tracker, register_jobs, schedule_digest, send_digest
from providers.base import FlightOffer
from tests.fakes import USER_ID, future


def offers_at(*prices, **extra):
    def offers(origin, destination, day):
        return [FlightOffer(origin, destination, day, price=p, airline=f"Air{i}", **extra) for i, p in enumerate(prices)]
    return offers


async def tracker(bot, start=None, end=None, budget=100.0, direct_only=False):
    return await bot.services.db.create_tracker(USER_ID, "ATH", "LON", start or future(10), budget,
                                                departure_date_end=end, direct_only=direct_only)


async def test_price_under_budget_sends_alert_and_pauses(bot, provider):
    provider.offers = offers_at(130.0, 90.0, 95.0, 99.0, 120.0, 140.0, departure_time="08:00", arrival_time="10:30")
    t = await tracker(bot)

    assert await check_tracker(bot.services, bot.app.bot, t.id) is False

    updated = await bot.services.db.get_tracker(t.id)
    assert (updated.status, updated.last_price_found) == (PAUSED, 90.0)
    alert = bot.telegram.last_text
    assert "PRICE DROP ALERT" in alert and "Top 5 offers" in alert
    assert alert.index("€90.00") < alert.index("€95.00") and "€140.00" not in alert
    assert "08:00 ➔ 10:30" in alert
    assert bot.telegram.button_data("Set Lower Budget") == f"dash:budget:t:{t.id}"
    assert bot.telegram.button_data("Delete") == f"dash:del:t:{t.id}"


async def test_price_over_budget_keeps_polling_quietly(bot, provider):
    provider.offers = offers_at(150.0)
    t = await tracker(bot)
    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert (await bot.services.db.get_tracker(t.id)).last_price_found == 150.0
    assert bot.telegram.calls_to("sendMessage") == []


async def test_range_and_direct_only_are_used(bot, provider):
    provider.offers = offers_at(150.0)
    t = await tracker(bot, start=future(10), end=future(12), direct_only=True)
    await check_tracker(bot.services, bot.app.bot, t.id)
    assert sorted(provider.queries) == [("ATH", "LON", future(d), True) for d in (10, 11, 12)]


async def failing(*args, **kwargs):
    from providers.base import FlightSearchError
    raise FlightSearchError("rate limited")


async def test_repeated_failures_pause_tracker(bot, provider):
    provider.search_flights = failing
    t = await tracker(bot)
    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False
    assert (await bot.services.db.get_tracker(t.id)).status == PAUSED
    assert "after 3 attempts" in bot.telegram.last_text


async def test_past_departure_expires(bot):
    t = await tracker(bot, start="2020-01-01")
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False
    assert (await bot.services.db.get_tracker(t.id)).status == EXPIRED
    assert "expired" in bot.telegram.last_text


async def test_inactive_tracker_is_not_checked(bot, provider):
    t = await tracker(bot)
    await bot.services.db.set_tracker_status(t.id, PAUSED)
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False
    assert provider.queries == []


async def test_blocked_user_pauses_tracker(bot, provider):
    provider.offers = offers_at(50.0)
    bot.telegram.blocked_chats.add(USER_ID)
    t = await tracker(bot)
    await check_tracker(bot.services, bot.app.bot, t.id)
    assert (await bot.services.db.get_tracker(t.id)).status == PAUSED


async def test_send_digest_report(bot, provider):
    provider.offers = offers_at(40.0, typical_min=90.0, typical_max=110.0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=2, max_results=3)

    assert await send_digest(bot.services, bot.app.bot, digest.id) is True

    texts = bot.telegram.texts
    assert "Searching deals for next 2 days" in texts[0]
    assert "Weekly Flight Digest: ATH → Oceania" in texts[-1]
    assert "BIGGEST DISCOUNTS" in texts[-1] and "CHEAPEST FLIGHTS" in texts[-1]
    assert {day for _, _, day, _ in provider.queries} == {future(1), future(2)}


async def test_digest_with_no_deals(bot):
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1, max_budget=10.0)
    assert await send_digest(bot.services, bot.app.bot, digest.id) is True
    assert "No deals found this week (budget: €10.00)" in bot.telegram.last_text


async def test_digest_with_past_fixed_dates_expires(bot, provider):
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "europe", departure_date="2020-01-01")
    assert await send_digest(bot.services, bot.app.bot, digest.id) is False
    assert (await bot.services.db.get_digest(digest.id)).status == EXPIRED
    assert provider.queries == []


async def test_register_jobs_schedules_everything(bot):
    db = bot.services.db
    first = await tracker(bot)
    second = await tracker(bot, start=future(20))
    paused = await tracker(bot, start=future(30))
    await db.set_tracker_status(paused.id, PAUSED)
    digest = await db.create_digest(USER_ID, "ATH", "europe", days_ahead=30, delivery_day="Monday", delivery_time="09:30")

    bot.services.timezone = timezone.utc
    await register_jobs(bot.app)

    assert sorted(bot.jobs()) == sorted([f"tracker_job_{first.id}", f"tracker_job_{second.id}",
                                         f"digest_job_{digest.id}", "daily_cleanup", "daily_health_check"])
    [digest_job] = bot.app.job_queue.get_jobs_by_name(f"digest_job_{digest.id}")
    assert "day_of_week='mon'" in str(digest_job.job.trigger)
    assert (await db.get_tracker(first.id)).status == ACTIVE


async def test_digest_report_has_collapsible_track_buttons(bot, provider):
    provider.offers = offers_at(40.0, typical_min=90.0, typical_max=110.0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1, max_results=2)

    await send_digest(bot.services, bot.app.bot, digest.id, bot.user_data)
    assert bot.telegram.last_buttons() == [("🔔 Track a deal", "deals:show")]

    report_message = bot.telegram.last_message_id
    await bot.press("deals:show", message_id=report_message)
    first_deal = bot.telegram.button_data("Track #1")
    assert first_deal.startswith("trk:add:ATH:") and first_deal.endswith(":36.00:0")

    await bot.press(first_deal)
    [tracker] = await bot.services.db.list_trackers(USER_ID)
    assert tracker.max_budget == 36.0
    assert "Tracking started" in bot.telegram.last_text


async def test_digest_job_runs_with_the_users_data(bot, provider):
    provider.offers = offers_at(40.0, typical_min=90.0, typical_max=110.0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=2)
    schedule_digest(bot.app.job_queue, digest, timezone.utc)
    [job] = bot.app.job_queue.get_jobs_by_name(f"digest_job_{digest.id}")
    assert job.user_id == USER_ID and job.chat_id == USER_ID

    await job.run(bot.app)  # what the scheduler does at delivery time
    assert "Weekly Flight Digest: ATH → Oceania" in bot.telegram.last_text
    # The 'Track a deal' button appears only when the job passes the user's data along.
    assert bot.telegram.button_data("Track a deal")


async def test_price_equal_to_budget_is_not_a_drop(bot, provider):
    provider.offers = offers_at(100.0)
    t = await tracker(bot, budget=100.0)
    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert bot.telegram.calls_to("sendMessage") == []


async def test_tracking_from_search_waits_for_a_real_drop(bot, provider):
    provider.offers = offers_at(87.0, 120.0)
    await bot.send(f"/search ATH LON {future(10)}")
    await bot.finish_background_task()
    await bot.press(bot.telegram.button_data("Track This Route"))
    [t] = await bot.services.db.list_trackers(USER_ID)
    sent = len(bot.telegram.calls_to("sendMessage"))

    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert len(bot.telegram.calls_to("sendMessage")) == sent  # same price: no alert
    provider.offers = offers_at(80.0)
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False
    assert "PRICE DROP ALERT" in bot.telegram.last_text


async def test_undelivered_alert_keeps_tracker_active(bot, provider):
    provider.offers = offers_at(50.0)
    t = await tracker(bot)
    bot.telegram.sending_fails = True
    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert (await bot.services.db.get_tracker(t.id)).status == ACTIVE


async def test_cleanup_tells_users_what_expired(bot):
    from daemon.scheduler import cleanup_job
    from unittest.mock import MagicMock
    from datetime import date, timedelta
    t = await tracker(bot, start=(date.today() - timedelta(days=1)).isoformat())
    context = MagicMock(bot=bot.app.bot, job_queue=bot.app.job_queue, bot_data=bot.app.bot_data)
    await cleanup_job(context)
    assert (await bot.services.db.get_tracker(t.id)).status == EXPIRED
    assert "expired" in bot.telegram.last_text


async def test_no_flights_is_not_a_failure(bot, provider):
    from bot.formatting import tracker_card
    t = await tracker(bot, direct_only=True)
    for _ in range(5):
        assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    updated = await bot.services.db.get_tracker(t.id)
    assert (updated.status, updated.consecutive_failures) == (ACTIVE, 0)
    assert "no matching flights at the last check" in tracker_card(updated)
    assert bot.telegram.calls_to("sendMessage") == []


async def test_digest_says_when_google_could_not_be_searched(bot, provider):
    provider.search_flights = failing
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    await send_digest(bot.services, bot.app.bot, digest.id)
    assert "couldn't reach the flight search" in bot.telegram.last_text


async def test_removed_users_stop_getting_alerts(bot, provider, monkeypatch):
    provider.offers = offers_at(50.0)
    t = await tracker(bot)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "europe", days_ahead=7)
    monkeypatch.setattr("bot.auth.get_allowed_users", lambda: [])
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False
    assert await send_digest(bot.services, bot.app.bot, digest.id) is False
    assert (await bot.services.db.get_tracker(t.id)).status == PAUSED
    assert (await bot.services.db.get_digest(digest.id)).status == PAUSED
    assert bot.telegram.calls_to("sendMessage") == [] and provider.queries == []


async def test_a_blocked_users_expired_tracker_stays_expired(bot):
    from daemon.scheduler import cleanup_job
    from types import SimpleNamespace
    from datetime import timedelta
    from utils.date_parser import today_local
    db = bot.services.db
    t = await tracker(bot, start=(today_local() - timedelta(days=2)).isoformat())  # recent enough to be kept a while
    bot.telegram.blocked_chats.add(USER_ID)
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False
    assert (await db.get_tracker(t.id)).status == EXPIRED
    sends = len(bot.telegram.calls_to("sendMessage"))
    await cleanup_job(SimpleNamespace(bot=bot.app.bot, bot_data=bot.app.bot_data, job_queue=bot.app.job_queue))
    assert (await db.get_tracker(t.id)).status == EXPIRED
    assert len(bot.telegram.calls_to("sendMessage")) == sends  # not expired again, so no new notice


async def test_a_blocked_users_digest_pauses_without_searching(bot, provider):
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=2)
    bot.telegram.blocked_chats.add(USER_ID)
    assert await send_digest(bot.services, bot.app.bot, digest.id) is False
    assert (await bot.services.db.get_digest(digest.id)).status == PAUSED
    assert not provider.queries


async def test_range_trackers_skip_days_that_have_passed(bot, provider):
    from utils.date_parser import today_local
    from datetime import timedelta
    today = today_local()
    t = await tracker(bot, start=(today - timedelta(days=2)).isoformat(), end=(today + timedelta(days=1)).isoformat())
    await check_tracker(bot.services, bot.app.bot, t.id)
    assert sorted({day for _, _, day, _ in provider.queries}) == [today.isoformat(), (today + timedelta(days=1)).isoformat()]


async def paused_mid_search(bot, provider, change):
    """Run a check whose search lets `change` happen to the tracker before results come back."""
    import asyncio
    provider.offers = offers_at(50.0)
    searches = provider.search_flights
    t = await tracker(bot)

    async def slow_search(*args, **kwargs):
        await change(t)
        await asyncio.sleep(0)
        return await searches(*args, **kwargs)

    provider.search_flights = slow_search
    return t, await check_tracker(bot.services, bot.app.bot, t.id)


async def test_pausing_during_a_check_stops_its_alert(bot, provider):
    db = bot.services.db
    t, keep = await paused_mid_search(bot, provider, lambda t: db.set_tracker_status(t.id, PAUSED))
    assert keep is False and "PRICE DROP ALERT" not in " ".join(bot.telegram.texts)


async def test_deleting_during_a_check_is_quiet(bot, provider):
    db = bot.services.db
    t, keep = await paused_mid_search(bot, provider, lambda t: db.delete_tracker(t.id))
    assert keep is False and await db.get_tracker(t.id) is None


async def test_a_budget_edited_during_a_check_waits_for_the_next_check(bot, provider):
    db = bot.services.db
    t, keep = await paused_mid_search(bot, provider, lambda t: db.update_tracker(t.id, max_budget=40.0))
    assert keep is True and "PRICE DROP ALERT" not in " ".join(bot.telegram.texts)
    assert (await db.get_tracker(t.id)).status == ACTIVE


async def test_partial_range_alerts_but_never_records_a_lowest_price(bot, provider):
    from providers.base import FlightOffer, PartialSearchError
    db = bot.services.db
    t = await tracker(bot, start=future(5), end=future(7), budget=100.0)

    async def partial(*args, **kwargs):
        raise PartialSearchError([FlightOffer("ATH", "LON", future(6), price=150.0)], 2, 3)

    provider.search_flights_range = partial
    assert await check_tracker(bot.services, bot.app.bot, t.id) is True
    assert (await db.get_tracker(t.id)).last_price_found is None  # €150 may not be the real lowest

    async def partial_cheap(*args, **kwargs):
        raise PartialSearchError([FlightOffer("ATH", "LON", future(6), price=80.0)], 2, 3)

    provider.search_flights_range = partial_cheap
    assert await check_tracker(bot.services, bot.app.bot, t.id) is False  # €80 under budget is real: alert
    assert "PRICE DROP ALERT" in bot.telegram.last_text


async def test_a_digest_runs_once_on_the_night_the_clocks_go_back(bot, provider):
    from types import SimpleNamespace
    from daemon.scheduler import digest_job
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    context = SimpleNamespace(application=bot.app, bot=bot.app.bot, bot_data=bot.app.bot_data, user_data={},
                              job=SimpleNamespace(data=digest.id, removed=False, schedule_removal=lambda: None))
    await digest_job(context)
    searched = len(provider.queries)
    await digest_job(context)  # the same local time comes round again an hour later
    assert searched and len(provider.queries) == searched


def test_after_a_restart_trackers_are_checked_when_due():
    from datetime import datetime, timezone
    from daemon.scheduler import first_check_in
    from database.models import Tracker
    now = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)

    def checked(at, hours=6):
        return Tracker(id=1, user_id=1, origin_code="ATH", destination_code="LON", departure_date="2026-12-01",
                       departure_date_end=None, direct_only=False, status=ACTIVE, max_budget=100.0,
                       frequency_hours=hours, last_checked_at=at)

    assert first_check_in(checked("2026-11-01 11:00:00"), 10, now) == 5 * 3600  # checked an hour ago
    assert first_check_in(checked("2026-11-01 01:00:00"), 30, now) == 30         # overdue: soon, staggered
    assert first_check_in(checked(None), 50, now) == 50                          # never checked
    assert first_check_in(checked("not a time"), 10, now) == 10


def health(*results):
    """A check_health that returns (or raises) each result in turn."""
    results = list(results)

    async def check_health():
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result
    return check_health


async def test_health_check_tells_the_admin_every_day_until_fixed(bot, provider):
    from daemon.scheduler import check_health
    provider.check_health = health("LHR → JFK: <no flights>", "LHR → JFK: still broken", None, None)

    await check_health(bot.services, bot.app.bot)
    alert = bot.telegram.last_text
    assert "Google Flights may have changed" in alert and "• LHR → JFK: &lt;no flights&gt;" in alert
    assert bot.telegram.calls_to("sendMessage")[0]["chat_id"] == USER_ID  # the admin

    await check_health(bot.services, bot.app.bot)
    assert "still broken" in bot.telegram.last_text

    await check_health(bot.services, bot.app.bot)
    assert "can be read again" in bot.telegram.last_text
    await check_health(bot.services, bot.app.bot)
    assert len(bot.telegram.calls_to("sendMessage")) == 3  # nothing on an ordinary good day


async def test_health_check_stays_quiet_when_google_is_unreachable(bot, provider):
    from daemon.scheduler import check_health
    from providers.base import FlightSearchError
    provider.check_health = health("MAD → BCN: broken", FlightSearchError("blocked"), None)

    await check_health(bot.services, bot.app.bot)
    await check_health(bot.services, bot.app.bot)
    assert len(bot.telegram.calls_to("sendMessage")) == 1
    assert await bot.services.db.get_state("health_problem") == "MAD → BCN: broken"  # unknown isn't fixed
    await check_health(bot.services, bot.app.bot)
    assert "can be read again" in bot.telegram.last_text


async def test_a_restart_while_broken_rechecks_soon_and_says_when_fixed(bot, provider):
    from daemon.scheduler import check_health
    provider.check_health = health("LHR → JFK: broken", None)
    await check_health(bot.services, bot.app.bot)

    # A restart (e.g. to deploy a parser fix) forgets nothing and checks again within minutes.
    await register_jobs(bot.app)
    assert len(bot.app.job_queue.get_jobs_by_name("health_recheck")) == 1
    await check_health(bot.services, bot.app.bot)
    assert "can be read again" in bot.telegram.last_text
    assert await bot.services.db.get_state("health_problem") is None


async def test_no_recheck_after_a_restart_when_healthy(bot):
    await register_jobs(bot.app)
    assert bot.app.job_queue.get_jobs_by_name("health_recheck") == ()


async def test_health_check_without_an_admin_only_logs(bot, provider, monkeypatch):
    from daemon.scheduler import check_health
    monkeypatch.setattr("bot.auth.get_allowed_users", lambda: [])
    provider.check_health = health("LHR → JFK: broken")
    await check_health(bot.services, bot.app.bot)
    assert bot.telegram.calls_to("sendMessage") == []
    assert await bot.services.db.get_state("health_problem") == "LHR → JFK: broken"


async def test_health_job_stops_quietly_on_shutdown(bot, provider):
    import asyncio
    from unittest.mock import MagicMock
    from daemon.scheduler import health_job

    async def cancelled():
        raise asyncio.CancelledError
    provider.check_health = cancelled
    context = MagicMock(bot=bot.app.bot, application=bot.app, bot_data=bot.app.bot_data)
    await health_job(context)  # doesn't raise
    assert bot.telegram.calls_to("sendMessage") == []


def health_context(bot, retries=None):
    from unittest.mock import MagicMock
    return MagicMock(bot=bot.app.bot, application=bot.app, bot_data=bot.app.bot_data,
                     job_queue=bot.app.job_queue, job=MagicMock(data=retries))


async def test_a_check_that_cannot_run_is_retried_hourly_up_to_three_times(bot, provider):
    from daemon.scheduler import HEALTH_RETRIES, health_job
    from providers.base import FlightSearchError
    provider.check_health = health(*[FlightSearchError("blocked")] * 4)

    await health_job(health_context(bot))
    [retry] = bot.app.job_queue.get_jobs_by_name("health_retry")
    assert retry.data == 1
    await health_job(health_context(bot, retries=HEALTH_RETRIES))  # the last retry
    assert len(bot.app.job_queue.get_jobs_by_name("health_retry")) == 1  # no fourth one
    assert bot.telegram.calls_to("sendMessage") == []


async def test_a_check_that_ran_is_not_retried(bot, provider):
    from daemon.scheduler import health_job
    provider.check_health = health("LHR → JFK: broken", None)
    await health_job(health_context(bot))
    await health_job(health_context(bot))
    assert bot.app.job_queue.get_jobs_by_name("health_retry") == ()


async def test_the_all_clear_is_sent_again_if_it_could_not_be_delivered(bot, provider):
    from daemon.scheduler import check_health
    provider.check_health = health("LHR → JFK: broken", None, None)
    await check_health(bot.services, bot.app.bot)

    bot.telegram.sending_fails = True
    await check_health(bot.services, bot.app.bot)
    assert await bot.services.db.get_state("health_problem") == "LHR → JFK: broken"

    bot.telegram.sending_fails = False
    await check_health(bot.services, bot.app.bot)
    assert "Health check passed" in bot.telegram.last_text
    assert await bot.services.db.get_state("health_problem") is None


async def test_wall_clock_watcher_wakes_scheduler_after_sleep_jump(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from daemon.scheduler import watch_wall_clock

    # Tick 0 (init): wall=1000, mono=100
    # Tick 1 (normal 30s): wall=1030, mono=130 -> jump=0 (no wakeup)
    # Tick 2 (host slept 3600s): wall=4660, mono=160 -> jump=3600 (wakeup!)
    walls = iter([1000.0, 1030.0, 4660.0])
    monos = iter([100.0, 130.0, 160.0])
    ticks = 0

    async def fake_sleep(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks > 2:
            raise asyncio.CancelledError

    scheduler = MagicMock(running=True)
    app = SimpleNamespace(job_queue=SimpleNamespace(scheduler=scheduler))

    monkeypatch.setattr("daemon.scheduler.asyncio.sleep", fake_sleep)

    try:
        await watch_wall_clock(app, wall_clock=lambda: next(walls), mono_clock=lambda: next(monos))
    except asyncio.CancelledError:
        pass

    assert scheduler.wakeup.call_count == 1


def digest_context(bot, data, user_data=None):
    from types import SimpleNamespace
    return SimpleNamespace(
        application=bot.app,
        bot=bot.app.bot,
        bot_data=bot.app.bot_data,
        job_queue=bot.app.job_queue,
        user_data=bot.user_data if user_data is None else user_data,
        job=SimpleNamespace(data=data, removed=False, schedule_removal=lambda: None),
    )


async def test_digest_outage_skips_google_and_schedules_retry(bot, provider, monkeypatch):
    from daemon.scheduler import DigestRetry, digest_job, digest_retry_name

    monkeypatch.setattr("bot.delivery.NETWORK_RETRY_SECONDS", 0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    bot.telegram.sending_fails = True

    await digest_job(digest_context(bot, digest.id))
    assert provider.queries == []
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    assert isinstance(retry_job.data, DigestRetry)
    assert retry_job.data.digest_id == digest.id and retry_job.data.attempt == 1 and retry_job.data.prepared is None


async def test_digest_recovers_from_stale_keepalive_without_scheduling_retry(bot, provider, monkeypatch):
    import json
    from daemon.scheduler import digest_job, digest_retry_name

    monkeypatch.setattr("bot.delivery.NETWORK_RETRY_SECONDS", 0)
    provider.offers = offers_at(40.0, typical_min=90.0, typical_max=110.0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)

    original = bot.telegram.do_request
    failed_once = False

    async def fail_first_send(url, method, request_data=None, *args, **kwargs):
        nonlocal failed_once
        if url.rsplit("/", 1)[1] == "sendMessage" and not failed_once:
            failed_once = True
            return 502, json.dumps({"ok": False, "error_code": 502, "description": "Bad Gateway"}).encode()
        return await original(url, method, request_data, *args, **kwargs)

    monkeypatch.setattr(bot.telegram, "do_request", fail_first_send)

    await digest_job(digest_context(bot, digest.id))
    assert "Weekly Flight Digest: ATH → Oceania" in bot.telegram.last_text
    assert bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id)) == ()


async def test_digest_retries_when_majority_of_queries_fail_and_delivers_when_half_or_fewer_fail(bot, provider):
    from daemon.scheduler import digest_job, digest_retry_name
    from providers.base import FlightSearchError

    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    # Oceania has 6 airports, 1 day = 6 queries. Fail 4 of 6 (>50%) -> retry, keeping the progress message.
    fail_count = 0

    async def mostly_failing(origin, destination, departure_date, *args, **kwargs):
        nonlocal fail_count
        fail_count += 1
        if fail_count <= 4:
            raise FlightSearchError("offline")
        return [FlightOffer(origin, destination, departure_date, price=45.0, airline="Air")]

    provider.search_flights = mostly_failing
    await digest_job(digest_context(bot, digest.id))
    assert len(bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))) == 1
    # Never send-then-delete: the user got a notification for it and then found nothing in the chat.
    assert bot.telegram.calls_to("deleteMessage") == []
    assert "I'll try again at" in bot.telegram.last_text
    sent_before_retry = len(bot.telegram.calls_to("sendMessage"))

    # Now fail 3 of 6 (<=50%) on retry -> delivers immediately with note and schedules no further retry.
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    retry_job.schedule_removal()
    fail_count = 0

    async def half_failing(origin, destination, departure_date, *args, **kwargs):
        nonlocal fail_count
        fail_count += 1
        if fail_count <= 3:
            raise FlightSearchError("timeout")
        return [FlightOffer(origin, destination, departure_date, price=45.0, airline="Air")]

    provider.search_flights = half_failing
    assert retry_job.data.status is not None  # the retry reuses the same message
    await digest_job(digest_context(bot, retry_job.data))
    # Only the results were sent as a new message; the progress message was edited, not re-sent.
    assert len(bot.telegram.calls_to("sendMessage")) == sent_before_retry + 1
    assert "Weekly Flight Digest: ATH → Oceania" in bot.telegram.last_text
    assert "3 of 6 searches failed" in bot.telegram.last_text


async def test_digest_final_retry_delivers_partial_or_unreachable_without_retrying_again(bot, provider):
    from datetime import timedelta
    from daemon.scheduler import DIGEST_RETRIES, DigestRetry, digest_job, digest_retry_name
    from providers.base import FlightSearchError
    from utils.date_parser import now_local

    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    provider.search_flights = failing
    final_retry = DigestRetry(digest.id, DIGEST_RETRIES, now_local() + timedelta(minutes=30))

    await digest_job(digest_context(bot, final_retry))
    assert "couldn't reach the flight search" in bot.telegram.last_text
    assert bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id)) == ()

    # On the final retry with >50% failures but some deals found, deliver the partial deals.
    fail_count = 0

    async def mostly_failing(origin, destination, departure_date, *args, **kwargs):
        nonlocal fail_count
        fail_count += 1
        if fail_count <= 5:
            raise FlightSearchError("offline")
        return [FlightOffer(origin, destination, departure_date, price=45.0, airline="Air")]

    provider.search_flights = mostly_failing
    await digest_job(digest_context(bot, final_retry))
    assert "5 of 6 searches failed" in bot.telegram.last_text
    assert "€45.00" in bot.telegram.last_text
    assert bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id)) == ()


async def test_digest_caches_prepared_report_when_final_delivery_fails(bot, provider, monkeypatch):
    from daemon.scheduler import digest_job, digest_retry_name

    monkeypatch.setattr("bot.delivery.NETWORK_RETRY_SECONDS", 0)
    provider.offers = offers_at(40.0, typical_min=90.0, typical_max=110.0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1, max_results=2)

    original = bot.telegram.do_request
    send_count = 0

    async def fail_after_progress(url, method, request_data=None, *args, **kwargs):
        nonlocal send_count
        if url.rsplit("/", 1)[1] == "sendMessage":
            send_count += 1
            if send_count > 1:
                bot.telegram.sending_fails = True
        return await original(url, method, request_data, *args, **kwargs)

    monkeypatch.setattr(bot.telegram, "do_request", fail_after_progress)
    await digest_job(digest_context(bot, digest.id))
    queries_after_first_attempt = len(provider.queries)
    assert queries_after_first_attempt > 0
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    assert retry_job.data.prepared is not None

    # Restore Telegram and run the retry: 0 extra Google queries, collapsible track buttons work.
    monkeypatch.setattr(bot.telegram, "do_request", original)
    bot.telegram.sending_fails = False
    await digest_job(digest_context(bot, retry_job.data))
    assert len(provider.queries) == queries_after_first_attempt
    assert "Weekly Flight Digest: ATH → Oceania" in bot.telegram.last_text
    assert bot.telegram.last_buttons() == [("🔔 Track a deal", "deals:show")]
    await bot.press("deals:show", message_id=bot.telegram.last_message_id)
    assert bot.telegram.button_data("Track #1").startswith("trk:add:ATH:")


async def test_digest_retry_drops_quietly_after_sleep_deadline(bot, provider):
    from datetime import timedelta
    from daemon.scheduler import DigestRetry, digest_job, digest_retry_name
    from utils.date_parser import now_local

    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    expired_retry = DigestRetry(digest.id, 1, now_local() - timedelta(minutes=1))

    await digest_job(digest_context(bot, expired_retry))
    assert provider.queries == []
    assert bot.telegram.calls_to("sendMessage") == []
    assert bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id)) == ()


async def test_unschedule_digest_removes_pending_retry_and_retry_removes_weekly_if_blocked(bot, provider, monkeypatch):
    from daemon.scheduler import digest_job, digest_job_name, digest_retry_name, unschedule_digest

    monkeypatch.setattr("bot.delivery.NETWORK_RETRY_SECONDS", 0)
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    schedule_digest(bot.app.job_queue, digest, timezone.utc)
    bot.telegram.sending_fails = True
    await digest_job(digest_context(bot, digest.id))
    assert len(bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))) == 1

    # Unscheduling removes both weekly and retry jobs.
    unschedule_digest(bot.app.job_queue, digest.id)
    assert bot.app.job_queue.get_jobs_by_name(digest_job_name(digest.id)) == ()
    assert bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id)) == ()

    # If the user blocks the bot before a retry fires, the retry removes the weekly job too.
    bot.services.digest_runs.clear()
    schedule_digest(bot.app.job_queue, digest, timezone.utc)
    await digest_job(digest_context(bot, digest.id))
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    bot.telegram.sending_fails = False
    bot.telegram.blocked_chats.add(USER_ID)
    await digest_job(digest_context(bot, retry_job.data))
    assert (await bot.services.db.get_digest(digest.id)).status == PAUSED
    assert bot.app.job_queue.get_jobs_by_name(digest_job_name(digest.id)) == ()


def blocked_after(provider, worked: int):
    """The provider answers `worked` searches, then fails like a rate-limited one. Returns the searches made."""
    from providers.base import FlightSearchError
    asked = []

    async def search(origin, destination, departure_date, *args, **kwargs):
        asked.append(destination)
        if len(asked) > worked:
            raise FlightSearchError("blocked")
        return [FlightOffer(origin, destination, departure_date, price=40.0 + len(asked), airline="Air")]

    provider.search_flights = search
    return asked


async def test_digest_retry_searches_only_what_failed_and_reports_everything(bot, provider):
    from daemon.scheduler import digest_job, digest_retry_name

    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1, max_results=20)
    first = blocked_after(provider, worked=2)
    await digest_job(digest_context(bot, digest.id))
    assert len(first) == 6
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    assert {code for code, _ in retry_job.data.found} == set(first[:2])

    second = blocked_after(provider, worked=6)
    await digest_job(digest_context(bot, retry_job.data))
    assert sorted(second) == sorted(first[2:])  # the 2 that worked aren't searched again
    report = bot.telegram.last_text
    assert "failed" not in report
    # Deals from both attempts are in it (at most two per country, so not all six).
    assert any(f"✈️ {code}</b>" in report for code in first[:2])
    assert any(f"✈️ {code}</b>" in report for code in second)


async def test_digest_retry_time_counts_from_the_end_of_the_search(bot, provider, monkeypatch):
    from datetime import datetime, timedelta
    from daemon.scheduler import digest_job, digest_retry_name
    from providers.base import FlightSearchError

    now = [datetime(2027, 1, 10, 15, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr("daemon.scheduler.now_local", lambda tz=None: now[0])
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)

    async def slow_and_blocked(*args, **kwargs):
        now[0] += timedelta(minutes=1)  # 6 searches: the digest takes 6 minutes
        raise FlightSearchError("blocked")

    provider.search_flights = slow_and_blocked
    await digest_job(digest_context(bot, digest.id))
    assert "I'll try again at 15:21" in bot.telegram.last_text

    # A search that ends too close to the deadline promises nothing, since the retry would come too late.
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    retry_job.schedule_removal()
    now[0] = retry_job.data.deadline - timedelta(minutes=18)
    await digest_job(digest_context(bot, retry_job.data))
    assert "try again at" not in bot.telegram.last_text and "couldn't run" in bot.telegram.last_text
    assert bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id)) == ()


async def test_expired_digest_retry_replaces_the_promise_to_try_again(bot, provider):
    from datetime import timedelta
    from daemon.scheduler import digest_job, digest_retry_name
    from utils.date_parser import now_local

    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=1)
    provider.search_flights = failing
    await digest_job(digest_context(bot, digest.id))
    assert "I'll try again at" in bot.telegram.last_text
    [retry_job] = bot.app.job_queue.get_jobs_by_name(digest_retry_name(digest.id))
    retry_job.data.deadline = now_local() - timedelta(seconds=1)
    await digest_job(digest_context(bot, retry_job.data))
    assert "couldn't be finished in time" in bot.telegram.last_text
    assert f"next {digest.delivery_day} at {digest.delivery_time}" in bot.telegram.last_text

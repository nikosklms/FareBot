import asyncio

from bot.formatting import short_window
from providers.base import FlightOffer
from tests.fakes import future


def priced(price_for_day=None, airline="Aegean", is_direct=True):
    def offers(origin, destination, day):
        price = price_for_day(day) if price_for_day else 99.0
        return [FlightOffer(origin, destination, day, price=price, airline=airline, is_direct=is_direct,
                            booking_url="https://flights.example/best")]
    return offers


async def start_to_dates(bot):
    await bot.send("/search")
    await bot.send("Athens")
    await bot.press(bot.telegram.button_data("ATH"))
    await bot.send("london")
    await bot.press(bot.telegram.button_data("LON -"))


async def test_full_wizard_single_date(bot, provider):
    provider.offers = priced()
    await bot.send("/search")
    assert "Step 1/4" in bot.telegram.last_text
    await bot.send("Athens")
    assert "Which airport" in bot.telegram.last_text
    await bot.press(bot.telegram.button_data("ATH"))
    assert "Step 2/4" in bot.telegram.last_text
    await bot.send("LON")
    await bot.press("src:dst:LON")
    assert "Step 3/4" in bot.telegram.last_text
    await bot.send(future(10))
    assert "Step 4/4" in bot.telegram.last_text
    await bot.press("src:direct:1")
    await bot.finish_background_task()

    assert provider.queries == [("ATH", "LON", future(10), True)]
    assert "<b>€99.00</b>" in bot.telegram.last_text
    assert bot.telegram.button_data("View Best Offer") == "https://flights.example/best"
    assert bot.telegram.button_data("Track This Route") == f"trk:add:ATH:LON:{future(10)}::99.00:1"


async def test_range_search_shows_dates_and_tracks_whole_range(bot, provider):
    provider.offers = priced(lambda day: 50.0 if day == future(11) else 80.0)
    await start_to_dates(bot)
    await bot.send(f"{future(10)}..{future(12)}")
    await bot.press("src:direct:0")
    await bot.finish_background_task()

    assert len(provider.queries) == 3
    assert any("⬜" * 10 + " 0%" in text and "· 3 days" in text for text in bot.telegram.texts)
    assert f"€50.00</b></a> ({future(11)})" in bot.telegram.last_text
    assert bot.telegram.button_data("Track") == f"trk:add:ATH:LON:{future(10)}:{future(12)}:50.00:0"


async def test_preset_dates(bot, provider):
    await start_to_dates(bot)
    await bot.press("src:date:preset:next_7_days")
    assert f"{future(1)} ➔ {future(7)}" in bot.telegram.last_text


async def test_calendar_range_selection(bot):
    await start_to_dates(bot)
    await bot.press("src:date:cal:open")
    assert "first day of the range" in bot.telegram.last_text
    await bot.press(f"src:date:cal:nav:{future(40)[:7]}")
    assert bot.telegram.calls[-1][0] == "editMessageReplyMarkup"
    await bot.press(f"src:date:cal:day:{future(12)}")
    assert "Now pick the last day" in bot.telegram.last_text
    assert ("🚩" + str(int(future(12)[-2:])), f"src:date:cal:day:{future(12)}") in bot.telegram.last_buttons()
    await bot.press(f"src:date:cal:day:{future(15)}")
    assert f"{future(12)} ➔ {future(15)}" in bot.telegram.last_text
    assert "Step 4/4" in bot.telegram.last_text


async def test_calendar_single_mode(bot):
    await start_to_dates(bot)
    await bot.press("src:date:cal:open")
    await bot.press("src:date:cal:mode:single")
    await bot.press(f"src:date:cal:day:{future(20)}")
    assert f"<b>Date</b>: {future(20)}\n" in bot.telegram.last_text


async def test_rejects_bad_and_past_dates(bot):
    await start_to_dates(bot)
    await bot.send("next friday")
    assert "couldn't read that date" in bot.telegram.last_text
    await bot.send("2020-01-01")
    assert "in the past" in bot.telegram.last_text


async def test_unknown_place(bot, monkeypatch):
    monkeypatch.setattr(bot.services.resolver, "resolve", lambda text, limit=5: [])
    await bot.send("/search")
    await bot.send("Atlantis")
    assert "don't know that place" in bot.telegram.last_text
    await bot.send(f"/search Atlantis LON {future(5)}")
    assert "I don't know 'Atlantis'" in bot.telegram.last_text


async def test_no_results(bot):
    await bot.send(f"/search ATH LON {future(10)}")
    await bot.finish_background_task()
    assert "No flights found" in bot.telegram.last_text


async def test_shortcut_runs_search_and_validates(bot, provider):
    provider.offers = priced()
    await bot.send(f"/search ATH LON {future(10)} direct")
    await bot.finish_background_task()
    assert provider.queries == [("ATH", "LON", future(10), True)]

    await bot.send("/search ATH LON")
    assert "Usage" in bot.telegram.last_text
    await bot.send("/search ATH LON someday")
    assert "couldn't read that date" in bot.telegram.last_text
    await bot.send("/search ATH LON 2020-01-01")
    assert "in the past" in bot.telegram.last_text


async def test_stop_button_cancels_running_search(bot, provider):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_search(*args, **kwargs):
        started.set()
        await release.wait()
        return []
    provider.search_flights = slow_search

    await bot.send(f"/search ATH LON {future(10)}..{future(12)}")
    assert bot.telegram.button_data("Stop") == "task:stop"
    task = bot.user_data["running_task"]
    await started.wait()
    await bot.press("task:stop")
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    assert "Search stopped" in bot.telegram.last_text


async def test_cancel_button_and_command_end_wizard(bot):
    await bot.send("/search")
    await bot.press("cancel")
    assert bot.telegram.last_text == "❌ Cancelled."
    sent_before = len(bot.telegram.calls)
    await bot.send("Athens")
    assert len(bot.telegram.calls) == sent_before

    await bot.send("/search")
    await bot.send("/cancel")
    assert bot.telegram.last_text == "❌ Cancelled."
    sent_before = len(bot.telegram.calls)
    await bot.send("Athens")
    assert len(bot.telegram.calls) == sent_before


async def test_starting_another_wizard_ends_the_first(bot):
    await bot.send("/search")
    await bot.send("/track")
    replies_before = len(bot.telegram.texts)
    await bot.send("Athens")
    assert len(bot.telegram.texts) == replies_before + 1
    await bot.press(bot.telegram.button_data("ATH"))
    assert "Step 2/6" in bot.telegram.last_text


async def test_results_say_when_a_flight_lands_at_another_airport(bot, provider):
    def offers(origin, destination, day):
        return [FlightOffer(origin, "LAX", day, price=499.0, airline="Asiana"),
                FlightOffer(origin, "ONT", day, price=450.0, airline="United", is_direct=False)]
    provider.offers = offers
    await bot.send(f"/search ICN LAX {future(10)}")
    await bot.finish_background_task()
    lines = [line for line in bot.telegram.last_text.split("\n") if "€" in line]
    assert lines[0].endswith("→ Ontario California (ONT)")
    assert "→" not in lines[1].split("—")[1]


async def test_search_says_when_google_could_not_be_reached(bot, provider):
    from providers.base import FlightSearchError
    calls = []

    async def flaky(origin, destination, departure_date, **kwargs):
        calls.append(departure_date)
        if departure_date == future(11) or len(calls) > 10:
            raise FlightSearchError("rate limited")
        return [FlightOffer(origin, destination, departure_date, price=99.0, airline="Aegean")]
    provider.search_flights = flaky

    await bot.send(f"/search ATH LON {future(10)}..{future(12)}")
    await bot.finish_background_task()
    assert "€99.00" in bot.telegram.last_text and "1 of 3 days failed" in bot.telegram.last_text

    await bot.send(f"/search ATH LON {future(11)}")
    await bot.finish_background_task()
    assert "couldn't reach the flight search" in bot.telegram.last_text


async def test_search_limit_checks_fewer_days_and_says_so(bot, provider):
    provider.max_searches_per_run = 3
    provider.offers = lambda origin, destination, day: [FlightOffer(origin, destination, day, price=50.0, airline="Air")]
    await bot.send(f"/search ATH LON {future(10)}..{future(20)}")
    await bot.finish_background_task()
    assert [day for _, _, day, _ in provider.queries] == [future(10), future(15), future(20)]
    assert f"skipped {short_window(future(11), future(14))}, {short_window(future(16), future(19))}." in bot.telegram.last_text and "€50.00" in bot.telegram.last_text


async def test_calendar_rejects_ranges_over_330_days(bot):
    await start_to_dates(bot)
    await bot.press("src:date:cal:open")
    await bot.press(f"src:date:cal:day:{future(1)}")
    await bot.press(f"src:date:cal:day:{future(340)}")
    assert "range is too long" in bot.telegram.last_text
    assert "Step 4/4" not in bot.telegram.last_text


async def test_rejects_same_origin_and_destination(bot, provider):
    await bot.send(f"/search ATH ATH {future(5)}")
    assert "must be different" in bot.telegram.last_text
    assert provider.queries == []

    await bot.send("/search")
    await bot.press("src:org:ATH")
    await bot.send("ATH")
    await bot.press("src:dst:ATH")
    assert "must be different" in bot.telegram.last_text
    assert "Step 3/4" not in bot.telegram.last_text

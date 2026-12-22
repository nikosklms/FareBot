"""Offline tests for the Ignav provider, with the request and response fields from https://ignav.com/docs."""
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from bot.formatting import deal_report, explore_notes, short_window
from providers.base import FlightSearchError
from providers.factory import create_provider, provider_config_problem
from providers.ignav import IgnavProvider
from services.explore_engine import confirm_deals, find_deals, rank_deals


def days_from_now(days: int) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


def segment(origin, destination, departs, arrives, code="A3", name="Aegean", number="600"):
    return {"marketing_carrier_code": code, "marketing_carrier_name": name, "flight_number": number,
            "departure_airport": origin, "departure_time_local": departs,
            "arrival_airport": destination, "arrival_time_local": arrives}


def itinerary(amount, *segments, currency="EUR"):
    return {"ignav_id": "x", "cabin_class": "economy", "has_mixed_carriers": False,
            "price": {"amount": amount, "currency": currency, "status": "verified"},
            "outbound": {"carrier": "x", "duration_minutes": 100, "segments": list(segments)}}


class FakeIgnav:
    """Daily prices from `price(destination, day)`; an exact search finds a direct flight at that price + `surcharge`."""

    def __init__(self, price=lambda destination, day: 50, surcharge=0, currency="EUR"):
        self.price, self.surcharge, self.currency = price, surcharge, currency
        self.requests: list[tuple[str, dict]] = []
        self.failing: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.headers["x-api-key"] == "key"
        path, body = request.url.path, json.loads(request.content)
        self.requests.append((path, body))
        if path in self.failing:
            return httpx.Response(424, json={"error": {"type": "upstream_error", "code": "unable_to_complete_request",
                                                       "message": "x"}})
        if path == "/api/fares/cheapest-dates":
            first, last = (date.fromisoformat(body["departure_date_range"][k]) for k in ("start", "end"))
            assert 1 <= (last - first).days + 1 <= 31
            days = [(first + timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
            prices = {day: self.price(body["destination"], day) for day in days}
            return httpx.Response(200, json={"origin": body["origin"], "destination": body["destination"], "dates": [
                {"departure_date": day, "status": "priced" if amount else "no_price",
                 "price": {"amount": amount, "currency": self.currency, "status": "unverified"} if amount else None}
                for day, amount in prices.items()]})
        day = body["departure_date"]
        amount = self.price(body["destination"], day)
        return httpx.Response(200, json={"itineraries": [] if amount is None else [itinerary(
            amount + self.surcharge, segment(body["origin"], body["destination"], f"{day}T08:00:00", f"{day}T10:15:00"),
            currency=self.currency)]})

    def calls(self, path: str) -> list[dict]:
        return [body for p, body in self.requests if p == f"/api/fares/{path}"]

    def provider(self, **kwargs) -> IgnavProvider:
        return IgnavProvider(api_key="key", transport=httpx.MockTransport(self), **kwargs)


async def test_exact_search_request_and_parsing():
    seen = []

    def handler(request):
        seen.append((request.url, json.loads(request.content)))
        return httpx.Response(200, json={"itineraries": [
            itinerary(154.5, segment("ATH", "MUC", "2027-02-01T23:00:00", "2027-02-02T00:35:00", "LH", "Lufthansa", "1753"),
                      segment("MUC", "LHR", "2027-02-02T07:00:00", "2027-02-02T08:10:00", "BA", None, "947")),
            itinerary(99, segment("ATH", "LGW", "2027-02-01T08:00:00", "2027-02-01T10:15:00")),
            {"price": None, "outbound": {"segments": []}},
        ]})

    provider = IgnavProvider(api_key="key", transport=httpx.MockTransport(handler))
    offers = await provider.search_flights("ath", "lon", "2027-02-01")
    assert str(seen[0][0]) == "https://ignav.com/api/fares/one-way"
    assert seen[0][1] == {"origin": "ATH", "destination": "LON", "departure_date": "2027-02-01", "market": "GR"}
    direct, connecting = offers
    assert (direct.price, direct.currency, direct.airline, direct.flight_number) == (99.0, "EUR", "Aegean", "A3600")
    assert direct.is_direct and direct.destination == "LGW" and direct.departure_time == "08:00"
    assert connecting.airline == "Lufthansa, BA" and not connecting.is_direct and connecting.day_offset == 1
    assert not direct.price_only

    assert len(await provider.search_flights("ATH", "LON", "2027-02-01", direct_only=True)) == 1
    assert seen[1][1]["max_stops"] == 0


async def test_explore_uses_one_request_per_destination_and_looks_up_only_the_deals_shown():
    ignav = FakeIgnav(lambda destination, day: {"SYD": 700, "AKL": 900}.get(destination), surcharge=5)
    provider = ignav.provider()
    start, end = days_from_now(1), days_from_now(30)
    search = await find_deals(provider, "ATH", "oceania", start, end)
    assert len(ignav.requests) == search.total_queries == 6 and search.failed_queries == 0
    assert search.dates == search.window and len(search.window) == 30
    assert ignav.requests[0][1]["departure_date_range"] == {"start": start, "end": end}

    sections = await confirm_deals(provider, rank_deals(search.deals, "both", 10, "oceania"))
    assert len(ignav.calls("one-way")) == 2  # both lists show the same two deals
    assert [[(d.destination, d.price, d.airline) for d in s.deals] for s in sections] == [
        [("SYD", 705.0, "Aegean"), ("AKL", 905.0, "Aegean")]] * 2
    report = deal_report("t", sections)
    assert "🟢 Direct" in report and "(Aegean)" in report


async def test_confirming_drops_deals_that_are_gone_or_over_budget_and_keeps_failed_lookups():
    ignav = FakeIgnav(lambda destination, day: {"SYD": 95, "AKL": 80}.get(destination), surcharge=10)
    provider = ignav.provider()
    search = await find_deals(provider, "ATH", "oceania", days_from_now(1), days_from_now(3), max_budget=100)
    ranked = rank_deals(search.deals, "price", 10, "oceania")
    assert [d.destination for d in ranked[0].deals] == ["AKL", "SYD"]
    [section] = await confirm_deals(provider, ranked, max_budget=100)
    assert [(d.destination, d.price) for d in section.deals] == [("AKL", 90.0)]  # SYD really costs 105

    gone = FakeIgnav(lambda destination, day: None)
    assert await confirm_deals(gone.provider(), ranked, max_budget=100) == []

    gone.failing.add("/api/fares/one-way")
    [section] = await confirm_deals(gone.provider(), ranked, max_budget=100)
    assert section.deals == ranked[0].deals
    report = deal_report("t", [section])  # no guess about what isn't known
    assert "€80.00" in report and not any(word in report for word in ("Direct", "Connecting", "Various"))


async def test_long_windows_take_one_request_per_31_days_within_the_search_limit():
    ignav = FakeIgnav()
    window = days_from_now(1), days_from_now(93)
    search = await find_deals(ignav.provider(), "ATH", "oceania", *window)
    assert len(ignav.requests) == 6 * 3 and len(search.dates) == 93 and explore_notes(search) == ""

    limited = FakeIgnav()
    search = await find_deals(limited.provider(max_searches_per_run=12), "ATH", "oceania", *window)
    assert len(limited.requests) == 12 and (len(search.dates), len(search.window)) == (62, 93)
    # The month in the middle is the one left out, and the user is told exactly which dates.
    assert f"I skipped {short_window(days_from_now(32), days_from_now(62))}." in explore_notes(search)


async def test_a_retry_repeats_only_the_destinations_that_failed():
    ignav, known = FakeIgnav(), {}
    provider = ignav.provider()
    window = days_from_now(1), days_from_now(30)
    ignav.failing.add("/api/fares/cheapest-dates")
    assert (await find_deals(provider, "ATH", "oceania", *window, known=known)).all_failed and known == {}
    ignav.failing.clear()
    await find_deals(provider, "ATH", "oceania", *window, known=known)
    before = len(ignav.requests)
    assert len((await find_deals(provider, "ATH", "oceania", *window, known=known)).deals) == 6 * 30
    assert len(ignav.requests) == before


async def test_days_beyond_the_calendar_limit_are_left_out_of_the_request():
    ignav = FakeIgnav()
    provider = ignav.provider()
    offers = await provider.search_days("ATH", "LHR", [days_from_now(d) for d in (328, 329, 330)])
    assert ignav.requests[0][1]["departure_date_range"] == {"start": days_from_now(328), "end": days_from_now(329)}
    assert len(offers) == 2 and all(o.price_only for o in offers)
    assert await provider.search_days("ATH", "LHR", [days_from_now(330)]) == []
    assert len(ignav.requests) == 1


async def test_tracker_range_looks_up_only_the_cheapest_days():
    ignav = FakeIgnav(lambda destination, day: 40 + date.fromisoformat(day).toordinal() % 60)
    offers = await ignav.provider().search_flights_range("ATH", "LHR", days_from_now(1), days_from_now(40), direct_only=True)
    assert len(ignav.calls("cheapest-dates")) == 2 and len(ignav.calls("one-way")) == 5
    assert all(body["max_stops"] == 0 for _, body in ignav.requests)
    every_price = sorted(ignav.price("LHR", days_from_now(d)) for d in range(1, 41))
    assert [o.price for o in offers] == every_price[:5] and all(o.airline == "Aegean" for o in offers)
    nothing = FakeIgnav(lambda destination, day: None)
    assert await nothing.provider().search_flights_range("ATH", "LHR", days_from_now(1), days_from_now(9)) == []


async def test_prices_from_a_market_without_euros_are_refused():
    provider = FakeIgnav(currency="GBP").provider(market="gb")
    with pytest.raises(FlightSearchError, match="GBP, not EUR"):
        await provider.search_days("ATH", "LHR", [days_from_now(1)])
    with pytest.raises(FlightSearchError, match="GBP, not EUR"):
        await provider.search_flights("ATH", "LHR", days_from_now(1))


@pytest.mark.parametrize("status, code", [(402, "billing_required"), (429, "monthly_spend_limit_reached")])
async def test_billing_errors_name_the_reason_and_dont_pause_or_retry(status, code):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"error": {"type": "billing_error", "code": code, "message": "x"}})

    provider = IgnavProvider(api_key="key", transport=httpx.MockTransport(handler))
    with pytest.raises(FlightSearchError, match=f"HTTP {status} \\({code}\\)"):
        await provider.search_flights("ATH", "LHR", "2027-02-01")
    assert len(calls) == 1 and provider.stats().rate_limit_pauses == 0


async def test_an_error_page_that_isnt_json_still_reports_the_status():
    provider = IgnavProvider(api_key="key", transport=httpx.MockTransport(lambda r: httpx.Response(500, text="<html>")))
    with pytest.raises(FlightSearchError, match="HTTP 500$"):
        await provider.search_flights("ATH", "LHR", "2027-02-01")


def test_factory_needs_the_key_and_reads_the_market(monkeypatch):
    for var in ("IGNAV_API_KEY", "IGNAV_MARKET", "API_MAX_SEARCHES"):
        monkeypatch.delenv(var, raising=False)
    assert "IGNAV_API_KEY" in provider_config_problem("ignav")
    monkeypatch.setenv("IGNAV_API_KEY", "key")
    assert create_provider("ignav")._market == "GR"
    monkeypatch.setenv("IGNAV_MARKET", "de")
    provider = create_provider("ignav")
    assert isinstance(provider, IgnavProvider) and provider._market == "DE"


async def test_ignav_digest_end_to_end(bot):
    from daemon.scheduler import digest_job
    from tests.fakes import USER_ID
    from tests.test_scheduler import digest_context
    ignav = FakeIgnav(lambda destination, day: 700 if destination == "SYD" else None)
    bot.services.provider = ignav.provider()
    digest = await bot.services.db.create_digest(USER_ID, "ATH", "oceania", days_ahead=30)
    await digest_job(digest_context(bot, digest.id))
    assert len(ignav.calls("cheapest-dates")) == 6 and len(ignav.calls("one-way")) == 1
    assert "€700.00" in bot.telegram.last_text and "(Aegean)" in bot.telegram.last_text

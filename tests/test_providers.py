"""Offline unit tests for optional API flight providers and factory selection."""
import asyncio
import json

import httpx
import pytest

import config
from providers.amadeus import AMADEUS_PROD_URL, AMADEUS_TEST_URL, AmadeusProvider
from providers.api_base import ApiFlightProvider, calc_day_offset, parse_iso_datetime
from providers.base import FlightOffer, FlightSearchError, PartialSearchError
from providers.duffel import DuffelProvider
from providers.factory import (
    create_provider,
    normalize_provider_name,
    provider_config_problem,
)
from providers.fast_flights import FastFlightsProvider
from providers.kiwi import KiwiProvider
from providers.serp import SearchApiProvider, SerpApiProvider

ALL_PROVIDER_ENV_VARS = (
    "FLIGHT_PROVIDER",
    "AMADEUS_CLIENT_ID",
    "AMADEUS_CLIENT_SECRET",
    "AMADEUS_ENV",
    "DUFFEL_API_KEY",
    "KIWI_API_KEY",
    "SERPAPI_API_KEY",
    "SEARCHAPI_API_KEY",
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        wake = self.now + seconds
        await asyncio.sleep(0)
        self.now = max(self.now, wake)


def _clear_provider_env(monkeypatch):
    for var in ALL_PROVIDER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Factory & config tests
# ---------------------------------------------------------------------------

def test_factory_defaults_to_google_flights(monkeypatch):
    _clear_provider_env(monkeypatch)
    assert normalize_provider_name() == "google"
    assert isinstance(create_provider(), FastFlightsProvider)

    monkeypatch.setenv("FLIGHT_PROVIDER", "fast_flights")
    assert normalize_provider_name() == "google"
    assert isinstance(create_provider(), FastFlightsProvider)


def test_factory_creates_each_api_provider(monkeypatch):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("AMADEUS_CLIENT_ID", "id")
    monkeypatch.setenv("AMADEUS_CLIENT_SECRET", "secret")
    monkeypatch.setenv("AMADEUS_ENV", "test")
    amadeus = create_provider("amadeus")
    assert isinstance(amadeus, AmadeusProvider)
    assert amadeus._base_url == AMADEUS_TEST_URL

    monkeypatch.setenv("DUFFEL_API_KEY", "duffel_tok")
    assert isinstance(create_provider("duffel"), DuffelProvider)

    monkeypatch.setenv("KIWI_API_KEY", "kiwi_tok")
    assert isinstance(create_provider("kiwi"), KiwiProvider)

    monkeypatch.setenv("SERPAPI_API_KEY", "serp_tok")
    assert isinstance(create_provider("serpapi"), SerpApiProvider)

    monkeypatch.setenv("SEARCHAPI_API_KEY", "search_tok")
    assert isinstance(create_provider("searchapi"), SearchApiProvider)


def test_factory_rejects_unknown_provider_and_missing_env(monkeypatch):
    _clear_provider_env(monkeypatch)
    assert "Unknown FLIGHT_PROVIDER 'bogus'" in provider_config_problem("bogus")
    with pytest.raises(ValueError, match="Unknown FLIGHT_PROVIDER"):
        create_provider("bogus")

    assert "AMADEUS_CLIENT_ID" in provider_config_problem("amadeus")
    assert "AMADEUS_CLIENT_SECRET" in provider_config_problem("amadeus")
    with pytest.raises(ValueError, match="AMADEUS_CLIENT_ID"):
        create_provider("amadeus")

    with pytest.raises(ValueError, match="DUFFEL_API_KEY"):
        create_provider("duffel")


def test_check_config_warns_on_invalid_provider(monkeypatch, caplog):
    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    monkeypatch.setenv("ALLOWED_USERS", "123")
    monkeypatch.setenv("FLIGHT_PROVIDER", "serpapi")
    config.check_config()
    assert "SERPAPI_API_KEY" in caplog.text


# ---------------------------------------------------------------------------
# Helpers & shared ApiFlightProvider behavior
# ---------------------------------------------------------------------------

def test_parse_iso_datetime_and_day_offset():
    assert parse_iso_datetime("2026-06-10T08:15:00") == ("2026-06-10", "08:15")
    assert parse_iso_datetime("2026-06-10T23:50:00Z") == ("2026-06-10", "23:50")
    assert parse_iso_datetime("2026-06-11 04:05") == ("2026-06-11", "04:05")
    assert parse_iso_datetime("not-a-date") == (None, None)
    assert calc_day_offset("2026-06-10", "2026-06-11") == 1
    assert calc_day_offset("2026-06-10", "2026-06-09") == 0
    assert calc_day_offset(None, "2026-06-11") == 0


class DummyApiProvider(ApiFlightProvider):
    def __init__(self, handler, **kwargs):
        super().__init__(transport=httpx.MockTransport(handler), **kwargs)
        self.route_calls = 0

    async def _search_route(self, origin, destination, departure_date, return_date, currency, direct_only):
        self.route_calls += 1
        resp = await self._request("GET", f"https://example.test/search/{departure_date}")
        data = await self._json(resp)
        return [
            FlightOffer(origin=origin, destination=destination, departure_date=departure_date,
                        price=float(item["price"]), is_direct=bool(item["direct"]))
            for item in data["offers"]
        ]


async def test_api_base_caching_and_retry_after():
    attempts = 0
    clock = FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "12"})
        return httpx.Response(200, json={"offers": [{"price": 120, "direct": False}, {"price": 90, "direct": True}]})

    provider = DummyApiProvider(handler, clock=clock.clock, sleep=clock.sleep)
    offers = await provider.search_flights("ath", "lon", "2027-01-10")
    assert [o.price for o in offers] == [90.0, 120.0]
    assert clock.sleeps == [12.0]
    assert attempts == 2

    # Repeated search served from cache without another HTTP call.
    cached = await provider.search_flights("ATH", "LON", "2027-01-10")
    assert [o.price for o in cached] == [90.0, 120.0]
    assert attempts == 2
    assert provider.stats().from_cache == 1
    assert await provider.check_health() is None
    assert attempts == 2
    await provider.close()


async def test_api_base_range_partial_and_total_failure():
    def partial_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("2027-01-11"):
            return httpx.Response(500)
        return httpx.Response(200, json={"offers": [{"price": 75, "direct": True}]})

    provider = DummyApiProvider(partial_handler)
    with pytest.raises(PartialSearchError) as exc:
        await provider.search_flights_range("ATH", "LON", "2027-01-10", "2027-01-12")
    assert [o.price for o in exc.value.offers] == [75.0, 75.0]
    await provider.close()

    def failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502)

    failing = DummyApiProvider(failing_handler)
    with pytest.raises(FlightSearchError):
        await failing.search_flights_range("ATH", "LON", "2027-01-10", "2027-01-11")
    await failing.close()


# ---------------------------------------------------------------------------
# Amadeus
# ---------------------------------------------------------------------------

async def test_amadeus_oauth_cache_refresh_and_parsing():
    calls: list[tuple[str, str, dict]] = []
    token_count = 0
    search_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_count, search_count
        calls.append((request.method, str(request.url), dict(request.headers)))
        if request.url.path == "/v1/security/oauth2/token":
            token_count += 1
            return httpx.Response(200, json={"access_token": f"tok_{token_count}", "expires_in": 1800})
        if request.url.path == "/v2/shopping/flight-offers":
            search_count += 1
            if search_count == 2:  # force one 401 refresh on second uncached search
                return httpx.Response(401)
            assert request.headers["authorization"] == f"Bearer tok_{token_count}"
            return httpx.Response(200, json={
                "data": [
                    {
                        "price": {"currency": "EUR", "grandTotal": "154.50"},
                        "itineraries": [{
                            "segments": [
                                {
                                    "departure": {"iataCode": "ATH", "at": "2027-02-01T23:00:00"},
                                    "arrival": {"iataCode": "MUC", "at": "2027-02-02T00:35:00"},
                                    "carrierCode": "LH",
                                    "number": "1753",
                                },
                                {
                                    "departure": {"iataCode": "MUC", "at": "2027-02-02T07:00:00"},
                                    "arrival": {"iataCode": "LHR", "at": "2027-02-02T08:10:00"},
                                    "carrierCode": "BA",
                                    "number": "947",
                                },
                            ]
                        }],
                    },
                    {
                        "price": {"currency": "EUR", "total": "99.00"},
                        "itineraries": [{
                            "segments": [{
                                "departure": {"iataCode": "ATH", "at": "2027-02-01T08:00:00"},
                                "arrival": {"iataCode": "LHR", "at": "2027-02-01T10:15:00"},
                                "carrierCode": "A3",
                                "number": "600",
                            }]
                        }],
                    },
                ],
                "dictionaries": {"carriers": {"LH": "Lufthansa", "BA": "British Airways", "A3": "Aegean"}},
            })
        return httpx.Response(404)

    clock = FakeClock()
    provider = AmadeusProvider(
        client_id="cid", client_secret="csec", env="production",
        transport=httpx.MockTransport(handler), clock=clock.clock, sleep=clock.sleep,
    )
    assert provider._base_url == AMADEUS_PROD_URL

    offers = await provider.search_flights("ATH", "LHR", "2027-02-01")
    assert len(offers) == 2
    assert offers[0].price == 99.0 and offers[0].airline == "Aegean" and offers[0].is_direct is True
    assert offers[0].flight_number == "A3600" and offers[0].departure_time == "08:00"
    assert offers[1].price == 154.5 and offers[1].airline == "Lufthansa, British Airways"
    assert offers[1].is_direct is False and offers[1].day_offset == 1
    assert token_count == 1

    # Second uncached query with direct_only=True hits 401 -> refreshes token -> sends nonStop=true.
    direct = await provider.search_flights("ATH", "LHR", "2027-02-01", direct_only=True)
    assert len(direct) == 1 and direct[0].is_direct is True
    assert token_count == 2
    assert "nonStop=true" in calls[-1][1]

    # Health check must make zero requests.
    before = len(calls)
    assert await provider.check_health() is None
    assert len(calls) == before
    await provider.close()


# ---------------------------------------------------------------------------
# Duffel
# ---------------------------------------------------------------------------

async def test_duffel_request_and_parsing():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        body = json.loads(request.content.decode())
        assert request.method == "POST"
        assert request.url.path == "/air/offer_requests"
        assert request.url.params["return_offers"] == "true"
        assert request.headers["authorization"] == "Bearer duffel_key"
        assert request.headers["duffel-version"] == "v2"
        assert body["data"]["max_connections"] == 0
        return httpx.Response(201, json={
            "data": {
                "offers": [
                    {
                        "total_amount": "142.30",
                        "total_currency": "EUR",
                        "owner": {"name": "Aegean Airlines"},
                        "slices": [{
                            "segments": [{
                                "origin": {"iata_code": "ATH"},
                                "destination": {"iata_code": "LHR"},
                                "departing_at": "2027-03-05T09:10:00",
                                "arriving_at": "2027-03-05T11:25:00",
                                "marketing_carrier": {"iata_code": "A3", "name": "Aegean Airlines"},
                                "marketing_carrier_flight_number": "602",
                            }]
                        }],
                    },
                    {
                        "total_amount": "110.00",
                        "total_currency": "EUR",
                        "slices": [{
                            "segments": [
                                {
                                    "origin": {"iata_code": "ATH"},
                                    "destination": {"iata_code": "FCO"},
                                    "departing_at": "2027-03-05T07:00:00",
                                    "arriving_at": "2027-03-05T08:30:00",
                                    "marketing_carrier": {"iata_code": "AZ", "name": "ITA"},
                                    "marketing_carrier_flight_number": "719",
                                },
                                {
                                    "origin": {"iata_code": "FCO"},
                                    "destination": {"iata_code": "LHR"},
                                    "departing_at": "2027-03-05T10:00:00",
                                    "arriving_at": "2027-03-05T11:50:00",
                                    "marketing_carrier": {"iata_code": "BA", "name": "British Airways"},
                                    "marketing_carrier_flight_number": "551",
                                },
                            ]
                        }],
                    },
                ]
            }
        })

    provider = DuffelProvider(api_key="duffel_key", transport=httpx.MockTransport(handler))
    offers = await provider.search_flights("ATH", "LHR", "2027-03-05", direct_only=True)
    assert len(offers) == 1
    assert offers[0].price == 142.30 and offers[0].flight_number == "A3602"
    assert offers[0].departure_time == "09:10" and offers[0].arrival_time == "11:25"
    assert "google.com/travel/flights/search?tfs=" in offers[0].booking_url
    assert await provider.check_health() is None
    assert len(seen) == 1
    await provider.close()


# ---------------------------------------------------------------------------
# Kiwi
# ---------------------------------------------------------------------------

async def test_kiwi_single_and_native_range_search():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.headers["apikey"] == "kiwi_key"
        return httpx.Response(200, json={
            "data": [
                {
                    "price": 59,
                    "deep_link": "https://www.kiwi.com/deep?test=1",
                    "route": [
                        {
                            "flyFrom": "SKG",
                            "flyTo": "STN",
                            "airline": "FR",
                            "flight_no": 1234,
                            "local_departure": "2027-04-02T14:20:00.000Z",
                            "local_arrival": "2027-04-02T16:05:00.000Z",
                            "return": 0,
                        },
                        {
                            "flyFrom": "STN",
                            "flyTo": "SKG",
                            "airline": "FR",
                            "flight_no": 1235,
                            "local_departure": "2027-04-05T10:00:00.000Z",
                            "local_arrival": "2027-04-05T15:30:00.000Z",
                            "return": 1,
                        },
                    ],
                }
            ]
        })

    provider = KiwiProvider(api_key="kiwi_key", transport=httpx.MockTransport(handler))
    offers = await provider.search_flights("SKG", "LON", "2027-04-02", return_date="2027-04-05", direct_only=True)
    assert seen[0].url.params["date_from"] == "02/04/2027"
    assert seen[0].url.params["return_from"] == "05/04/2027"
    assert seen[0].url.params["max_stopovers"] == "0"
    assert len(offers) == 1
    assert offers[0].origin == "SKG" and offers[0].destination == "STN"
    assert offers[0].is_direct is True  # return leg ignored
    assert offers[0].booking_url == "https://www.kiwi.com/deep?test=1"
    assert offers[0].flight_number == "FR1234"

    # Native range search uses a single HTTP request instead of one per day.
    ranged = await provider.search_flights_range("SKG", "LON", "2027-04-01", "2027-04-10")
    assert len(seen) == 2
    assert seen[1].url.params["date_from"] == "01/04/2027"
    assert seen[1].url.params["date_to"] == "10/04/2027"
    assert len(ranged) == 1

    # Empty range makes no request.
    assert await provider.search_flights_range("SKG", "LON", "2027-04-10", "2027-04-01") == []
    assert await provider.check_health() is None
    assert len(seen) == 2
    await provider.close()


# ---------------------------------------------------------------------------
# SerpApi & SearchApi
# ---------------------------------------------------------------------------

async def test_serpapi_and_searchapi_params_and_parsing():
    serp_requests: list[httpx.Request] = []
    search_requests: list[httpx.Request] = []

    serp_payload = {
        "price_insights": {"typical_price_range": [90, 180]},
        "best_flights": [{
            "price": 115,
            "flights": [{
                "departure_airport": {"id": "ATH", "time": "2027-05-10 08:00"},
                "arrival_airport": {"id": "CDG", "time": "2027-05-10 10:30"},
                "airline": "Air France",
                "flight_number": "AF 1533",
            }],
        }],
        "other_flights": [{
            "price": 102,
            "flights": [
                {
                    "departure_airport": {"id": "ATH", "date": "2027-05-10", "time": "23:15"},
                    "arrival_airport": {"id": "MXP", "date": "2027-05-11", "time": "00:50"},
                    "airline": "Aegean",
                    "flight_number": "A3 660",
                },
                {
                    "departure_airport": {"id": "MXP", "date": "2027-05-11", "time": "07:00"},
                    "arrival_airport": {"id": "ORY", "date": "2027-05-11", "time": "08:30"},
                    "airline": "easyJet",
                    "flight_number": "U2 4112",
                },
            ],
        }],
    }

    def serp_handler(request: httpx.Request) -> httpx.Response:
        serp_requests.append(request)
        return httpx.Response(200, json=serp_payload)

    def search_handler(request: httpx.Request) -> httpx.Response:
        search_requests.append(request)
        return httpx.Response(200, json=serp_payload)

    serp = SerpApiProvider(api_key="serp_k", transport=httpx.MockTransport(serp_handler))
    offers = await serp.search_flights("ATH", "PAR", "2027-05-10")
    assert serp_requests[0].url.params["type"] == "2"
    assert serp_requests[0].url.params["api_key"] == "serp_k"
    assert len(offers) == 2
    assert offers[0].price == 102.0 and offers[0].is_direct is False
    assert offers[0].day_offset == 1 and offers[0].typical_min == 90.0 and offers[0].typical_max == 180.0
    assert offers[1].price == 115.0 and offers[1].airline == "Air France" and offers[1].is_direct is True
    assert offers[1].departure_time == "08:00" and offers[1].arrival_time == "10:30"

    direct_serp = await serp.search_flights("ATH", "PAR", "2027-05-10", direct_only=True)
    assert serp_requests[1].url.params["stops"] == "1"
    assert [o.price for o in direct_serp] == [115.0]
    assert await serp.check_health() is None
    assert len(serp_requests) == 2
    await serp.close()

    search_api = SearchApiProvider(api_key="search_k", transport=httpx.MockTransport(search_handler))
    direct_search = await search_api.search_flights("ATH", "PAR", "2027-05-10", direct_only=True)
    assert search_requests[0].url.params["flight_type"] == "one_way"
    assert search_requests[0].url.params["stops"] == "0"
    assert search_requests[0].url.params["api_key"] == "search_k"
    assert [o.price for o in direct_search] == [115.0]
    assert await search_api.check_health() is None
    assert len(search_requests) == 1
    await search_api.close()

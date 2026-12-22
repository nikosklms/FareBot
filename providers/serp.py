"""SerpApi and SearchApi Google Flights JSON API providers."""
from typing import Any, List, Optional

from providers.api_base import ApiFlightProvider, calc_day_offset, parse_iso_datetime
from providers.base import FlightOffer
from providers.fast_flights import build_google_flights_url
from services.airports_data import CITY_AIRPORTS, MULTI_AIRPORT_CITIES

SERPAPI_URL = "https://serpapi.com/search.json"
SEARCHAPI_URL = "https://www.searchapi.io/api/v1/search"
# Codes that name a city, not an airport. Both APIs document airport codes only, comma-separated for several.
CITY_CODES = {code for code, _, _ in CITY_AIRPORTS} | {"LON"}


def _destination_ids(code: str) -> str:
    """The city's airports, in one request: LON -> LHR,LGW,..., and IST -> IST,SAW like the Google provider."""
    return ",".join(c for c in MULTI_AIRPORT_CITIES.get(code, [code]) if c not in CITY_CODES)


def _origin_ids(code: str) -> str:
    """Only a city code stands for several airports here: someone leaving from BCN doesn't mean Girona."""
    return _destination_ids(code) if code in CITY_CODES else code


def _extract_typical_range(data: dict[str, Any]) -> tuple[Optional[float], Optional[float]]:
    insights = data.get("price_insights")
    if not isinstance(insights, dict):
        return None, None
    rng = insights.get("typical_price_range")
    if isinstance(rng, list) and len(rng) >= 2:
        try:
            low, high = float(rng[0]), float(rng[1])
            if 0 < low < high:
                return low, high
        except (TypeError, ValueError):
            pass
    return None, None


def _airport_date_time(airport_obj: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    raw_time = airport_obj.get("time")
    raw_date = airport_obj.get("date")
    if isinstance(raw_time, str):
        parsed_date, parsed_time = parse_iso_datetime(raw_time)
        if parsed_date or parsed_time:
            return parsed_date or (raw_date if isinstance(raw_date, str) else None), parsed_time
        return (raw_date if isinstance(raw_date, str) else None), raw_time.strip() or None
    return (raw_date if isinstance(raw_date, str) else None), None


def _parse_google_flights_json(
    data: dict[str, Any],
    default_origin: str,
    default_destination: str,
    departure_date: str,
    return_date: Optional[str],
    currency: str,
    direct_only: bool,
) -> List[FlightOffer]:
    typical_min, typical_max = _extract_typical_range(data)
    items = list(data.get("best_flights") or []) + list(data.get("other_flights") or [])
    offers: List[FlightOffer] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            price = float(item.get("price"))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        legs = [leg for leg in (item.get("flights") or []) if isinstance(leg, dict)]
        if not legs:
            continue
        first_leg, last_leg = legs[0], legs[-1]
        dep = first_leg.get("departure_airport") or {}
        arr = last_leg.get("arrival_airport") or {}
        orig = dep.get("id") or default_origin
        dest = arr.get("id") or default_destination
        dep_date, dep_time = _airport_date_time(dep)
        arr_date, arr_time = _airport_date_time(arr)
        airlines: list[str] = []
        for leg in legs:
            name = leg.get("airline")
            if isinstance(name, str) and name and name not in airlines:
                airlines.append(name)
        flight_number = first_leg.get("flight_number")
        offers.append(FlightOffer(
            origin=orig,
            destination=dest,
            departure_date=departure_date,
            return_date=return_date,
            price=price,
            currency=currency,
            airline=", ".join(airlines) or None,
            flight_number=flight_number if isinstance(flight_number, str) else None,
            booking_url=build_google_flights_url(orig, dest, departure_date, currency=currency,
                                                 direct_only=direct_only),
            is_direct=len(legs) == 1,
            departure_time=dep_time,
            arrival_time=arr_time,
            day_offset=calc_day_offset(dep_date, arr_date),
            typical_min=typical_min,
            typical_max=typical_max,
        ))
    return offers


class SerpApiProvider(ApiFlightProvider):
    """Flight search provider backed by SerpApi `engine=google_flights`."""

    def __init__(self, api_key: str, url: str = SERPAPI_URL, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._api_key = api_key
        self._url = url

    async def _search_route(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
    ) -> List[FlightOffer]:
        params: dict[str, Any] = {
            "engine": "google_flights",
            "departure_id": _origin_ids(origin),
            "arrival_id": _destination_ids(destination),
            "outbound_date": departure_date,
            "type": "1" if return_date else "2",
            "currency": currency,
            "api_key": self._api_key,
        }
        if return_date:
            params["return_date"] = return_date
        if direct_only:
            params["stops"] = "1"  # SerpApi: 1 = nonstop only

        response = await self._request("GET", self._url, params=params)
        payload = await self._json(response)
        return _parse_google_flights_json(payload, origin, destination, departure_date, return_date,
                                          currency, direct_only)


class SearchApiProvider(ApiFlightProvider):
    """Flight search provider backed by SearchApi `engine=google_flights`."""

    def __init__(self, api_key: str, url: str = SEARCHAPI_URL, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._api_key = api_key
        self._url = url

    async def _search_route(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
    ) -> List[FlightOffer]:
        params: dict[str, Any] = {
            "engine": "google_flights",
            "departure_id": _origin_ids(origin),
            "arrival_id": _destination_ids(destination),
            "outbound_date": departure_date,
            "flight_type": "round_trip" if return_date else "one_way",
            "currency": currency,
            "api_key": self._api_key,
        }
        if return_date:
            params["return_date"] = return_date
        if direct_only:
            params["stops"] = "nonstop"

        response = await self._request("GET", self._url, params=params)
        payload = await self._json(response)
        return _parse_google_flights_json(payload, origin, destination, departure_date, return_date,
                                          currency, direct_only)

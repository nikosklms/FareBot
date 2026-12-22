"""Ignav fares API provider: exact searches, and the cheapest price of each day for up to 31 days in one request."""
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

import httpx

from providers.api_base import ApiFlightProvider, calc_day_offset, parse_iso_datetime
from providers.base import FlightOffer
from providers.fast_flights import build_google_flights_url
from utils.date_parser import chunk_dates, generate_date_sequence, spread_dates

IGNAV_BASE_URL = "https://ignav.com/api"
CALENDAR_MAX_DAYS_AHEAD = 329  # counted in UTC; a request that ends later is refused as a whole
RANGE_DAYS_SHOWN = 5  # a tracker alert lists 5 offers


class IgnavProvider(ApiFlightProvider):
    """Flight search provider backed by Ignav `/fares/one-way` and `/fares/cheapest-dates`."""

    days_per_search = 31
    rate_limit_statuses = (503,)  # 429 is the account's monthly spend limit: waiting a minute doesn't help

    def __init__(self, api_key: str, market: str = "GR", base_url: str = IGNAV_BASE_URL,
                 timeout: float = 60.0, concurrency: int = 8, **kwargs: Any) -> None:
        super().__init__(timeout=timeout, concurrency=concurrency, **kwargs)
        self._api_key = api_key
        self._market = market.upper()  # the country whose fares are searched; it also decides the currency
        self._base_url = base_url.rstrip("/")

    async def _post(self, path: str, body: dict[str, Any], direct_only: bool) -> dict[str, Any]:
        body["market"] = self._market
        if direct_only:
            body["max_stops"] = 0
        response = await self._request("POST", f"{self._base_url}/fares/{path}", json=body,
                                       headers={"X-Api-Key": self._api_key})
        return await self._json(response)

    def _error_detail(self, response: httpx.Response) -> str:
        """Ignav's error code, e.g. billing_required once the free requests are used up."""
        try:
            return str(response.json()["error"]["code"])
        except (ValueError, KeyError, TypeError):
            return ""

    async def _search_route(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
    ) -> List[FlightOffer]:
        body = {"origin": origin, "destination": destination, "departure_date": departure_date}
        if return_date:
            body["return_date"] = return_date
        payload = await self._post("round-trip" if return_date else "one-way", body, direct_only)
        return _parse_itineraries(payload, origin, destination, departure_date, return_date, direct_only)

    async def search_days(self, origin: str, destination: str, dates: list[str], currency: str = "EUR",
                          direct_only: bool = False) -> List[FlightOffer]:
        orig, dest = origin.upper(), destination.upper()
        latest = (datetime.now(timezone.utc).date() + timedelta(days=CALENDAR_MAX_DAYS_AHEAD)).isoformat()
        first, last = dates[0], min(dates[-1], latest)
        if first > last:
            return []  # beyond what airlines sell

        async def fetch() -> List[FlightOffer]:
            payload = await self._post("cheapest-dates", {
                "origin": orig, "destination": dest, "departure_date_range": {"start": first, "end": last},
            }, direct_only)
            return self._in_currency(_parse_calendar(payload, orig, dest, direct_only), currency)

        key = (type(self).__name__, "days", orig, dest, first, last, currency, direct_only)
        return await self.cache.get_or_fetch(key, fetch)

    async def search_flights_range(
        self,
        origin: str,
        destination: str,
        start_date: str,
        end_date: str,
        currency: str = "EUR",
        direct_only: bool = False,
    ) -> List[FlightOffer]:
        """The flights of the cheapest days, found from the daily prices instead of searching every day."""
        months = chunk_dates(generate_date_sequence(start_date, end_date), self.days_per_search)
        prices: List[FlightOffer] = []
        for dates in spread_dates(months, self.max_searches_per_run):
            prices += await self.search_days(origin, destination, dates, currency, direct_only)
        cheapest = sorted(prices, key=lambda o: o.price)[:RANGE_DAYS_SHOWN]
        return await self._search_dates(origin, destination, sorted(o.departure_date for o in cheapest),
                                        currency, direct_only)


def _price(item: dict[str, Any]) -> tuple[Optional[float], str]:
    """(amount, currency), with None when the day or flight has no usable price."""
    price = item.get("price") or {}
    try:
        amount = float(price.get("amount"))
    except (TypeError, ValueError):
        return None, ""
    return (amount if amount > 0 else None), str(price.get("currency") or "")


def _parse_calendar(payload: dict[str, Any], origin: str, destination: str, direct_only: bool) -> List[FlightOffer]:
    offers = []
    for day in payload.get("dates") or []:
        amount, currency = _price(day)
        departure_date, _ = parse_iso_datetime(day.get("departure_date"))
        if amount is None or departure_date is None:
            continue
        offers.append(FlightOffer(origin=origin, destination=destination, departure_date=departure_date,
                                  price=amount, currency=currency, is_direct=direct_only, price_only=True))
    return offers


def _parse_itineraries(
    payload: dict[str, Any],
    default_origin: str,
    default_destination: str,
    departure_date: str,
    return_date: Optional[str],
    direct_only: bool,
) -> List[FlightOffer]:
    offers: List[FlightOffer] = []
    for item in payload.get("itineraries") or []:
        price, currency = _price(item)
        segments = (item.get("outbound") or {}).get("segments") or []
        if price is None or not segments:
            continue
        first, last = segments[0], segments[-1]
        orig = first.get("departure_airport") or default_origin
        dest = last.get("arrival_airport") or default_destination
        dep_date, dep_time = parse_iso_datetime(first.get("departure_time_local"))
        arr_date, arr_time = parse_iso_datetime(last.get("arrival_time_local"))
        names = [s.get("marketing_carrier_name") or s.get("marketing_carrier_code") for s in segments]
        code, number = first.get("marketing_carrier_code"), first.get("flight_number")
        offers.append(FlightOffer(
            origin=orig,
            destination=dest,
            departure_date=departure_date,
            return_date=return_date,
            price=price,
            currency=currency,
            airline=", ".join(dict.fromkeys(n for n in names if n)) or None,
            flight_number=f"{code}{number}" if code and number else None,
            booking_url=build_google_flights_url(orig, dest, departure_date, direct_only=direct_only),
            is_direct=len(segments) == 1,
            departure_time=dep_time,
            arrival_time=arr_time,
            day_offset=calc_day_offset(dep_date, arr_date),
        ))
    return offers

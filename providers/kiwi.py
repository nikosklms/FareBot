"""Kiwi Tequila Flight Search API v2 provider."""
from datetime import date
from typing import Any, List, Optional

from providers.api_base import ApiFlightProvider, calc_day_offset, parse_iso_datetime
from providers.base import FlightOffer
from providers.fast_flights import build_google_flights_url
from utils.date_parser import generate_date_sequence

KIWI_BASE_URL = "https://api.tequila.kiwi.com"


def _to_kiwi_date(iso_date: str) -> str:
    return date.fromisoformat(iso_date).strftime("%d/%m/%Y")


class KiwiProvider(ApiFlightProvider):
    """Flight search provider backed by Kiwi Tequila `/v2/search`."""

    def __init__(self, api_key: str, base_url: str = KIWI_BASE_URL, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    async def _query(
        self,
        origin: str,
        destination: str,
        start_date: str,
        end_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
        limit: int,
    ) -> List[FlightOffer]:
        params: dict[str, Any] = {
            "fly_from": origin,
            "fly_to": destination,
            "date_from": _to_kiwi_date(start_date),
            "date_to": _to_kiwi_date(end_date),
            "adults": 1,
            "curr": currency,
            "limit": limit,
            "sort": "price",
        }
        if return_date:
            kiwi_ret = _to_kiwi_date(return_date)
            params["return_from"] = kiwi_ret
            params["return_to"] = kiwi_ret
        if direct_only:
            params["max_stopovers"] = 0

        response = await self._request(
            "GET",
            f"{self._base_url}/v2/search",
            params=params,
            headers={"apikey": self._api_key},
        )
        payload = await self._json(response)
        offers = _parse_kiwi_offers(payload, origin, destination, start_date, return_date, currency, direct_only)
        offers = [o for o in offers if o.is_direct or not direct_only]
        offers.sort(key=lambda o: o.price)
        return offers

    async def _search_route(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
    ) -> List[FlightOffer]:
        return await self._query(origin, destination, departure_date, departure_date, return_date,
                                 currency, direct_only, limit=30)

    async def search_flights_range(
        self,
        origin: str,
        destination: str,
        start_date: str,
        end_date: str,
        currency: str = "EUR",
        direct_only: bool = False,
    ) -> List[FlightOffer]:
        if not generate_date_sequence(start_date, end_date):
            return []
        orig = origin.upper()
        dest = destination.upper()
        key = (type(self).__name__, "range", orig, dest, start_date, end_date, currency, direct_only)
        return await self.cache.get_or_fetch(
            key,
            lambda: self._query(orig, dest, start_date, end_date, None, currency, direct_only, limit=100),
        )


def _parse_kiwi_offers(
    payload: dict[str, Any],
    default_origin: str,
    default_destination: str,
    default_departure_date: str,
    return_date: Optional[str],
    currency: str,
    direct_only: bool,
) -> List[FlightOffer]:
    offers: List[FlightOffer] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        try:
            price = float(item.get("price"))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        route = [r for r in (item.get("route") or []) if isinstance(r, dict)]
        outbound = [r for r in route if r.get("return", 0) == 0] or route
        if not outbound:
            continue
        first_leg, last_leg = outbound[0], outbound[-1]
        orig = first_leg.get("flyFrom") or item.get("flyFrom") or default_origin
        dest = last_leg.get("flyTo") or item.get("flyTo") or default_destination
        dep_date, dep_time = parse_iso_datetime(first_leg.get("local_departure") or item.get("local_departure"))
        arr_date, arr_time = parse_iso_datetime(last_leg.get("local_arrival") or item.get("local_arrival"))
        departure_date = dep_date or default_departure_date
        airlines: list[str] = []
        for leg in outbound:
            code = leg.get("airline")
            if isinstance(code, str) and code and code not in airlines:
                airlines.append(code)
        first_code = first_leg.get("airline") or ""
        first_no = first_leg.get("flight_no")
        flight_number = f"{first_code}{first_no}" if first_code and first_no is not None else None
        deep_link = item.get("deep_link")
        booking_url = deep_link if isinstance(deep_link, str) and deep_link else build_google_flights_url(
            orig, dest, departure_date, currency=currency, direct_only=direct_only
        )
        offers.append(FlightOffer(
            origin=orig,
            destination=dest,
            departure_date=departure_date,
            return_date=return_date,
            price=price,
            currency=currency,
            airline=", ".join(airlines) or None,
            flight_number=flight_number,
            booking_url=booking_url,
            is_direct=len(outbound) == 1,
            departure_time=dep_time,
            arrival_time=arr_time,
            day_offset=calc_day_offset(dep_date, arr_date),
        ))
    return offers

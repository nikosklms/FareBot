"""Amadeus Self-Service Flight Offers Search API provider."""
import asyncio
from typing import Any, List, Optional

from providers.api_base import ApiFlightProvider, calc_day_offset, parse_iso_datetime
from providers.base import FlightOffer, FlightSearchError
from providers.fast_flights import build_google_flights_url

AMADEUS_PROD_URL = "https://api.amadeus.com"
AMADEUS_TEST_URL = "https://test.api.amadeus.com"


class AmadeusProvider(ApiFlightProvider):
    """Flight search provider backed by Amadeus `/v2/shopping/flight-offers`."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        env: str = "production",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._client_id = client_id
        self._client_secret = client_secret
        self._base_url = AMADEUS_TEST_URL if env.strip().lower() == "test" else AMADEUS_PROD_URL
        self._token: Optional[str] = None
        self._token_expires_at = float("-inf")
        self._token_lock = asyncio.Lock()

    async def _get_token(self) -> str:
        async with self._token_lock:
            if self._token and self._clock() < self._token_expires_at:
                return self._token
            response = await self._request(
                "POST",
                f"{self._base_url}/v1/security/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            )
            payload = await self._json(response)
            token = payload.get("access_token")
            if not isinstance(token, str) or not token:
                raise FlightSearchError("Amadeus OAuth response missing access_token")
            expires_in = payload.get("expires_in", 1799)
            try:
                ttl = max(0.0, float(expires_in) - 60.0)
            except (TypeError, ValueError):
                ttl = 0.0
            self._token = token
            self._token_expires_at = self._clock() + ttl
            return token

    async def _clear_token(self, failed_token: str) -> None:
        async with self._token_lock:
            if self._token == failed_token:
                self._token = None
                self._token_expires_at = float("-inf")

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
            "originLocationCode": origin,
            "destinationLocationCode": destination,
            "departureDate": departure_date,
            "adults": "1",
            "currencyCode": currency,
            "max": "20",
        }
        if return_date:
            params["returnDate"] = return_date
        if direct_only:
            params["nonStop"] = "true"

        for attempt in range(2):
            token = await self._get_token()
            try:
                response = await self._request(
                    "GET",
                    f"{self._base_url}/v2/shopping/flight-offers",
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                )
                break
            except FlightSearchError as e:
                if attempt == 0 and "HTTP 401" in str(e):
                    await self._clear_token(token)
                    continue
                raise

        payload = await self._json(response)
        return _parse_amadeus_offers(payload, origin, destination, departure_date, return_date, currency, direct_only)


def _parse_amadeus_offers(
    payload: dict[str, Any],
    default_origin: str,
    default_destination: str,
    departure_date: str,
    return_date: Optional[str],
    default_currency: str,
    direct_only: bool,
) -> List[FlightOffer]:
    carriers = (payload.get("dictionaries") or {}).get("carriers") or {}
    offers: List[FlightOffer] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        price_obj = item.get("price") or {}
        raw_price = price_obj.get("grandTotal") or price_obj.get("total")
        try:
            price = float(raw_price)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        itineraries = item.get("itineraries") or []
        if not itineraries or not isinstance(itineraries[0], dict):
            continue
        segments = [s for s in (itineraries[0].get("segments") or []) if isinstance(s, dict)]
        if not segments:
            continue
        first_seg, last_seg = segments[0], segments[-1]
        dep = first_seg.get("departure") or {}
        arr = last_seg.get("arrival") or {}
        orig = dep.get("iataCode") or default_origin
        dest = arr.get("iataCode") or default_destination
        dep_date, dep_time = parse_iso_datetime(dep.get("at"))
        arr_date, arr_time = parse_iso_datetime(arr.get("at"))
        airline_names: list[str] = []
        for seg in segments:
            code = seg.get("carrierCode")
            if isinstance(code, str) and code:
                name = carriers.get(code, code)
                if name not in airline_names:
                    airline_names.append(name)
        first_code = first_seg.get("carrierCode") or ""
        first_num = first_seg.get("number") or ""
        flight_number = f"{first_code}{first_num}" if first_code and first_num else None
        currency = price_obj.get("currency") or default_currency
        offers.append(FlightOffer(
            origin=orig,
            destination=dest,
            departure_date=departure_date,
            return_date=return_date,
            price=price,
            currency=currency,
            airline=", ".join(airline_names) or None,
            flight_number=flight_number,
            booking_url=build_google_flights_url(orig, dest, departure_date, currency=currency,
                                                 direct_only=direct_only),
            is_direct=len(segments) == 1,
            departure_time=dep_time,
            arrival_time=arr_time,
            day_offset=calc_day_offset(dep_date, arr_date),
        ))
    return offers

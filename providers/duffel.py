"""Duffel Air Offer Requests API v2 provider."""
from typing import Any, List, Optional

from providers.api_base import ApiFlightProvider, calc_day_offset, parse_iso_datetime
from providers.base import FlightOffer
from providers.fast_flights import build_google_flights_url

DUFFEL_BASE_URL = "https://api.duffel.com"
# How long Duffel waits for airlines. Its default is 20 s, longer than our own HTTP timeout (15 s).
SUPPLIER_TIMEOUT_MS = 10_000


class DuffelProvider(ApiFlightProvider):
    """Flight search provider backed by Duffel `POST /air/offer_requests`."""

    def __init__(self, api_key: str, base_url: str = DUFFEL_BASE_URL, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    async def _search_route(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
    ) -> List[FlightOffer]:
        slices = [{"origin": origin, "destination": destination, "departure_date": departure_date}]
        if return_date:
            slices.append({"origin": destination, "destination": origin, "departure_date": return_date})
        data_body: dict[str, Any] = {
            "slices": slices,
            "passengers": [{"type": "adult"}],
            "cabin_class": "economy",
        }
        if direct_only:
            data_body["max_connections"] = 0

        response = await self._request(
            "POST",
            f"{self._base_url}/air/offer_requests",
            params={"return_offers": "true", "supplier_timeout": SUPPLIER_TIMEOUT_MS},
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Duffel-Version": "v2",
                "Accept": "application/json",
            },
            json={"data": data_body},
        )
        payload = await self._json(response)
        return _parse_duffel_offers(payload, origin, destination, departure_date, return_date, currency, direct_only)


def _parse_duffel_offers(
    payload: dict[str, Any],
    default_origin: str,
    default_destination: str,
    departure_date: str,
    return_date: Optional[str],
    default_currency: str,
    direct_only: bool,
) -> List[FlightOffer]:
    root = payload.get("data") or {}
    offers: List[FlightOffer] = []
    for item in root.get("offers") or []:
        if not isinstance(item, dict):
            continue
        try:
            price = float(item.get("total_amount"))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        slices = item.get("slices") or []
        if not slices or not isinstance(slices[0], dict):
            continue
        segments = [s for s in (slices[0].get("segments") or []) if isinstance(s, dict)]
        if not segments:
            continue
        first_seg, last_seg = segments[0], segments[-1]
        orig = (first_seg.get("origin") or {}).get("iata_code") or default_origin
        dest = (last_seg.get("destination") or {}).get("iata_code") or default_destination
        dep_date, dep_time = parse_iso_datetime(first_seg.get("departing_at"))
        arr_date, arr_time = parse_iso_datetime(last_seg.get("arriving_at"))
        owner = item.get("owner") or {}
        airline_names: list[str] = []
        for seg in segments:
            carrier = seg.get("marketing_carrier") or {}
            name = carrier.get("name") or owner.get("name") or carrier.get("iata_code")
            if isinstance(name, str) and name and name not in airline_names:
                airline_names.append(name)
        first_carrier = first_seg.get("marketing_carrier") or {}
        first_code = first_carrier.get("iata_code") or ""
        first_num = first_seg.get("marketing_carrier_flight_number") or ""
        flight_number = f"{first_code}{first_num}" if first_code and first_num else None
        currency = item.get("total_currency") or default_currency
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

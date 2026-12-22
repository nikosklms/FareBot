"""Factory for selecting the configured flight search provider."""
import os
from typing import Optional

from providers.api_base import DEFAULT_MAX_SEARCHES
from providers.base import AbstractFlightProvider
from providers.duffel import DuffelProvider
from providers.fast_flights import FastFlightsProvider
from providers.ignav import IgnavProvider
from providers.kiwi import KiwiProvider
from providers.serp import SearchApiProvider, SerpApiProvider

PROVIDER_NAMES = ("google", "ignav", "duffel", "kiwi", "serpapi", "searchapi")
_ALIASES = {"fast_flights": "google", "google_flights": "google"}
_REQUIRED_ENV: dict[str, tuple[str, ...]] = {
    "ignav": ("IGNAV_API_KEY",),
    "duffel": ("DUFFEL_API_KEY",),
    "kiwi": ("KIWI_API_KEY",),
    "serpapi": ("SERPAPI_API_KEY",),
    "searchapi": ("SEARCHAPI_API_KEY",),
}


def normalize_provider_name(name: Optional[str] = None) -> str:
    """Resolve provider name from argument or FLIGHT_PROVIDER env var (default: 'google')."""
    raw = os.getenv("FLIGHT_PROVIDER", "") if name is None else name
    normalized = raw.strip().lower()
    if not normalized:
        return "google"
    return _ALIASES.get(normalized, normalized)


def _max_searches() -> str:
    return os.getenv("API_MAX_SEARCHES", "").strip() or str(DEFAULT_MAX_SEARCHES)


def provider_config_problem(name: Optional[str] = None) -> Optional[str]:
    """Return a human-readable configuration error for the selected provider, or None."""
    provider = normalize_provider_name(name)
    if provider not in PROVIDER_NAMES:
        valid = ", ".join(PROVIDER_NAMES)
        return f"Unknown FLIGHT_PROVIDER '{provider}'. Choose one of: {valid}."
    missing = [var for var in _REQUIRED_ENV.get(provider, ()) if not os.getenv(var, "").strip()]
    if missing:
        return f"FLIGHT_PROVIDER='{provider}' requires: {', '.join(missing)}."
    limit = _max_searches()
    if provider != "google" and not (limit.isascii() and limit.isdecimal() and int(limit) > 0):
        return f"API_MAX_SEARCHES must be a whole number above 0, not '{limit}'."
    return None


def create_provider(name: Optional[str] = None) -> AbstractFlightProvider:
    """Instantiate the configured flight provider (defaults to Google Flights)."""
    provider = normalize_provider_name(name)
    problem = provider_config_problem(provider)
    if problem:
        raise ValueError(problem)

    if provider == "google":
        return FastFlightsProvider()
    limit = int(_max_searches())
    if provider == "ignav":
        return IgnavProvider(api_key=os.environ["IGNAV_API_KEY"].strip(),
                             market=os.getenv("IGNAV_MARKET", "").strip() or "GR", max_searches_per_run=limit)
    if provider == "duffel":
        return DuffelProvider(api_key=os.environ["DUFFEL_API_KEY"].strip(), max_searches_per_run=limit)
    if provider == "kiwi":
        return KiwiProvider(api_key=os.environ["KIWI_API_KEY"].strip(), max_searches_per_run=limit)
    if provider == "serpapi":
        return SerpApiProvider(api_key=os.environ["SERPAPI_API_KEY"].strip(), max_searches_per_run=limit)
    if provider == "searchapi":
        return SearchApiProvider(api_key=os.environ["SEARCHAPI_API_KEY"].strip(), max_searches_per_run=limit)
    raise ValueError(f"Unknown FLIGHT_PROVIDER '{provider}'.")

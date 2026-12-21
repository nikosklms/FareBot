"""Factory for selecting the configured flight search provider."""
import os
from typing import Optional

from providers.amadeus import AmadeusProvider
from providers.base import AbstractFlightProvider
from providers.duffel import DuffelProvider
from providers.fast_flights import FastFlightsProvider
from providers.kiwi import KiwiProvider
from providers.serp import SearchApiProvider, SerpApiProvider

PROVIDER_NAMES = ("google", "amadeus", "duffel", "kiwi", "serpapi", "searchapi")
_ALIASES = {"fast_flights": "google", "google_flights": "google"}
_REQUIRED_ENV: dict[str, tuple[str, ...]] = {
    "amadeus": ("AMADEUS_CLIENT_ID", "AMADEUS_CLIENT_SECRET"),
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


def provider_config_problem(name: Optional[str] = None) -> Optional[str]:
    """Return a human-readable configuration error for the selected provider, or None."""
    provider = normalize_provider_name(name)
    if provider not in PROVIDER_NAMES:
        valid = ", ".join(PROVIDER_NAMES)
        return f"Unknown FLIGHT_PROVIDER '{provider}'. Choose one of: {valid}."
    missing = [var for var in _REQUIRED_ENV.get(provider, ()) if not os.getenv(var, "").strip()]
    if missing:
        return f"FLIGHT_PROVIDER='{provider}' requires: {', '.join(missing)}."
    return None


def create_provider(name: Optional[str] = None) -> AbstractFlightProvider:
    """Instantiate the configured flight provider (defaults to Google Flights)."""
    provider = normalize_provider_name(name)
    problem = provider_config_problem(provider)
    if problem:
        raise ValueError(problem)

    if provider == "google":
        return FastFlightsProvider()
    if provider == "amadeus":
        return AmadeusProvider(
            client_id=os.environ["AMADEUS_CLIENT_ID"].strip(),
            client_secret=os.environ["AMADEUS_CLIENT_SECRET"].strip(),
            env=os.getenv("AMADEUS_ENV", "production"),
        )
    if provider == "duffel":
        return DuffelProvider(api_key=os.environ["DUFFEL_API_KEY"].strip())
    if provider == "kiwi":
        return KiwiProvider(api_key=os.environ["KIWI_API_KEY"].strip())
    if provider == "serpapi":
        return SerpApiProvider(api_key=os.environ["SERPAPI_API_KEY"].strip())
    if provider == "searchapi":
        return SearchApiProvider(api_key=os.environ["SEARCHAPI_API_KEY"].strip())
    raise ValueError(f"Unknown FLIGHT_PROVIDER '{provider}'.")

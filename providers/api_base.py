"""Shared base class and parsing helpers for HTTP/JSON flight-search API providers."""
import asyncio
import logging
import re
import time
from abc import abstractmethod
from collections import deque
from datetime import date
from typing import Awaitable, Callable, List, Optional

import httpx

from providers.base import (
    AbstractFlightProvider,
    FlightOffer,
    FlightSearchError,
    PartialSearchError,
    ProviderStats,
)
from providers.result_cache import ResultCache
from providers.slots import CURRENT_JOB, SlotScheduler
from utils.date_parser import generate_date_sequence

logger = logging.getLogger(__name__)

FIRST_PAUSE_SECONDS = 60
MAX_PAUSE_SECONDS = 15 * 60
MAX_WAIT_SECONDS = 60
RATE_LIMIT_STATUSES = (429, 503)

_ISO_DT_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ](\d{2}:\d{2}))?")


def parse_iso_datetime(value: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Extract (YYYY-MM-DD, HH:MM) from an ISO-like datetime string, or (None, None)."""
    if not isinstance(value, str):
        return None, None
    match = _ISO_DT_RE.match(value.strip())
    if not match:
        return None, None
    return match.group(1), match.group(2)


def calc_day_offset(dep_date: Optional[str], arr_date: Optional[str]) -> int:
    """Whole calendar days from dep_date to arr_date (clamped to >= 0)."""
    if not dep_date or not arr_date:
        return 0
    try:
        d1 = date.fromisoformat(dep_date)
        d2 = date.fromisoformat(arr_date)
        return max(0, (d2 - d1).days)
    except ValueError:
        return 0


def parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    """Parse a numeric Retry-After header value in seconds, or None."""
    if not header_value:
        return None
    try:
        seconds = float(header_value.strip())
        return max(0.0, seconds)
    except ValueError:
        return None


class ApiFlightProvider(AbstractFlightProvider):
    """Base class for authenticated REST flight API providers.

    Provides connection reuse, caching, slot scheduling, rate-limit backoff (honoring
    numeric Retry-After headers), and date-range fan-out. check_health() intentionally
    inherits the no-op default so paid APIs are never charged for daily health checks.
    """

    def __init__(
        self,
        timeout: float = 15.0,
        concurrency: int = 3,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        cache: Optional[ResultCache] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.concurrency = concurrency
        self._timeout = timeout
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self.cache = cache or ResultCache()
        self._clock = clock
        self._sleep = sleep
        self._paused_at = float("-inf")
        self._paused_until = float("-inf")
        self._next_pause = FIRST_PAUSE_SECONDS
        self._requests = 0
        self._rate_limit_pauses = 0
        self._slots: Optional[SlotScheduler] = None
        self._latencies: deque[float] = deque(maxlen=100)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                transport=self._transport,
            )
        return self._client

    def _scheduler(self) -> SlotScheduler:
        if self._slots is None:
            self._slots = SlotScheduler(self.concurrency)
        return self._slots

    def average_latency(self) -> float:
        if not self._latencies:
            return 0.5
        return sum(self._latencies) / len(self._latencies)

    def stats(self) -> ProviderStats:
        cache = self.cache
        return ProviderStats(
            searches=cache.hits + cache.shared + cache.misses,
            from_cache=cache.hits,
            shared=cache.shared,
            google_requests=self._requests,
            rate_limit_pauses=self._rate_limit_pauses,
            paused_for=max(0.0, self._paused_until - self._clock()),
            average_latency=self.average_latency() if self._latencies else 0.0,
        )

    def seconds_left(self, upcoming: int = 0) -> Optional[float]:
        job = CURRENT_JOB.get()
        if job is None:
            return None
        rate = self.concurrency / self.average_latency()
        return self._scheduler().finish_in(job, rate, upcoming)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _wait_out_pause(self) -> bool:
        remaining = self._paused_until - self._clock()
        if remaining <= 0:
            return True
        if remaining > MAX_WAIT_SECONDS:
            return False
        await self._sleep(remaining)
        return True

    def _pause_after_block(self, reason: str, started: float, retry_after: Optional[float] = None) -> None:
        if started <= self._paused_at:
            return
        now = self._clock()
        delay = retry_after if retry_after is not None else self._next_pause
        delay = min(max(delay, 0.0), MAX_PAUSE_SECONDS)
        self._paused_at = now
        self._paused_until = now + delay
        self._rate_limit_pauses += 1
        logger.warning("[RATE_LIMIT] %s: %s. Pausing requests for %.0fs", type(self).__name__, reason, delay)
        self._next_pause = min(self._next_pause * 2, MAX_PAUSE_SECONDS)

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Perform an HTTP request with slot scheduling, latency tracking, and 429/503 backoff."""
        async with self._scheduler().slot():
            for _ in range(2):
                if not await self._wait_out_pause():
                    raise FlightSearchError(f"{type(self).__name__} is paused after rate limiting")
                t0 = time.perf_counter()
                started = self._clock()
                self._requests += 1
                try:
                    response = await self._http().request(method, url, **kwargs)
                except httpx.HTTPError as e:
                    raise FlightSearchError(f"{type(self).__name__} network error: {e}") from e
                self._latencies.append(time.perf_counter() - t0)
                if response.status_code in RATE_LIMIT_STATUSES:
                    retry_after = parse_retry_after(response.headers.get("retry-after"))
                    self._pause_after_block(f"HTTP {response.status_code}", started, retry_after=retry_after)
                    continue
                if started > self._paused_at:
                    self._next_pause = FIRST_PAUSE_SECONDS
                if response.status_code >= 400:
                    raise FlightSearchError(f"{type(self).__name__} HTTP {response.status_code}")
                return response
        raise FlightSearchError(f"{type(self).__name__} still rate-limited after pause")

    async def _json(self, response: httpx.Response) -> dict:
        try:
            payload = response.json()
        except ValueError as e:
            raise FlightSearchError(f"{type(self).__name__} returned invalid JSON: {e}") from e
        if not isinstance(payload, dict):
            raise FlightSearchError(f"{type(self).__name__} returned unexpected JSON root")
        return payload

    @abstractmethod
    async def _search_route(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str],
        currency: str,
        direct_only: bool,
    ) -> List[FlightOffer]:
        """Fetch raw offers for a single route/date without caching."""

    async def search_flights(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        return_date: Optional[str] = None,
        currency: str = "EUR",
        direct_only: bool = False,
    ) -> List[FlightOffer]:
        orig = origin.upper()
        dest = destination.upper()
        key = (type(self).__name__, orig, dest, departure_date, return_date, currency, direct_only)

        async def fetch() -> List[FlightOffer]:
            raw = await self._search_route(orig, dest, departure_date, return_date, currency, direct_only)
            offers = [o for o in raw if o.is_direct or not direct_only]
            offers.sort(key=lambda o: o.price)
            return offers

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
        dates = generate_date_sequence(start_date, end_date)
        if not dates:
            return []
        results = await asyncio.gather(*(
            self.search_flights(
                origin=origin,
                destination=destination,
                departure_date=d,
                currency=currency,
                direct_only=direct_only,
            )
            for d in dates
        ), return_exceptions=True)
        failures = [r for r in results if isinstance(r, FlightSearchError)]
        if len(failures) == len(dates):
            raise FlightSearchError(f"Couldn't search {origin} -> {destination} on any day from {start_date}")
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, FlightSearchError):
                raise result
        offers = [offer for batch in results if isinstance(batch, list) for offer in batch]
        offers.sort(key=lambda o: o.price)
        if failures:
            raise PartialSearchError(offers, len(failures), len(dates))
        return offers

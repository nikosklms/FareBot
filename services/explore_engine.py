import asyncio
import logging
import time
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Optional

from providers.base import AbstractFlightProvider, FlightSearchError
from services.airports_data import MULTI_AIRPORT_CITIES, get_airport_country, get_region_airports
from services.progress import Progress
from utils.date_parser import chunk_dates, generate_date_sequence, spread_dates

logger = logging.getLogger(__name__)

MAX_PER_COUNTRY = 2

# (queries done, total queries, estimated seconds left, airports, days)
ProgressCallback = Callable[[int, int, float, int, int], Awaitable[None]]


@dataclass
class Deal:
    """destination is the region airport that was searched; arrival is where the flight lands,
    which can be a nearby airport of the same city (see MULTI_AIRPORT_CITIES)."""
    origin: str
    destination: str
    destination_name: str
    country: str
    departure_date: str
    price: float
    airline: str
    is_direct: bool
    baseline_price: Optional[float]
    discount_pct: float
    arrival: Optional[str] = None
    price_only: bool = False  # airline and stops aren't known (see FlightOffer); confirm_deals() finds them


@dataclass
class DealSearch:
    """Every candidate deal, plus how many of the queries couldn't be run."""
    deals: list[Deal]
    failed_queries: int
    total_queries: int
    window: list[str] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)  # the days of the window searched: not all, if searches per run are limited

    @property
    def all_failed(self) -> bool:
        return self.total_queries > 0 and self.failed_queries == self.total_queries


# Deals of every search that worked, by airport and the days it covered.
KnownDeals = dict[tuple[str, tuple[str, ...]], list[Deal]]


@dataclass
class DealSection:
    """One ranked list of deals; sort_mode is 'discount' or 'price'."""
    sort_mode: str
    deals: list[Deal]


def baseline_price(typical_min: Optional[float], typical_max: Optional[float]) -> Optional[float]:
    """Google's typical price: the middle of its range, or whichever end is known."""
    if typical_min and typical_max:
        return (typical_min + typical_max) / 2.0
    return typical_min or typical_max or None


def calculate_discount_score(
    current_price: float,
    baseline_min: Optional[float] = None,
    baseline_max: Optional[float] = None,
) -> float:
    """Percent below Google's typical price (positive = cheaper than usual)."""
    baseline = baseline_price(baseline_min, baseline_max)
    if not baseline:
        return 0.0
    return round((baseline - current_price) / baseline * 100.0, 1)


def _skip_destination(origin: str, origin_country: Optional[str], airport: dict, region: str) -> bool:
    if airport["code"] == origin:
        return True
    if region == "islands" or not origin_country:
        return False
    origin_c = origin_country.lower()
    dest_c = airport.get("country", "").lower()
    return origin_c == dest_c or (origin_c == "greece" and dest_c == "cyprus")


async def find_deals(
    provider: AbstractFlightProvider,
    origin: str,
    region: str,
    start_date: str,
    end_date: Optional[str] = None,
    max_budget: Optional[float] = None,
    on_progress: Optional[ProgressCallback] = None,
    direct_only: bool = False,
    known: Optional[KnownDeals] = None,
) -> DealSearch:
    """Query every airport in a region for every date in the window.

    Searches already in `known` aren't repeated, and the ones that work are added to it, so passing
    the same dict again (with the same settings) runs only the searches that failed.
    """
    known = {} if known is None else known
    origin = origin.upper()
    region = region.lower().strip()
    origin_country = get_airport_country(origin)
    airports = [a for a in get_region_airports(region) if not _skip_destination(origin, origin_country, a, region)]
    # A search for IST already covers SAW, so a separate SAW search would repeat the same flights.
    covered = {code for a in airports for code in MULTI_AIRPORT_CITIES.get(a["code"], [])[1:]}
    airports = [a for a in airports if a["code"] not in covered]
    if not airports:
        logger.warning("[EXPLORE] No airports to query for region '%s'", region)
        return DealSearch([], 0, 0)

    window = generate_date_sequence(start_date, end_date) if end_date else [start_date]
    limit = provider.max_searches_per_run
    chunks = chunk_dates(window, provider.days_per_search)  # the days each search covers, usually one
    if limit:
        chunks = spread_dates(chunks, limit // len(airports))
    dates = [day for chunk in chunks for day in chunk]
    total = len(airports) * len(chunks)
    missing = [(a, c) for a in airports for c in chunks if (a["code"], tuple(c)) not in known]
    logger.info("[EXPLORE] %s -> %s: %d airports x %d days = %d queries, %d already done",
                origin, region, len(airports), len(dates), total, total - len(missing))

    t_start = time.perf_counter()

    async def report(done: int, total_queries: int, seconds_left: float) -> None:
        if on_progress:
            await on_progress(done, total_queries, seconds_left, len(airports), len(dates))

    progress = Progress(len(missing), report, provider.average_latency() / provider.concurrency,
                        estimate=provider.seconds_left)
    await progress.start()

    errors: list[Exception] = []

    async def fetch(code: str, days: list[str]) -> Optional[list]:
        try:
            return await provider.search_days(origin, code, days, direct_only=direct_only)
        except FlightSearchError as e:
            errors.append(e)  # expected while we're blocked: summed up in one line below, not thousands of tracebacks
            logger.debug("[EXPLORE] Query failed: %s -> %s on %s: %s", origin, code, days[0], e)
            return None
        except Exception as e:
            errors.append(e)
            logger.warning("[EXPLORE] Query failed: %s -> %s on %s", origin, code, days[0], exc_info=True)
            return None

    async def query(airport: dict, days: list[str]) -> None:
        offers = await progress.track(fetch(airport["code"], days))
        if offers is None:
            return
        deals = []
        for offer in offers:
            if max_budget and offer.price > max_budget:
                continue
            deals.append(Deal(
                origin=origin,
                destination=airport["code"],
                destination_name=airport.get("name", airport["code"]),
                country=airport.get("country", ""),
                departure_date=offer.departure_date,
                price=offer.price,
                airline=offer.airline or "Various",
                is_direct=offer.is_direct,
                baseline_price=baseline_price(offer.typical_min, offer.typical_max),
                discount_pct=calculate_discount_score(offer.price, offer.typical_min, offer.typical_max),
                arrival=offer.destination,
                price_only=offer.price_only,
            ))
        known[airport["code"], tuple(days)] = deals

    await asyncio.gather(*(query(a, c) for a, c in missing))
    deals = [deal for a in airports for c in chunks for deal in known.get((a["code"], tuple(c)), [])]
    logger.info("[EXPLORE] %s -> %s finished in %.1fs: %d candidate deals, %d of %d queries failed",
                origin, region, time.perf_counter() - t_start, len(deals), len(errors), total)
    if errors:
        logger.warning("[EXPLORE] %s -> %s: %d searches failed, the first with: %s",
                       origin, region, len(errors), errors[0])
    return DealSearch(deals, len(errors), total, window=window, dates=dates)


def _one_per_destination(deals: list[Deal], limit: int, cap_per_country: bool) -> list[Deal]:
    seen: set[str] = set()
    per_country: dict[str, int] = {}
    picked = []
    for deal in deals:
        if deal.destination in seen:
            continue
        if cap_per_country and deal.country and per_country.get(deal.country, 0) >= MAX_PER_COUNTRY:
            continue
        seen.add(deal.destination)
        per_country[deal.country] = per_country.get(deal.country, 0) + 1
        picked.append(deal)
        if len(picked) == limit:
            break
    return picked


def _by(sort_mode: str) -> Callable[[Deal], tuple]:
    return (lambda d: (d.price,)) if sort_mode == "price" else (lambda d: (-d.discount_pct, d.price))


def rank_deals(deals: list[Deal], sort_mode: str, limit: int, region: str) -> list[DealSection]:
    """Best deal per destination, at most two per country (except Greek islands)."""
    cap_per_country = region.lower() != "islands"
    modes = ["discount", "price"] if sort_mode == "both" else [sort_mode]
    sections = []
    for mode in modes:
        picked = _one_per_destination(sorted(deals, key=_by(mode)), limit, cap_per_country)
        if picked:
            sections.append(DealSection(mode, picked))
    return sections


async def confirm_deals(provider: AbstractFlightProvider, sections: list[DealSection],
                        max_budget: Optional[float] = None, direct_only: bool = False) -> list[DealSection]:
    """Look up the flight behind each price_only deal about to be shown: its airline, stops and exact price.

    A deal is dropped when no flight is on sale or it's over budget after all. When the lookup itself
    fails, the deal stays as it is and is shown without those details.
    """
    async def confirm(deal: Deal) -> Optional[Deal]:
        try:
            offers = await provider.search_flights(deal.origin, deal.destination, deal.departure_date,
                                                   direct_only=direct_only)
        except FlightSearchError as e:
            logger.warning("[EXPLORE] Couldn't look up %s -> %s on %s: %s",
                           deal.origin, deal.destination, deal.departure_date, e)
            return deal
        if not offers or (max_budget and offers[0].price > max_budget):
            return None
        best = offers[0]
        return replace(deal, price=best.price, airline=best.airline or "Various", is_direct=best.is_direct,
                       baseline_price=baseline_price(best.typical_min, best.typical_max),
                       discount_pct=calculate_discount_score(best.price, best.typical_min, best.typical_max),
                       arrival=best.destination, price_only=False)

    # The same deal can be in both sections: look it up once.
    unconfirmed = {(d.destination, d.departure_date): d for s in sections for d in s.deals if d.price_only}
    if not unconfirmed:
        return sections
    confirmed = dict(zip(unconfirmed, await asyncio.gather(*(confirm(d) for d in unconfirmed.values())), strict=True))
    result = []
    for section in sections:
        deals = [confirmed.get((d.destination, d.departure_date), d) for d in section.deals]
        deals = sorted((d for d in deals if d is not None), key=_by(section.sort_mode))
        if deals:
            result.append(DealSection(section.sort_mode, deals))
    return result

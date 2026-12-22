"""HTML message rendering. Every line is self-contained so messages can be split on newlines."""
import math
from datetime import date, timedelta
from html import escape
from itertools import groupby
from typing import Optional

from database.models import ACTIVE, PAUSED, Digest, Tracker
from providers.base import FlightOffer
from providers.fast_flights import build_google_flights_url
from services.airports_data import airport_name, region_display_name
from services.explore_engine import Deal, DealSearch, DealSection, baseline_price
from utils.date_parser import describe_window, now_local, today_local

MAX_MESSAGE_LENGTH = 4000
MAX_GAPS_NAMED = 3
NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
STATUS_ICONS = {ACTIVE: "🟢", PAUSED: "⏸️"}
SECTION_TITLES = {
    "discount": "💥 <b>BIGGEST DISCOUNTS</b>",
    "price": "💶 <b>CHEAPEST FLIGHTS</b>",
}


def bold(text: object) -> str:
    return f"<b>{escape(str(text))}</b>"


def link(text: str, url: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{text}</a>'


def eur(amount: float) -> str:
    return f"€{amount:.2f}"


def flight_type_label(direct_only: bool) -> str:
    return "Direct flights only ✈️" if direct_only else "Any flights (direct and with stops) 🔄"


def discount_badge(price: float, baseline: Optional[float], show_discount: bool = True) -> str:
    """'(💥 28% OFF · usually ~€104.00)', relative to Google's typical price."""
    if not baseline:
        return ""
    average = f"usually ~{eur(baseline)}"
    if show_discount:
        pct = round((baseline - price) / baseline * 100)
        if pct > 0:
            return f" (💥 <b>{pct}% OFF</b> · {average})"
        if pct < 0:
            return f" (📈 <b>{-pct}% above usual</b> · {average})"
    return f" ({average})"


def other_airport_note(actual: Optional[str], searched: Optional[str], label: str) -> str:
    """' → London Stansted (STN)' when a flight uses a different airport than the one searched."""
    if not actual or not searched or actual == searched:
        return ""
    name = airport_name(actual)
    return f" {label} {escape(name)} ({actual})" if name else f" {label} {actual}"


def offer_line(offer: FlightOffer, index: int, show_date: bool, direct_only: bool = False,
               searched: Optional[tuple[str, str]] = None) -> str:
    """searched: the (origin, destination) the user asked for, to point out other airports."""
    url = offer.booking_url or build_google_flights_url(offer.origin, offer.destination, offer.departure_date,
                                                       direct_only=direct_only)
    baseline = baseline_price(offer.typical_min, offer.typical_max)
    stops = "Direct ✈️" if offer.is_direct else "1+ Stops 🔄"
    parts = [
        NUMBER_EMOJIS[index] if index < len(NUMBER_EMOJIS) else f"{index + 1}.",
        f" {link(bold(eur(offer.price)), url)}",
        discount_badge(offer.price, baseline),
        f" ({offer.departure_date})" if show_date else "",
        f" — {escape(offer.airline or 'Various')} ({stops})",
    ]
    if searched:
        parts.append(other_airport_note(offer.origin, searched[0], "· from"))
        parts.append(other_airport_note(offer.destination, searched[1], "→"))
    if offer.departure_time and offer.arrival_time:
        next_day = f" (+{offer.day_offset})" if offer.day_offset > 0 else ""
        parts.append(f" | 🕒 {offer.departure_time} ➔ {offer.arrival_time}{next_day}")
    return "".join(parts)


def offers_block(offers: list[FlightOffer], show_date: bool, direct_only: bool = False,
                 searched: Optional[tuple[str, str]] = None) -> str:
    return "\n".join(offer_line(o, i, show_date, direct_only, searched) for i, o in enumerate(offers))


def deal_entry(deal: Deal, index: int, show_discount: bool, direct_only: bool = False) -> str:
    url = build_google_flights_url(deal.origin, deal.arrival or deal.destination, deal.departure_date,
                                   direct_only=direct_only)
    # A price_only deal's airline isn't known, and its stops only when direct flights were asked for.
    stops = "" if deal.price_only and not direct_only else " | 🟢 Direct" if deal.is_direct else " | 🟡 Connecting"
    airline = "" if deal.price_only else f" ({escape(deal.airline)})"
    return (
        f"{index}. <b>{deal.origin} ✈️ {deal.destination}</b> ({escape(deal.destination_name)})"
        f"{other_airport_note(deal.arrival, deal.destination, '→ lands at')}\n"
        f"💶 {link(bold(eur(deal.price)), url)}{discount_badge(deal.price, deal.baseline_price, show_discount)}"
        f"{stops} | 📅 {deal.departure_date}{airline}"
    )


def numbered_deals(sections: list[DealSection]) -> list[tuple[int, Deal]]:
    """Deals across all sections with the running number shown next to each."""
    numbered = []
    for section in sections:
        for deal in section.deals:
            numbered.append((len(numbered) + 1, deal))
    return numbered


def deal_report(title: str, sections: list[DealSection], direct_only: bool = False) -> str:
    lines = [title]
    numbers = iter(numbered_deals(sections))
    for section in sections:
        lines.append("")
        lines.append(SECTION_TITLES[section.sort_mode])
        for _deal in section.deals:
            index, deal = next(numbers)
            lines.append(deal_entry(deal, index, show_discount=section.sort_mode == "discount",
                                    direct_only=direct_only))
            lines.append("")
    return "\n".join(lines).rstrip()


def short_date(iso_date: str) -> str:
    """'2026-10-31' -> '31 Oct'; the year is added when it isn't the current one."""
    day = date.fromisoformat(iso_date)
    return f"{day.day} {day:%b}" + (f" {day.year}" if day.year != today_local().year else "")


def short_window(start: str, end: Optional[str]) -> str:
    return f"{short_date(start)} ➔ {short_date(end)}" if end else short_date(start)


def countdown(seconds: float) -> str:
    """Fixed-format time: 0:07, 12:30, 1:05:00."""
    hours, rest = divmod(max(0, math.ceil(seconds)), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def progress_bar(done: int, total: int, width: int = 10) -> str:
    filled = done * width // total if total else 0
    return "🟩" * filled + "⬜" * (width - filled)


def progress_text(title: str, details: str, done: int, total: int, seconds_left: float) -> str:
    """Short lines that fit a phone screen; only the bar and the times change between updates."""
    finish = (now_local() + timedelta(seconds=seconds_left)).strftime("%H:%M")
    percent = done * 100 // total if total else 0
    return (f"{title}\n📅 {details}\n\n"
            f"{progress_bar(done, total)} {percent}%\n"
            f"⏱️ <b>{countdown(seconds_left)}</b> left · done around <b>{finish}</b>")


def query_scope(airports: int, days: int) -> str:
    if airports > 1 and days > 1:
        return f"{airports} airports × {days} days"
    if airports > 1:
        return f"{airports} airports"
    return f"{days} days" if days > 1 else ""


SEARCH_UNREACHABLE = ("⚠️ I couldn't reach the flight search (it may be limiting requests right now). "
                      "Please try again in a few minutes.")


def failed_searches_note(failed: int, total: int, what: str = "searches") -> str:
    if not failed:
        return ""
    return f"⚠️ {failed} of {total} {what} failed (I may be sending too many requests), so some results may be missing."


def skipped_days_note(window: list[str], searched: list[str]) -> str:
    """When the provider's search limit made us skip days of the window: which ones, or how many if they're scattered."""
    if len(searched) >= len(window):
        return ""
    checked = set(searched)
    gaps = [list(days) for skipped, days in groupby(window, key=lambda day: day not in checked) if skipped]
    if len(gaps) > MAX_GAPS_NAMED:
        return f"ℹ️ To save API searches I checked {len(searched)} of the {len(window)} days, spread evenly."
    names = ", ".join(short_window(gap[0], gap[-1] if len(gap) > 1 else None) for gap in gaps)
    return f"⚠️ To save API searches I skipped {names}. Search those dates separately to see their prices."


def explore_notes(search: DealSearch) -> str:
    notes = (skipped_days_note(search.window, search.dates),
             failed_searches_note(search.failed_queries, search.total_queries))
    return "\n".join(note for note in notes if note)


def split_message(text: str, limit: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split on line boundaries into chunks Telegram accepts."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.split("\n"):
        if current and size + len(line) + 1 > limit:
            chunks.append("\n".join(current).strip("\n"))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current).strip("\n"))
    return [c for c in chunks if c]


def tracker_card(tracker: Tracker) -> str:
    icon = STATUS_ICONS.get(tracker.status, "🔴")
    if tracker.last_price_found:
        last_price = eur(tracker.last_price_found)
    elif tracker.last_checked_at:
        last_price = "no matching flights at the last check"
    else:
        last_price = "not checked yet"
    return "\n".join([
        f"{icon} <b>Tracker #{tracker.id}</b>",
        f"📍 <b>Route</b>: {tracker.origin_code} ✈️ {tracker.destination_code}",
        f"📅 <b>Date</b>: {describe_window(tracker.departure_date, tracker.departure_date_end)}",
        f"⚙️ <b>Flights</b>: {flight_type_label(tracker.direct_only)}",
        f"🎯 <b>Target budget</b>: {eur(tracker.max_budget)}",
        f"🔄 <b>Checks</b>: every {tracker.frequency_hours} hours",
        f"💶 <b>Last price</b>: {last_price}",
        f"📊 <b>Status</b>: {tracker.status}",
    ])


def digest_window_text(digest: Digest) -> str:
    if digest.days_ahead is not None:
        return f"next {digest.days_ahead} days"
    return describe_window(digest.departure_date, digest.departure_date_end)


def budget_text(max_budget: Optional[float]) -> str:
    return eur(max_budget) if max_budget else "Any budget"


def digest_card(digest: Digest) -> str:
    icon = STATUS_ICONS.get(digest.status, "🔴")
    sort_label = {"discount": "biggest discounts", "price": "cheapest", "both": "discounts + cheapest"}
    return "\n".join([
        f"{icon} 🗞️ <b>Weekly Digest #{digest.id}</b>",
        f"📍 <b>Route</b>: {digest.origin_code} ✈️ {region_display_name(digest.region)}",
        f"⏰ <b>Delivery</b>: every {digest.delivery_day} at {digest.delivery_time}",
        f"📅 <b>Departures</b>: {digest_window_text(digest)}",
        f"⚙️ <b>Flights</b>: {flight_type_label(digest.direct_only)}",
        f"🎯 <b>Budget</b>: {budget_text(digest.max_budget)}",
        f"📊 <b>Shows</b>: up to {digest.max_results} deals ({sort_label.get(digest.sort_mode, digest.sort_mode)})",
        f"📊 <b>Status</b>: {digest.status}",
    ])


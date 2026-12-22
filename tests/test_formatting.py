from bot.formatting import (
    countdown, deal_entry, deal_report, digest_card, discount_badge, offer_line, progress_bar, progress_text, query_scope,
    short_date, short_window, split_message, tracker_card,
)
from database.models import Digest, Tracker
from providers.base import FlightOffer
from services.explore_engine import Deal, DealSection


def test_offer_line_html():
    offer = FlightOffer("ATH", "LON", "2027-04-03", price=120.0, airline="Aegean <Air>", is_direct=False,
                        departure_time="23:00", arrival_time="04:15", day_offset=1, typical_min=140.0,
                        typical_max=160.0, booking_url="https://example.com/?a=1&b=2")
    line = offer_line(offer, 0, show_date=True)
    assert line.startswith("1️⃣ ")
    assert '<a href="https://example.com/?a=1&amp;b=2"><b>€120.00</b></a>' in line
    assert "<b>20% OFF</b>" in line
    assert "(2027-04-03)" in line
    assert "Aegean &lt;Air&gt; (1+ Stops 🔄)" in line
    assert "23:00 ➔ 04:15 (+1)" in line


def test_discount_badge_variants():
    assert discount_badge(80, None) == ""
    assert "20% OFF" in discount_badge(80, 100)
    assert "25% above usual" in discount_badge(125, 100)
    assert discount_badge(80, 100, show_discount=False) == " (usually ~€100.00)"


def test_deal_report_numbers_across_sections():
    deal = Deal("ATH", "FCO", "Rome", "Italy", "2027-01-05", 40.0, "ITA", True, 100.0, 60.0)
    report = deal_report("<b>Title</b>", [DealSection("discount", [deal]), DealSection("price", [deal])])
    assert report.startswith("<b>Title</b>")
    assert "BIGGEST DISCOUNTS" in report and "CHEAPEST FLIGHTS" in report
    assert "1. <b>ATH ✈️ FCO</b>" in report and "2. <b>ATH ✈️ FCO</b>" in report
    assert report.count("60% OFF") == 1


def test_split_message_respects_limit_and_keeps_lines_whole():
    lines = [f"line {i} " + "x" * 50 for i in range(100)]
    chunks = split_message("\n".join(lines), limit=500)
    assert len(chunks) > 1
    assert all(len(c) <= 500 for c in chunks)
    assert "\n".join(chunks).split("\n") == lines


def test_countdown_has_fixed_format():
    assert [countdown(s) for s in (0, 6.2, 59, 60, 754, 3600, 3725)] == [
        "0:00", "0:07", "0:59", "1:00", "12:34", "1:00:00", "1:02:05"]


def test_short_dates():
    from datetime import date
    this_year, next_year = date.today().year, date.today().year + 1
    assert short_date(f"{this_year}-10-31") == "31 Oct"
    assert short_date(f"{next_year}-01-28") == f"28 Jan {next_year}"
    assert short_window(f"{this_year}-10-31", f"{this_year}-11-29") == "31 Oct ➔ 29 Nov"


def test_progress_bar_keeps_its_width():
    assert progress_bar(0, 45) == "⬜" * 10
    assert progress_bar(27, 45) == "🟩" * 6 + "⬜" * 4
    assert progress_bar(45, 45) == "🟩" * 10
    assert progress_bar(0, 0) == "⬜" * 10


def test_progress_text_lines_are_short():
    text = progress_text("<b>Deals from ATH to Islands</b>", "31 Oct ➔ 29 Nov · 15 airports × 30 days", 365, 450, 37)
    lines = text.split("\n")
    assert lines[1] == "📅 31 Oct ➔ 29 Nov · 15 airports × 30 days"
    assert lines[3] == "🟩" * 8 + "⬜" * 2 + " 81%"
    assert lines[4].startswith("⏱️ <b>0:37</b> left · done around <b>")
    assert max(len(line) for line in lines[3:]) < 50


def test_query_scope():
    assert query_scope(15, 1) == "15 airports"
    assert query_scope(1, 5) == "5 days"
    assert query_scope(1, 1) == ""


def test_cards():
    tracker = Tracker(7, 1, "SKG", "MJT", "2027-09-03", None, 40.0, 6, True, "PAUSED", last_price_found=107.0)
    card = tracker_card(tracker)
    assert "⏸️ <b>Tracker #7</b>" in card and "€40.00" in card and "€107.00" in card

    digest = Digest(3, 1, "ATH", "latin_america", None, 30, None, None, "both", "Friday", "18:00", 5, "ACTIVE")
    card = digest_card(digest)
    assert "ATH ✈️ Latin America" in card and "every Friday at 18:00" in card
    assert "next 30 days" in card and "Any budget" in card


def test_other_airports_are_named():
    searched = ("ICN", "LAX")
    same = FlightOffer("ICN", "LAX", "2027-01-01", price=499.0, airline="Asiana")
    nearby = FlightOffer("ICN", "ONT", "2027-01-01", price=504.0, airline="United")
    assert "→" not in offer_line(same, 0, show_date=False, searched=searched)
    assert offer_line(nearby, 0, show_date=False, searched=searched).endswith(" → Ontario California (ONT)")
    assert "→" not in offer_line(nearby, 0, show_date=False)  # nothing to compare against

    from_city = FlightOffer("STN", "BCN", "2027-01-01", price=29.0, airline="Ryanair")
    line = offer_line(from_city, 0, show_date=False, searched=("LON", "BCN"))
    assert "· from London Stansted (STN)" in line


def test_deal_landing_elsewhere_is_named_and_linked():
    deal = Deal("ATH", "IST", "Istanbul", "Turkey", "2027-01-05", 40.0, "Pegasus", True, None, 0.0, arrival="SAW")
    entry = deal_entry(deal, 1, show_discount=True)
    assert "<b>ATH ✈️ IST</b>" in entry and "→ lands at" in entry and "(SAW)" in entry
    same = Deal("ATH", "FCO", "Rome", "Italy", "2027-01-05", 40.0, "ITA", True, None, 0.0, arrival="FCO")
    assert "lands at" not in deal_entry(same, 1, show_discount=True)


def test_progress_finish_time_uses_the_bot_timezone(monkeypatch):
    from datetime import datetime, timezone
    import utils.date_parser as dates
    from bot.formatting import progress_text
    monkeypatch.setattr(dates, "_bot_timezone", lambda: timezone.utc)
    monkeypatch.setattr("bot.formatting.now_local", lambda: datetime(2026, 11, 1, 22, 50, tzinfo=timezone.utc))
    assert "done around <b>23:00</b>" in progress_text("t", "d", 0, 10, 600)


def test_deal_report_forwards_direct_only_to_google_flights_links():
    from html import escape
    from providers.fast_flights import build_google_flights_url
    deal = Deal("ATH", "FCO", "Rome", "Italy", "2027-01-05", 40.0, "ITA", True, 100.0, 60.0)
    direct_url = escape(build_google_flights_url("ATH", "FCO", "2027-01-05", direct_only=True), quote=True)
    any_url = escape(build_google_flights_url("ATH", "FCO", "2027-01-05", direct_only=False), quote=True)
    assert direct_url != any_url
    report_direct = deal_report("<b>Title</b>", [DealSection("price", [deal])], direct_only=True)
    report_any = deal_report("<b>Title</b>", [DealSection("price", [deal])], direct_only=False)
    assert direct_url in report_direct and any_url not in report_direct
    assert any_url in report_any and direct_url not in report_any


def test_skipped_days_are_named_unless_they_are_scattered():
    from bot.formatting import short_date, skipped_days_note
    from tests.fakes import future
    window = [future(d) for d in range(1, 11)]
    assert skipped_days_note(window, window) == skipped_days_note([], []) == ""
    assert f"skipped {short_date(future(3))}. " in skipped_days_note(window, window[:2] + window[3:])
    two = skipped_days_note(window, [window[0], window[4], window[9]])
    assert f"{short_date(future(2))} ➔ {short_date(future(4))}, {short_date(future(6))} ➔ {short_date(future(9))}." in two
    assert "5 of the 10 days, spread evenly" in skipped_days_note(window, window[::2])

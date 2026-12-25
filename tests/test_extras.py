"""Tests for the calendar file and the no-show flag (R12) in logic.py. Run with:  python -m pytest tests"""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from logic import flagged, ics_event, no_show_counts  # noqa: E402

LONDON = ZoneInfo("Europe/London")
NOW = datetime(2026, 12, 19, 15, 0, tzinfo=LONDON)


def test_ics_has_the_booking_times_in_utc():
    start = datetime(2027, 6, 5, 10, 30, tzinfo=LONDON)  # summer time, so 09:30 UTC
    text = ics_event(7, start, start + timedelta(minutes=45), "Haircut with Jay")
    assert "DTSTART:20270605T093000Z" in text
    assert "DTEND:20270605T101500Z" in text
    assert "UID:fadecast-7@clearcuts" in text
    assert text.startswith("BEGIN:VCALENDAR") and text.rstrip().endswith("END:VCALENDAR")


def test_ics_escapes_commas():
    text = ics_event(1, NOW, NOW + timedelta(minutes=45), "Haircut, beard; trim")
    assert "SUMMARY:Haircut\\, beard\\; trim" in text


def booking(customer, status, days_ago):
    return {"customer_id": customer, "status": status, "start_time": NOW - timedelta(days=days_ago)}


def test_no_show_counts_only_recent_no_shows():
    rows = [booking("a", "no_show", 5), booking("a", "no_show", 40), booking("a", "no_show", 120),
            booking("a", "finished", 3), booking("b", "no_show", 1), booking(None, "no_show", 1)]
    assert no_show_counts(rows, NOW) == {"a": 2, "b": 1}


def test_flag_at_two_missed():
    assert not flagged(1)
    assert flagged(2)

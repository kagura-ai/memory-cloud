"""Day boundaries of the activity window (#3301)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from services.user_activity_service import ActivityWindow, DayActivity


def _hours(window: ActivityWindow, day: date) -> float:
    at = window.dates.index(day)
    return (window.starts[at + 1] - window.starts[at]) / timedelta(hours=1)


def test_the_last_day_is_today_in_the_zone():
    as_of = datetime(2026, 3, 9, 15, 0)
    assert ActivityWindow.ending_at(as_of, days=7, timezone="UTC").dates[-1] == date(2026, 3, 9)
    tokyo = ActivityWindow.ending_at(as_of, days=7, timezone="Asia/Tokyo")
    assert (tokyo.dates[0], tokyo.dates[-1]) == (date(2026, 3, 4), date(2026, 3, 10))
    assert tokyo.starts[-1] == as_of
    assert tokyo.start == datetime(2026, 3, 3, 15, 0)


@pytest.mark.parametrize(
    ("timezone", "day", "hours"),
    [
        ("America/New_York", date(2026, 3, 8), 23),
        ("America/New_York", date(2026, 11, 1), 25),
        ("Asia/Tokyo", date(2026, 3, 8), 24),
        # The clocks change at midnight: skipped in spring, repeated in autumn.
        ("America/Havana", date(2024, 3, 10), 23),
        ("America/Havana", date(2024, 11, 3), 25),
        ("Asia/Beirut", date(2026, 3, 29), 23),
    ],
)
def test_a_day_has_its_real_length(timezone, day, hours):
    as_of = datetime.combine(day, datetime.min.time()) + timedelta(days=3)
    window = ActivityWindow.ending_at(as_of, days=30, timezone=timezone)
    assert _hours(window, day) == hours
    assert list(window.starts) == sorted(set(window.starts))


@pytest.mark.parametrize(
    ("counts", "active"),
    [
        ({}, False),
        ({"web_requests": 9, "memories_ingested": 9}, False),
        ({"mcp_calls": 1}, True),
        ({"memories_added": 1}, True),
        ({"turns_added": 1}, True),
    ],
)
def test_what_makes_a_day_active(counts, active):
    assert DayActivity(date=date(2026, 3, 1), **counts).active is active

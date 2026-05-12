"""Unit tests for the shared date helpers in `_dates.py`.

Cheap forward-cover so future refactors of the helpers don't silently
shift behavior — the three sites that use them (`home_screen.py`,
`assignments.py`, `tasks.py`) all expect specific output shapes.
"""
from __future__ import annotations

from datetime import datetime

from student_planner._dates import fmt, iso, now_iso, overdue_marker


def test_iso_round_trip() -> None:
    """`iso` produces a string that `datetime.fromisoformat` can read back."""
    dt = datetime(2026, 4, 30, 14, 30, 45)
    assert iso(dt) == "2026-04-30T14:30:45"
    assert datetime.fromisoformat(iso(dt)) == dt


def test_now_iso_format_shape() -> None:
    """now_iso returns a string in `YYYY-MM-DDTHH:MM:SS` shape."""
    s = now_iso()
    parsed = datetime.fromisoformat(s)
    assert parsed.year >= 2026
    # No fractional seconds — that's the contract that lets `due_date <
    # now_iso()` SQL string comparisons stay sortable.
    assert "." not in s


def test_fmt_renders_datetime_short_form() -> None:
    assert fmt("2026-04-30T14:30:45") == "2026-04-30 14:30"
    assert fmt("2026-04-30T00:00:00") == "2026-04-30 00:00"


def test_fmt_falls_back_on_unparseable_input() -> None:
    """Defensive: if a stored due_date is somehow malformed, return the
    raw string rather than crashing the listing."""
    assert fmt("not-a-date") == "not-a-date"
    assert fmt("") == ""


def test_overdue_marker_past_returns_marker() -> None:
    assert overdue_marker("2024-01-01T00:00:00", "2026-04-30T00:00:00") == "  !OVERDUE!"


def test_overdue_marker_future_returns_empty() -> None:
    assert overdue_marker("2027-01-01T00:00:00", "2026-04-30T00:00:00") == ""


def test_overdue_marker_equal_returns_empty() -> None:
    """Exactly-now is not overdue. Strict less-than per implementation."""
    same = "2026-04-30T12:00:00"
    assert overdue_marker(same, same) == ""

"""Shared date helpers for due-date rendering and overdue detection.

Three exports, all used across `home_screen.py`, `assignments.py`, and
`tasks.py` — they used to live as private duplicates in each module.
None of these are public API; they're "internal but shared" — call from
within `student_planner` only.

  - `now_iso()` — wall-clock now formatted as ISO seconds. Used by
    in-flight views to compare `due_date < now_iso` for overdue
    detection.
  - `iso(dt)` — same format applied to a passed-in datetime. Used by
    home_screen's bucket-boundary computation.
  - `fmt(iso_str)` — render an ISO string as `"YYYY-MM-DD HH:MM"`.
    Falls back to the raw input on parse failure (defensive — DB rows
    really shouldn't carry malformed timestamps but we don't want a
    list view to crash on one bad row).
  - `overdue_marker(due_iso, now_iso)` — returns the standard
    `"  !OVERDUE!"` suffix when a row is overdue, else empty string.
    Caller is responsible for any status-based gating (e.g.,
    `view_all_tasks` skips the marker for Done rows).
"""
from __future__ import annotations

from datetime import datetime


_OVERDUE_MARKER = "  !OVERDUE!"


def now_iso() -> str:
    """Wall-clock now as ISO seconds. Use for `due_date < now_iso()` checks."""
    return datetime.now().isoformat(timespec="seconds")


def iso(dt: datetime) -> str:
    """ISO seconds for a passed-in datetime."""
    return dt.isoformat(timespec="seconds")


def fmt(iso_str: str) -> str:
    """Render an ISO timestamp as `YYYY-MM-DD HH:MM`. Falls back to the
    raw input if it can't be parsed."""
    try:
        return datetime.fromisoformat(iso_str).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_str


def overdue_marker(due_iso: str, now_iso_str: str) -> str:
    """Return the standard overdue suffix when `due_iso` is in the past,
    else empty string. Caller is responsible for any status-based gating
    (e.g., excluding Done rows from the marker even if they're past-due)."""
    return _OVERDUE_MARKER if due_iso < now_iso_str else ""

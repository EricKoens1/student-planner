"""Tests for the launch-view home screen: overdue + 1/2/3/7-day buckets."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from student_planner import db, home_screen

from tests.conftest import insert_class_with_catalog


FIXED_NOW = datetime(2024, 10, 15, 12, 0, 0)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('Test','T',?)",
        (scale_id,),
    ).lastrowid
    insert_class_with_catalog(
        c, school_id=school_id, code="CSC 101", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    yield c
    c.close()


def _add_assignment(
    conn: sqlite3.Connection,
    name: str,
    due_offset_hours: float,
    status: str = "Not Started",
) -> None:
    due = (FIXED_NOW + timedelta(hours=due_offset_hours)).isoformat(timespec="seconds")
    class_id = conn.execute("SELECT id FROM classes LIMIT 1").fetchone()["id"]
    conn.execute(
        """
        INSERT INTO assignments (class_id, name, status, due_date, points_possible)
        VALUES (?, ?, ?, ?, 10)
        """,
        (class_id, name, status, due),
    )
    conn.commit()


def test_empty_state_shows_nothing_due(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    home_screen.render(conn, now=FIXED_NOW)
    assert "Nothing due in the next 7 days" in capsys.readouterr().out


def test_overdue_shown_with_header(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_assignment(conn, "Old Quiz", -24)
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Overdue" in out
    assert "Old Quiz" in out


def test_done_assignments_never_shown(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_assignment(conn, "Wrapped Overdue", -24, status="Done")
    _add_assignment(conn, "Wrapped Upcoming", 12, status="Done")
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Wrapped Overdue" not in out
    assert "Wrapped Upcoming" not in out
    assert "Nothing due" in out


def test_buckets_partition_upcoming(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Per the 2026-04-29 calendar-day refactor, FIXED_NOW = Oct 15 noon:
      12h →  Oct 16 00:00 → Due Tomorrow
      36h →  Oct 17 00:00 → Due in 2 days
      60h →  Oct 18 00:00 → Due in 3–7 days
      5d  →  Oct 20 12:00 → Due in 3–7 days
      10d →  Oct 25 12:00 → outside the 7-day calendar window (Oct 22 last)
    """
    _add_assignment(conn, "Soon", 12)
    _add_assignment(conn, "Tomorrow+", 36)
    _add_assignment(conn, "Two-Half", 60)
    _add_assignment(conn, "Next Week", 24 * 5)
    _add_assignment(conn, "Way Out", 24 * 10)
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Soon" in out
    assert "Tomorrow+" in out
    assert "Two-Half" in out
    assert "Next Week" in out
    assert "Way Out" not in out


def test_calendar_day_buckets(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Per the 2026-04-29 calendar-day refactor: an item due tomorrow at
    noon (24h from FIXED_NOW=Oct 15 noon → Oct 16 noon) lands in 'Due
    Tomorrow', not 'Due Today'. An item due later today at 6pm (6h out
    → Oct 15 18:00) lands in 'Due Today'."""
    _add_assignment(conn, "Tonight", 6)     # Oct 15 18:00 → Due Today
    _add_assignment(conn, "Boundary", 24)   # Oct 16 12:00 → Due Tomorrow
    _add_assignment(conn, "DayAfter", 48)   # Oct 17 12:00 → Due in 2 days
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    idx_today = out.find("Due Today")
    idx_tomorrow = out.find("Due Tomorrow")
    idx_two = out.find("Due in 2 days")
    idx_tonight = out.find("Tonight")
    idx_boundary = out.find("Boundary")
    idx_dayafter = out.find("DayAfter")
    # All three labels and items present.
    assert idx_today >= 0
    assert idx_tomorrow >= 0
    assert idx_two >= 0
    # Each item lands in its expected bucket (after the bucket header,
    # before the next bucket header).
    assert idx_today < idx_tonight < idx_tomorrow
    assert idx_tomorrow < idx_boundary < idx_two
    assert idx_two < idx_dayafter


def test_midnight_boundary_lands_in_next_day(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """An item due exactly at midnight (start of next calendar day) lands
    in that next day's bucket — upper bound is exclusive in
    `_fetch_bucket_range`."""
    # FIXED_NOW = Oct 15 12:00. 12 hours out = Oct 16 00:00 = midnight Oct 16
    # = start of "Due Tomorrow".
    _add_assignment(conn, "Midnight", 12)
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    idx_today = out.find("Due Today")
    idx_tomorrow = out.find("Due Tomorrow")
    idx_midnight = out.find("Midnight")
    assert idx_tomorrow >= 0
    # Lands AFTER 'Due Tomorrow' header, not under 'Due Today'.
    assert idx_midnight > idx_tomorrow
    # If 'Due Today' fired (it shouldn't — nothing in that bucket), it'd
    # be before 'Due Tomorrow'. Verify 'Due Today' didn't fire at all.
    assert idx_today == -1


# --- view_all_upcoming -------------------------------------------------------

def test_view_all_upcoming_empty_state(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    home_screen.view_all_upcoming(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Nothing in flight" in out


def test_view_all_upcoming_unions_assignments_and_tasks(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both kinds appear, ordered by due_date, with proper [code] / [task] markers."""
    _add_assignment(conn, "Quiz", 24)  # 1 day out
    # Add a task 12 hours out (earlier than the quiz). Per ADR-028 task enum
    # is now `Not Started | In Progress | Done`.
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'FAFSA', 'In Progress', ?)",
        ((FIXED_NOW + timedelta(hours=12)).isoformat(timespec="seconds"),),
    )
    conn.commit()
    home_screen.view_all_upcoming(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Quiz" in out
    assert "FAFSA" in out
    # The task is general (no class) → [task] marker.
    assert "[task]" in out
    # FAFSA (12h) comes before Quiz (24h).
    assert out.find("FAFSA") < out.find("Quiz")


def test_view_all_upcoming_excludes_done(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_assignment(conn, "Wrapped", 24, status="Done")
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Wrapped Task', 'Done', ?)",
        ((FIXED_NOW + timedelta(hours=24)).isoformat(timespec="seconds"),),
    )
    conn.commit()
    home_screen.view_all_upcoming(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Wrapped" not in out
    assert "Wrapped Task" not in out
    assert "Nothing in flight" in out


def test_view_all_upcoming_overdue_marker(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_assignment(conn, "Past Due", -24)  # 1 day ago
    home_screen.view_all_upcoming(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Past Due" in out
    assert "OVERDUE" in out


# --- ADR-026: Submitted hidden from upcoming/overdue views -------------------

def test_submitted_assignments_hidden_from_overdue(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """A past-due Submitted assignment must not appear in the home-screen
    overdue list — once handed in, it's out of the user's hands."""
    _add_assignment(conn, "Mailed Off", -24, status="Submitted")
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Mailed Off" not in out


def test_submitted_assignments_hidden_from_due_soon_buckets(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_assignment(conn, "Already In", 12, status="Submitted")
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Already In" not in out


def test_submitted_hidden_from_view_all_upcoming(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Submitted assignments must not appear in View All Upcoming. (Tasks side
    is moot under ADR-028 — tasks no longer have a Submitted state.)"""
    _add_assignment(conn, "Submitted Quiz", 24, status="Submitted")
    home_screen.view_all_upcoming(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Submitted Quiz" not in out
    assert "Nothing in flight" in out


def test_in_flight_counts_still_include_submitted(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Submitted is hidden from due-date views but the In-flight Assignments
    row still surfaces it — that's where the user sees the awaiting-grade pulse."""
    _add_assignment(conn, "Sub A", 24, status="Submitted")
    _add_assignment(conn, "Sub B", 48, status="Submitted")
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Submitted: 2" in out
    # No tasks in flight → only the Assignments row renders, no header.
    assert "Assignments —" in out
    assert "Tasks —" not in out
    assert "In flight:" not in out


# --- ADR-028: per-domain In-flight rows + suppression -----------------------

def test_in_flight_block_suppressed_when_both_empty(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Greenfield state — no in-flight assignments or tasks → no In-flight block."""
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "In flight:" not in out
    assert "Assignments —" not in out
    assert "Tasks —" not in out


def test_in_flight_assignments_only_renders_one_line(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Assignments in flight, no tasks → Assignments row alone, no `In flight:` header."""
    _add_assignment(conn, "HW", 24, status="In Progress")
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Assignments — Not Started: 0 | In Progress: 1 | Drafted: 0 | Submitted: 0" in out
    assert "Tasks —" not in out
    assert "In flight:" not in out


def test_in_flight_tasks_only_renders_one_line(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tasks in flight, no assignments → Tasks row alone, no `In flight:` header."""
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'FAFSA', 'In Progress', ?)",
        ((FIXED_NOW + timedelta(hours=24)).isoformat(timespec="seconds"),),
    )
    conn.commit()
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    # `Tasks` label padded to width of `Assignments` (11) so the em-dash
    # aligns across rows when both render. Single-row case still pays the
    # padding cost — it's a small price for cross-row consistency.
    assert "Tasks       — Not Started: 0 | In Progress: 1" in out
    assert "Assignments —" not in out
    assert "In flight:" not in out


def test_in_flight_both_renders_header_and_two_indented_rows(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both domains in flight → `In flight:` header followed by both rows indented.
    Labels and count columns are aligned for table-like readability."""
    _add_assignment(conn, "HW", 24, status="Not Started")
    _add_assignment(conn, "Quiz", 48, status="Drafted")
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'FAFSA', 'In Progress', ?)",
        ((FIXED_NOW + timedelta(hours=24)).isoformat(timespec="seconds"),),
    )
    conn.commit()
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "In flight:" in out
    # All counts in this scenario are single-digit (max digits = 1) so the
    # number-column width is 1 → no extra padding on counts. Label padding
    # on `Tasks` brings the em-dashes into vertical alignment.
    assert "Assignments — Not Started: 1 | In Progress: 0 | Drafted: 1 | Submitted: 0" in out
    assert "Tasks       — Not Started: 0 | In Progress: 1" in out
    # Header comes before both rows; assignments above tasks.
    assert out.find("In flight:") < out.find("Assignments —")
    assert out.find("Assignments —") < out.find("Tasks       —")


def test_in_flight_counts_right_justified_when_two_digit_present(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """When any count crosses into 2 digits, every count is right-justified to
    width 2 so the pipes line up across columns and rows. Mirrors Eric's real
    home-screen state (11 Not Started assignments + 5 Not Started tasks)."""
    # 11 Not-Started assignments + 1 In-Progress + 1 Submitted (Submitted is in
    # flight per ADR-026's In-flight-counts rule).
    for i in range(11):
        _add_assignment(conn, f"NS-{i}", 24, status="Not Started")
    _add_assignment(conn, "Working", 24, status="In Progress")
    _add_assignment(conn, "Sent", 24, status="Submitted")
    # 5 Not-Started tasks.
    for i in range(5):
        conn.execute(
            "INSERT INTO tasks (class_id, name, status, due_date) "
            "VALUES (NULL, ?, 'Not Started', ?)",
            (f"task-{i}", (FIXED_NOW + timedelta(hours=24)).isoformat(timespec="seconds")),
        )
    conn.commit()
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    # n_w = 2 (because 11 has two digits). Single-digit counts get a leading space.
    assert "Assignments — Not Started: 11 | In Progress:  1 | Drafted:  0 | Submitted:  1" in out
    assert "Tasks       — Not Started:  5 | In Progress:  0" in out

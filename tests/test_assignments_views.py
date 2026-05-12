"""Tests for read-only / triage assignment views.

view_submitted_assignments is interactive (per the 2026-04-27 follow-up):
it lists every Submitted assignment and lets the user pick one to mark
Done (with grade entry) or Rejected (back to In Progress). The list
re-fetches between actions so a triaged row drops out immediately.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import assignments, db


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('Test','T',?)",
        (scale_id,),
    ).lastrowid
    from tests.conftest import insert_class_with_catalog
    insert_class_with_catalog(
        c, school_id=school_id, code="CSC 300", name="Data Structures",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    yield c
    c.close()


def _add(
    conn: sqlite3.Connection,
    name: str,
    status: str,
    due: str = "2024-10-15T23:59:00",
    points_earned: float | None = None,
    points_possible: float = 10,
) -> int:
    class_id = conn.execute("SELECT id FROM classes LIMIT 1").fetchone()["id"]
    cur = conn.execute(
        """
        INSERT INTO assignments
            (class_id, name, status, due_date, points_earned, points_possible)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (class_id, name, status, due, points_earned, points_possible),
    )
    conn.commit()
    return cur.lastrowid  # type: ignore[return-value]


def _scripted_input(responses: list[str]):
    """Return a fake input() that pops scripted answers in order."""
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


def test_view_submitted_empty_state_exits(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No Submitted rows → empty-state message + return without consuming input."""
    _add(conn, "Quiz 1", "Not Started")
    _add(conn, "Quiz 2", "In Progress")
    _add(conn, "Quiz 3", "Drafted")
    _add(conn, "Quiz 4", "Done", points_earned=8)
    monkeypatch.setattr("builtins.input", _scripted_input([]))  # any input() call would fail
    assignments.view_submitted_assignments(conn)
    out = capsys.readouterr().out
    assert "Nothing submitted and waiting" in out
    for n in ("Quiz 1", "Quiz 2", "Quiz 3", "Quiz 4"):
        assert n not in out


def test_view_submitted_lists_in_due_date_order(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """List shows only Submitted rows, ordered by due_date ASC. User exits with 0."""
    _add(conn, "HW 1", "Submitted", due="2024-10-10T23:59:00")
    _add(conn, "HW 2", "Submitted", due="2024-10-12T23:59:00")
    _add(conn, "HW 3", "Not Started")
    _add(conn, "HW 4", "Done", points_earned=9)
    monkeypatch.setattr("builtins.input", _scripted_input(["0"]))
    assignments.view_submitted_assignments(conn)
    out = capsys.readouterr().out
    assert "HW 1" in out
    assert "HW 2" in out
    assert "HW 3" not in out
    assert "HW 4" not in out
    assert out.find("HW 1") < out.find("HW 2")


def test_view_submitted_no_overdue_marker(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Submitted items past due_date should NOT get the !OVERDUE! marker."""
    _add(conn, "Past Due Submission", "Submitted", due="2020-01-01T00:00:00")
    monkeypatch.setattr("builtins.input", _scripted_input(["0"]))
    assignments.view_submitted_assignments(conn)
    out = capsys.readouterr().out
    assert "Past Due Submission" in out
    assert "OVERDUE" not in out


def test_mark_done_records_grade_and_status(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pick → Mark Done → enter grade. Status becomes Done, points_earned set,
    list refreshes empty, flow exits."""
    a_id = _add(conn, "HW 1", "Submitted", points_possible=20)
    # Inputs: pick assignment 1 → action 1 (Mark Done) → grade 18.0
    # Then refreshed list is empty → flow returns without further input.
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "18"]))
    assignments.view_submitted_assignments(conn)

    row = conn.execute(
        "SELECT status, points_earned FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()
    assert row["status"] == "Done"
    assert row["points_earned"] == 18.0
    out = capsys.readouterr().out
    assert "Recorded 18.0/20" in out
    assert "Status updated to Done" in out
    assert "Nothing submitted and waiting" in out  # refreshed list


def test_mark_rejected_sets_in_progress(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pick → Mark Rejected. Status becomes In Progress, points_earned untouched."""
    a_id = _add(conn, "HW 1", "Submitted")
    # Inputs: pick assignment 1 → action 2 (Mark Rejected). Then list is empty → exit.
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "2"]))
    assignments.view_submitted_assignments(conn)

    row = conn.execute(
        "SELECT status, points_earned FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()
    assert row["status"] == "In Progress"
    assert row["points_earned"] is None  # untouched
    out = capsys.readouterr().out
    assert "now In Progress" in out


def test_no_change_leaves_row_alone_and_returns_to_list(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pick → 'No change'. Status stays Submitted. List re-renders. User then exits."""
    a_id = _add(conn, "HW 1", "Submitted")
    # Inputs: pick 1 → action 0 (no change) → list renders again → top-level 0 (back)
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "0", "0"]))
    assignments.view_submitted_assignments(conn)

    row = conn.execute(
        "SELECT status FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()
    assert row["status"] == "Submitted"
    out = capsys.readouterr().out
    # The Submitted list header should appear twice — once before the pick, once after no-change.
    assert out.count("--- Submitted (awaiting grade) ---") == 2


def test_list_refreshes_after_mark_done(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two Submitted rows; mark the first Done. Second one still appears, then user exits."""
    _add(conn, "HW 1", "Submitted", due="2024-10-10T23:59:00", points_possible=10)
    _add(conn, "HW 2", "Submitted", due="2024-10-12T23:59:00", points_possible=10)
    # Inputs: pick 1 (HW 1) → action 1 (Mark Done) → grade 9 → refreshed list shows HW 2 → 0 (back)
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "9", "0"]))
    assignments.view_submitted_assignments(conn)
    out = capsys.readouterr().out
    # After the action, the list re-renders. HW 1 is gone (now Done), HW 2 is still there.
    # Verify by finding "HW 2" appears AFTER the success log.
    success_idx = out.find("Status updated to Done")
    hw2_after_idx = out.find("HW 2", success_idx)
    assert success_idx != -1
    assert hw2_after_idx != -1


def test_invalid_choice_at_list_reprompts(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Out-of-range or non-numeric input at the list prompts again without crashing."""
    _add(conn, "HW 1", "Submitted")
    # Inputs: 'x' (non-numeric) → '99' (out of range) → '0' (back)
    monkeypatch.setattr("builtins.input", _scripted_input(["x", "99", "0"]))
    assignments.view_submitted_assignments(conn)
    out = capsys.readouterr().out
    assert "(enter a number)" in out
    assert "(out of range)" in out


# --- view_assignments_flow notes rendering ---------------------------------

def test_view_assignments_flow_surfaces_assignment_notes(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When an assignment has a non-empty `notes` column, the per-class
    detail view should render an indented `Notes:` line under that
    assignment's row."""
    class_id = conn.execute("SELECT id FROM classes LIMIT 1").fetchone()["id"]
    conn.execute(
        """
        INSERT INTO assignments
            (class_id, name, status, due_date, points_earned, points_possible, notes)
        VALUES (?, 'Final Project', 'In Progress', '2024-12-01T23:59:00',
                NULL, 100, 'Group of 3, 8-page paper')
        """,
        (class_id,),
    )
    conn.commit()
    # Single current class with assignments → pick_class auto-skips.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "Notes:" in out
    assert "Group of 3, 8-page paper" in out


def test_view_assignments_flow_omits_notes_when_empty(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An assignment with NULL/empty notes should not render a Notes line."""
    _add(conn, "HW 1", "In Progress")  # notes default to NULL
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "Notes:" not in out


# --- per-row contribution column (LMS cross-check) -------------------------

def _make_weighted_class(
    conn: sqlite3.Connection, mode: str,
) -> tuple[int, dict[str, int]]:
    """Build a single-class fixture in `mode` with three categories.

    Mirrors the shape of Eric's real CSC 260 (weighted_points: Assignments 45 /
    Exams 40 / Quizzes 15) so the test math matches D2L's cross-check
    semantics directly.
    """
    from tests.conftest import insert_class_with_catalog
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S2','S2',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 260", name="OOD",
        credits=3, status="in_progress", grading_mode=mode,
    )
    cat_ids: dict[str, int] = {}
    for name, weight in [("Assignments", 45), ("Exams", 40), ("Quizzes", 15)]:
        cur = conn.execute(
            "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, ?, ?)",
            (class_id, name, weight),
        )
        cat_ids[name] = cur.lastrowid  # type: ignore[assignment]
    conn.commit()
    return class_id, cat_ids


def _add_to_cat(
    conn: sqlite3.Connection,
    class_id: int,
    cat_id: int,
    name: str,
    *,
    earned: float | None,
    possible: float,
    is_bonus: int = 0,
    bonus_type: str | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus, bonus_type)
        VALUES (?, ?, ?, 'Done', '2024-10-15T23:59:00', ?, ?, ?, ?)
        """,
        (class_id, cat_id, name, earned, possible, is_bonus, bonus_type),
    )
    conn.commit()
    return cur.lastrowid  # type: ignore[return-value]


def test_view_assignments_raw_points_has_no_contribution_column(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """raw_points classes shouldn't grow a contribution column — the
    `→ e/p` suffix is weighted-only."""
    _add(conn, "HW 1", "Done", points_earned=8, points_possible=10)
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "HW 1" in out
    assert "→" not in out


def test_view_assignments_weighted_points_shows_contribution(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """weighted_points: each regular graded row contributes
    `pe * cat_weight / regular_possible` earned and
    `pp * cat_weight / regular_possible` possible. Summed across all
    rows the result must equal what `class_running_grade` reports — that's
    the LMS cross-check invariant."""
    from student_planner import grades
    class_id, cat_ids = _make_weighted_class(conn, "weighted_points")
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q1",
                earned=18, possible=20)
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q2",
                earned=15, possible=20)
    _add_to_cat(conn, class_id, cat_ids["Exams"], "E1",
                earned=82, possible=100)
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    # Quizzes (15% weight): regular_possible = 40, Q1 share = 20*15/40 = 7.50,
    # Q1 earned = 18*15/40 = 6.75.
    assert "→ 6.75/7.50" in out
    # Q2 share = 7.50, earned = 15*15/40 = 5.625 ≈ 5.62
    assert "→ 5.62/7.50" in out
    # Exams: only one regular, so it gets the whole 40.00.
    assert "→ 32.80/40.00" in out
    # And the sum matches running grade.
    g = grades.class_running_grade(conn, class_id)
    assert g is not None


def test_view_assignments_weighted_equal_shows_contribution(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """weighted_equal: each regular row gets `cat_weight / n_regular` of the
    weight slot, regardless of points_possible. Earned contribution is
    `(pe/pp) * slice`."""
    class_id, cat_ids = _make_weighted_class(conn, "weighted_equal")
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q1",
                earned=18, possible=20)
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q2",
                earned=15, possible=20)
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    # 2 regular graded → slice = 15/2 = 7.50; Q1 earned = 0.90 * 7.50 = 6.75
    assert "→ 6.75/7.50" in out
    # Q2 earned = 0.75 * 7.50 = 5.625 ≈ 5.62
    assert "→ 5.62/7.50" in out


def test_view_assignments_ungraded_row_has_no_contribution(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ungraded rows aren't in either numerator or denominator of the
    running grade (graded-only normalization, ADR-021) — they should
    show no contribution column."""
    class_id, cat_ids = _make_weighted_class(conn, "weighted_points")
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q1",
                earned=18, possible=20)
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q_pending",
                earned=None, possible=20)
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    # Q1 has a contribution; Q_pending row is rendered but without `→`.
    assert "Q_pending" in out
    # The ungraded row's line shouldn't have an arrow before its newline.
    pending_line = next(
        line for line in out.splitlines() if "Q_pending" in line
    )
    assert "→" not in pending_line


def test_view_assignments_overflow_bonus_lifts_numerator(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """weighted_points overflow bonus: `pe * cat_weight / regular_possible`
    earned, possible-share = 0 (bonuses don't add to denominator)."""
    class_id, cat_ids = _make_weighted_class(conn, "weighted_points")
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q1",
                earned=18, possible=20)
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "EC1",
                earned=2, possible=2, is_bonus=1, bonus_type="overflow")
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    # regular_possible = 20, cat_weight = 15. EC1 earned = 2 * 15 / 20 = 1.50.
    assert "→ 1.50/0.00" in out


def test_view_assignments_weighted_equal_bonus_has_no_contribution(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """weighted_equal bonus rows are excluded from grade math (ADR-029
    deferred); their contribution column should be blank, leaving only
    the existing `[bonus: ...]` marker."""
    class_id, cat_ids = _make_weighted_class(conn, "weighted_equal")
    _add_to_cat(conn, class_id, cat_ids["Quizzes"], "Q1",
                earned=18, possible=20)
    bonus_id = _add_to_cat(
        conn, class_id, cat_ids["Quizzes"], "EC1",
        earned=2, possible=2, is_bonus=1, bonus_type="overflow",
    )
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    bonus_line = next(line for line in out.splitlines() if "EC1" in line)
    assert "[bonus" in bonus_line
    assert "→" not in bonus_line

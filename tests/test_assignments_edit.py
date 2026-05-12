"""Tests for mark_status_flow and edit_assignment_flow.

Both are interactive — driven via a monkeypatched `input` that pulls scripted
responses from a queue, mirroring how a real user would type them.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import assignments, db


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int]]:
    """Connection seeded with one school, one class, one ungraded assignment."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('Test','T',?)",
        (scale_id,),
    ).lastrowid
    from tests.conftest import insert_class_with_catalog
    class_id = insert_class_with_catalog(
        c, school_id=school_id, code="CSC 300", name="Data Structures",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    a_id = c.execute(
        """
        INSERT INTO assignments
            (class_id, name, status, due_date, points_earned, points_possible, notes)
        VALUES (?, 'HW 1', 'Not Started', '2024-10-15T23:59:00', NULL, 10, 'first hw')
        """,
        (class_id,),
    ).lastrowid
    c.commit()
    yield c, a_id
    c.close()


def _scripted_input(responses: list[str]):
    """Return a fake input() that pops scripted answers in order."""
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


def test_mark_status_updates_status(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, a_id = ctx
    # mark_status_flow prompts: pick assignment (1), pick new status (2 = In Progress)
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "2"]))
    assignments.mark_status_flow(conn)

    row = conn.execute(
        "SELECT status FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()
    assert row["status"] == "In Progress"


def test_mark_status_no_outstanding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No non-Done assignments → flow exits without prompting."""
    c = db.connect(tmp_path / "empty.db")
    db.initialize(c)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([]),  # any input() call would fail the assertion
    )
    assignments.mark_status_flow(c)
    c.close()


def test_edit_grade_only_keeps_other_fields(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Headline use case: enter just a grade, keep everything else."""
    conn, a_id = ctx
    # Prompts in order:
    #   pick assignment              -> "1"
    #   New name                     -> "" (keep)
    #   New due date                 -> "" (keep)
    #   New points possible          -> "" (keep)
    #   New points earned            -> "9"
    #   Change status? [y/N]         -> "" (default no)
    #   Change bonus flag? [y/N]     -> "" (default no, ADR-029)
    #   New notes                    -> "" (keep)
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "", "", "", "9", "", "", ""])
    )
    assignments.edit_assignment_flow(conn)

    row = conn.execute(
        """
        SELECT name, due_date, points_earned, points_possible, status, notes
        FROM assignments WHERE id = ?
        """,
        (a_id,),
    ).fetchone()
    assert row["points_earned"] == 9.0
    assert row["points_possible"] == 10.0
    assert row["name"] == "HW 1"
    assert row["status"] == "Not Started"
    assert row["due_date"] == "2024-10-15T23:59:00"
    assert row["notes"] == "first hw"


def test_edit_clear_grade_with_dash(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """'-' on points-earned clears the grade back to ungraded."""
    conn, a_id = ctx
    conn.execute(
        "UPDATE assignments SET points_earned = 8 WHERE id = ?", (a_id,)
    )
    conn.commit()

    # Inputs: pick, keep name, keep due, keep pp, "-" pe, keep status, keep bonus, keep notes.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "", "", "", "-", "", "", ""])
    )
    assignments.edit_assignment_flow(conn)

    pe = conn.execute(
        "SELECT points_earned FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()["points_earned"]
    assert pe is None


def test_edit_change_status(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, a_id = ctx
    # Keep all fields except status. After "y" to change-status, pick option 5 (Done).
    # Then "" to keep bonus flag, "" to keep notes.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "", "", "", "", "y", "5", "", ""]),
    )
    assignments.edit_assignment_flow(conn)

    status = conn.execute(
        "SELECT status FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()["status"]
    assert status == "Done"


def test_edit_clear_notes_with_dash(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, a_id = ctx
    # Inputs: pick, keep name, keep due, keep pp, keep pe, keep status, keep bonus, "-" clears notes.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "", "", "", "", "", "", "-"])
    )
    assignments.edit_assignment_flow(conn)

    notes = conn.execute(
        "SELECT notes FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()["notes"]
    assert notes is None


def test_edit_change_due_date(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bare-date input gets defaulted to 23:59:00."""
    conn, a_id = ctx
    # Inputs: pick, keep name, due "2026-12-01", keep pp, keep pe, keep status, keep bonus, keep notes.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "", "2026-12-01", "", "", "", "", ""]),
    )
    assignments.edit_assignment_flow(conn)

    due = conn.execute(
        "SELECT due_date FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()["due_date"]
    assert due == "2026-12-01T23:59:00"


def _set_finished_ungraded(conn: sqlite3.Connection, a_id: int) -> None:
    conn.execute(
        "UPDATE assignments SET status = 'Done', points_earned = NULL WHERE id = ?",
        (a_id,),
    )
    conn.commit()


def test_add_grade_records_score(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, a_id = ctx
    _set_finished_ungraded(conn, a_id)

    # Picker shows only this one assignment → "1"; then points earned → "9"
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "9"]))
    assignments.add_grade_flow(conn)

    pe = conn.execute(
        "SELECT points_earned FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()["points_earned"]
    assert pe == 9.0


def test_add_grade_empty_state_when_nothing_pending(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default fixture has Not Started / ungraded — does NOT qualify (must be Done)."""
    conn, _ = ctx
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.add_grade_flow(conn)  # should return without prompting


def test_add_grade_excludes_already_graded(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Done + already has a grade → not in worklist."""
    conn, a_id = ctx
    conn.execute(
        "UPDATE assignments SET status = 'Done', points_earned = 8 WHERE id = ?",
        (a_id,),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.add_grade_flow(conn)


def test_add_grade_excludes_non_finished(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ungraded but not Done (e.g., In Progress) → not in worklist."""
    conn, a_id = ctx
    conn.execute(
        "UPDATE assignments SET status = 'In Progress', points_earned = NULL WHERE id = ?",
        (a_id,),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.add_grade_flow(conn)


def test_delete_assignment_removes_row(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, a_id = ctx
    # Single class → class picker auto-skips. Pick assignment 1, confirm "y".
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "y"]))
    assignments.delete_assignment_flow(conn)
    assert conn.execute("SELECT COUNT(*) FROM assignments WHERE id = ?", (a_id,)).fetchone()[0] == 0


def test_delete_assignment_cancel_keeps_row(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, a_id = ctx
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "n"]))
    assignments.delete_assignment_flow(conn)
    assert conn.execute("SELECT COUNT(*) FROM assignments WHERE id = ?", (a_id,)).fetchone()[0] == 1


# --- view_assignments_flow ---------------------------------------------------

def test_view_assignments_raw_mode(
    ctx: tuple[sqlite3.Connection, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Raw-points class shows a flat list with each assignment + total at the end."""
    conn, _ = ctx
    # Single class → picker auto-skip.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "[CSC 300] Data Structures" in out
    assert "raw_points" in out
    assert "HW 1" in out
    assert "[ungraded]" in out  # the seeded assignment is ungraded
    # No total since nothing's graded yet.
    assert "Nothing graded" in out


def test_view_assignments_raw_mode_with_grades_shows_total(
    ctx: tuple[sqlite3.Connection, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn, a_id = ctx
    conn.execute(
        "UPDATE assignments SET points_earned = 8 WHERE id = ?", (a_id,)
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "[graded]" in out
    assert "8/10" in out
    assert "Total graded:" in out
    assert "80.0%" in out


def test_view_assignments_weighted_groups_by_category_and_flags_orphans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Weighted class: per-category sections + an orphans section when present."""
    conn = db.connect(tmp_path / "wt.db")
    db.initialize(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    from tests.conftest import insert_class_with_catalog
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="Math",
        credits=3, status="in_progress", grading_mode="weighted_equal",
    )
    quizzes_cat = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Quizzes', 30)",
        (class_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Final', 20)",
        (class_id,),
    )
    # In-category graded
    conn.execute(
        """
        INSERT INTO assignments (class_id, category_id, name, status, due_date, points_earned, points_possible)
        VALUES (?, ?, 'Q1', 'Done', '2024-09-15T23:59:00', 10, 10)
        """,
        (class_id, quizzes_cat),
    )
    # Orphan (the bug Eric is debugging)
    conn.execute(
        """
        INSERT INTO assignments (class_id, category_id, name, status, due_date, points_earned, points_possible)
        VALUES (?, NULL, 'Forgot to categorize', 'Done', '2024-09-20T23:59:00', 5, 5)
        """,
        (class_id,),
    )
    conn.commit()

    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out

    # Class header
    assert "[MATH 120]" in out
    assert "weighted_equal" in out
    # Category sections
    assert "Category: Quizzes (30%)" in out
    assert "Category: Final (20%)" in out
    # Per-category math line for Quizzes (only one with grades)
    assert "Cat avg: 100.00%" in out
    # Orphan section flagged in warning
    assert "Orphan assignments" in out
    assert "Forgot to categorize" in out
    # Final running grade line
    assert "Running grade:" in out


def test_view_assignments_weighted_no_categories_treats_all_as_orphans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Weighted class without categories defined → flag as orphan, show all."""
    conn = db.connect(tmp_path / "wt2.db")
    db.initialize(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    from tests.conftest import insert_class_with_catalog
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="X 100", name="X",
        credits=3, status="in_progress", grading_mode="weighted_points",
    )
    conn.execute(
        """
        INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible)
        VALUES (?, 'A1', 'Done', '2024-09-15T23:59:00', 8, 10)
        """,
        (class_id,),
    )
    conn.commit()

    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "No categories defined" in out
    assert "All assignments (orphan)" in out
    assert "A1" in out


def test_view_assignments_refuses_when_no_current_with_assignments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Per 2026-04-29: View Assignments scopes to current classes that have
    at least one assignment. Past classes don't qualify even if they have
    assignments; current classes with no assignments don't either."""
    from tests.conftest import insert_class_with_catalog
    conn = db.connect(tmp_path / "empty.db")
    db.initialize(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    # Past class with assignments — should NOT qualify.
    past_id = insert_class_with_catalog(
        conn, school_id=school_id, code="OLD 999", name="Past",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A",
    )
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
        "VALUES (?, 'HW', 'Done', '2024-10-15T23:59:00', 10)",
        (past_id,),
    )
    # Current class WITHOUT assignments — should also NOT qualify.
    insert_class_with_catalog(
        conn, school_id=school_id, code="EMPTY 100", name="Empty",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    assert "No current classes with assignments" in out

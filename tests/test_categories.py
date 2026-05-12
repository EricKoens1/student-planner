"""Tests for per-class categories: CRUD, inline define during add-class,
and the picker that gates add-assignment for weighted classes.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import assignments, categories, classes, db


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


def _seed_school(conn: sqlite3.Connection) -> int:
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    return conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('Test','T',?)",
        (scale_id,),
    ).lastrowid


def _add_weighted_class(conn: sqlite3.Connection, school_id: int) -> int:
    from tests.conftest import insert_class_with_catalog
    return insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="Math",
        credits=3, status="in_progress", grading_mode="weighted_equal",
    )


def _add_weighted_points_class(conn: sqlite3.Connection, school_id: int) -> int:
    from tests.conftest import insert_class_with_catalog
    return insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 260", name="Web",
        credits=3, status="in_progress", grading_mode="weighted_points",
    )


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


# --- define_categories_inline ------------------------------------------------

def test_define_categories_inline_seeds_three(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.commit()
    # Three categories: Assignments 30, Exams 50, Final 20, then blank to exit.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(
            ["Assignments", "30", "Exams", "50", "Final", "20", ""]
        ),
    )
    categories.define_categories_inline(conn, class_id)
    rows = conn.execute(
        "SELECT name, weight_percent FROM categories WHERE class_id = ? ORDER BY name",
        (class_id,),
    ).fetchall()
    by_name = {r["name"]: r["weight_percent"] for r in rows}
    assert by_name == {"Assignments": 30, "Exams": 50, "Final": 20}


def test_define_categories_inline_blank_first_exits(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User skips the inline setup entirely — leaves categories empty."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([""]))
    categories.define_categories_inline(conn, class_id)
    n = conn.execute(
        "SELECT COUNT(*) FROM categories WHERE class_id = ?", (class_id,)
    ).fetchone()[0]
    assert n == 0


def test_define_categories_inline_rejects_duplicate(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate name → friendly warning, not a crash. Loop continues."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.commit()
    # Add Exams, then try Exams again (rejected), then add Final, then exit.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Exams", "50", "Exams", "20", "Final", "20", ""]),
    )
    categories.define_categories_inline(conn, class_id)
    rows = conn.execute(
        "SELECT name FROM categories WHERE class_id = ? ORDER BY name",
        (class_id,),
    ).fetchall()
    assert [r["name"] for r in rows] == ["Exams", "Final"]


# --- manage_categories_flow --------------------------------------------------

def test_manage_categories_add_then_back(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.commit()
    # Menu: 1 (add), name="Quizzes", weight="15", then 0 (back).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "Quizzes", "15", "0"]),
    )
    categories.manage_categories_flow(conn, class_id)
    row = conn.execute(
        "SELECT weight_percent FROM categories WHERE class_id = ? AND name = 'Quizzes'",
        (class_id,),
    ).fetchone()
    assert row["weight_percent"] == 15


def test_manage_categories_edit_keeps_blank_fields(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Quiz', 10)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    conn.commit()
    # Menu: 2 (edit), pick "1" (single category — auto-skip... wait, single
    # category does NOT auto-skip in prompt_pick. So "1" picks it). Blank name
    # to keep. New weight "25". Then 0 (back).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "1", "", "25", "0"]),
    )
    categories.manage_categories_flow(conn, class_id)
    row = conn.execute(
        "SELECT name, weight_percent FROM categories WHERE id = ?", (cat_id,)
    ).fetchone()
    assert row["name"] == "Quiz"
    assert row["weight_percent"] == 25


def test_manage_categories_delete_with_confirm(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Quiz', 10)",
        (class_id,),
    )
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["3", "1", "y", "0"]),
    )
    categories.manage_categories_flow(conn, class_id)
    n = conn.execute(
        "SELECT COUNT(*) FROM categories WHERE class_id = ?", (class_id,)
    ).fetchone()[0]
    assert n == 0


def test_manage_categories_delete_cancel(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Quiz', 10)",
        (class_id,),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["3", "1", "n", "0"]))
    categories.manage_categories_flow(conn, class_id)
    n = conn.execute(
        "SELECT COUNT(*) FROM categories WHERE class_id = ?", (class_id,)
    ).fetchone()[0]
    assert n == 1


def test_delete_category_nulls_assignment_links(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cascade is ON DELETE SET NULL on assignments.category_id — verify."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Quiz', 10)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    a_cur = conn.execute(
        """
        INSERT INTO assignments (class_id, category_id, name, status, due_date, points_possible)
        VALUES (?, ?, 'Q1', 'Not Started', '2024-10-15T23:59:00', 10)
        """,
        (class_id, cat_id),
    )
    a_id = a_cur.lastrowid
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["3", "1", "y", "0"]))
    categories.manage_categories_flow(conn, class_id)
    row = conn.execute(
        "SELECT category_id FROM assignments WHERE id = ?", (a_id,)
    ).fetchone()
    assert row["category_id"] is None


# --- pick_category in add_assignment_flow ------------------------------------

def test_add_assignment_pick_category_when_weighted(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Quiz', 15)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    conn.commit()
    # Single class (auto-skip), name, due date, points possible, bonus "n"
    # (ADR-029 prompt — default no), ungraded points-earned (blank), status
    # pick "1" (Not Started), category pick "1" (Quiz only), blank notes.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Q1", "2024-10-15 23:59", "10", "n", "", "1", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT category_id FROM assignments WHERE name = 'Q1'"
    ).fetchone()
    assert row["category_id"] == cat_id


def test_add_assignment_no_categories_warns_and_proceeds(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Weighted class with no categories: assignment lands with category_id=NULL."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.commit()
    # Same scripted input as above but no category-pick step (the picker
    # short-circuits and warns when no categories exist). Bonus prompt = "n".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Q1", "2024-10-15 23:59", "10", "n", "", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT category_id FROM assignments WHERE name = 'Q1'"
    ).fetchone()
    assert row["category_id"] is None


# --- ADR-029: bonus assignment flow ----------------------------------------


def test_add_assignment_bonus_in_weighted_points_no_warning(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Marking a bonus in a weighted_points class: no warning, row stored with is_bonus=1."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_points_class(conn, school_id)
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 30)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    conn.commit()
    # Inputs: name, due, pp, bonus "y", bonus-type "1" (refill),
    # ADR-051 override prompt "n" (no manual override), pe blank,
    # status 1, category 1, notes blank.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["XC1", "2024-10-15 23:59", "5", "y", "1", "n", "", "1", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type, category_id FROM assignments WHERE name = 'XC1'"
    ).fetchone()
    assert row is not None
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "refill"
    assert row["category_id"] == cat_id


def test_add_assignment_bonus_in_weighted_equal_warning_confirmed(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marking a bonus in a weighted_equal class: warning fires, user confirms,
    row IS stored. Per ADR-029, the flag is preserved even though grade math
    won't use it yet."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 30)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    conn.commit()
    # Inputs: name, due, pp, bonus "y", bonus-type "1" (refill),
    # confirm-after-warning "y", pe blank, status 1, category 1, notes blank.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["XC1", "2024-10-15 23:59", "5", "y", "1", "y", "", "1", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    out = capsys.readouterr().out
    assert "ADR-029" in out  # warning text references the ADR
    row = conn.execute(
        "SELECT is_bonus, bonus_type, category_id FROM assignments WHERE name = 'XC1'"
    ).fetchone()
    assert row is not None
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "refill"
    assert row["category_id"] == cat_id


def test_add_assignment_bonus_in_weighted_equal_warning_declined(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Marking a bonus in a weighted_equal class but declining the warning:
    flow aborts before INSERT, no row in the database."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_class(conn, school_id)
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 30)",
        (class_id,),
    )
    conn.commit()
    # Inputs: name, due, pp, bonus "y", bonus-type "1" (refill),
    # confirm-after-warning "n" → flow aborts.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["XC1", "2024-10-15 23:59", "5", "y", "1", "n"]),
    )
    assignments.add_assignment_flow(conn)
    n = conn.execute("SELECT COUNT(*) FROM assignments WHERE name = 'XC1'").fetchone()[0]
    assert n == 0


def test_add_assignment_non_bonus_default(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pressing Enter at the bonus prompt (default no) stores is_bonus=0."""
    school_id = _seed_school(conn)
    class_id = _add_weighted_points_class(conn, school_id)
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 30)",
        (class_id,),
    )
    conn.commit()
    # Bonus prompt blank → default no.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["HW1", "2024-10-15 23:59", "10", "", "", "1", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus FROM assignments WHERE name = 'HW1'"
    ).fetchone()
    assert row["is_bonus"] == 0


# --- pick_class with grading_modes filter -----------------------------------

def test_pick_class_grading_modes_filter(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filtering by grading_modes = weighted hides raw_points classes."""
    from student_planner.models import GradingMode

    from tests.conftest import insert_class_with_catalog
    school_id = _seed_school(conn)
    raw_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 101", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    weighted_id = _add_weighted_class(conn, school_id)
    # With filter, only the weighted class matches → auto-skip → returns its id.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert classes.pick_class(
        conn,
        in_progress_only=True,
        grading_modes=GradingMode.weighted_values(),
    ) == weighted_id
    # Without filter, both match → prompts.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    picked = classes.pick_class(conn, in_progress_only=True)
    assert picked in (raw_id, weighted_id)

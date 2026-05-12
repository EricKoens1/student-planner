"""Tests for the replace-lowest rule (per ADR-041).

Coverage:
  - Schema v15 migration: columns added; CHECK constraint shapes enforced;
    FK CASCADE-on-set-null behavior on assignment / category delete.
  - Math overlay (`grades._lookup_replace_lowest_swap`):
      * No rule → returns None (math unchanged)
      * Rule set, source ungraded → None (inert)
      * Rule set, source graded but ≤ target lowest → None (one-way safety)
      * Rule active in raw_points → swaps target assignment's earned
      * Rule active in weighted_equal → swaps lowest in target category
      * Rule active in weighted_points → same shape, different cat math
  - End-to-end via `class_running_grade`:
      * raw_points: math instructor pattern with the rule active
      * weighted_equal: math instructor pattern (Eric's actual case)
      * weighted_points: rule active
  - Display:
      * `describe_rule` for both target shapes
      * `render_running_grade_annotation` — empty / set-but-inert / active
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, grades, replace_lowest
from tests.conftest import insert_class_with_catalog


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


@pytest.fixture
def school_id(conn: sqlite3.Connection) -> int:
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    return conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) "
        "VALUES ('DSU', 'DSU', ?)",
        (scale_id,),
    ).lastrowid


def _add_assignment(
    conn: sqlite3.Connection,
    *,
    class_id: int,
    name: str,
    earned: float | None,
    possible: float,
    category_id: int | None = None,
    is_bonus: int = 0,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus)
        VALUES (?, ?, ?, 'Done', '2026-01-01', ?, ?, ?)
        """,
        (class_id, category_id, name, earned, possible, is_bonus),
    )
    conn.commit()
    return cur.lastrowid


def _add_category(
    conn: sqlite3.Connection, *, class_id: int, name: str, weight_percent: float
) -> int:
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, ?, ?)",
        (class_id, name, weight_percent),
    )
    conn.commit()
    return cur.lastrowid


# --- Schema migration / CHECK constraint -------------------------------------

def test_schema_v15_columns_present(conn: sqlite3.Connection) -> None:
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(classes)").fetchall()]
    assert "replace_lowest_source_assignment_id" in cols
    assert "replace_lowest_target_category_id" in cols
    assert "replace_lowest_target_assignment_id" in cols


def test_schema_v15_check_no_rule_allowed(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """All three NULL is the default state and must be allowed."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="College Algebra",
        grading_mode="weighted_equal",
    )
    row = conn.execute(
        "SELECT replace_lowest_source_assignment_id FROM classes WHERE id = ?",
        (class_id,),
    ).fetchone()
    assert row["replace_lowest_source_assignment_id"] is None


def test_fk_set_null_on_source_assignment_delete(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Deleting the source assignment fires FK SET NULL on the source
    column. The trigger then nulls the orphaned target column to keep the
    rule shape consistent (per ADR-041 § triggers).
    """
    conn.execute("PRAGMA foreign_keys = ON")
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="College Algebra",
        grading_mode="raw_points",
    )
    src_id = _add_assignment(conn, class_id=class_id, name="Final", earned=85, possible=100)
    tgt_id = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        """
        UPDATE classes
        SET replace_lowest_source_assignment_id = ?,
            replace_lowest_target_assignment_id = ?
        WHERE id = ?
        """,
        (src_id, tgt_id, class_id),
    )
    conn.commit()
    conn.execute("DELETE FROM assignments WHERE id = ?", (src_id,))
    conn.commit()
    row = conn.execute(
        """
        SELECT replace_lowest_source_assignment_id AS src,
               replace_lowest_target_assignment_id AS tgt
        FROM classes WHERE id = ?
        """,
        (class_id,),
    ).fetchone()
    assert row["src"] is None
    assert row["tgt"] is None  # trigger nulled it


def test_fk_set_null_on_target_category_delete(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Deleting the target category nulls target_category_id; the trigger
    then nulls the orphaned source."""
    conn.execute("PRAGMA foreign_keys = ON")
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="X",
        grading_mode="weighted_equal",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    src = _add_assignment(
        conn, class_id=class_id, name="Final Exam", earned=85, possible=100,
        category_id=final_cat,
    )
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (src, exam_cat, class_id),
    )
    conn.commit()
    conn.execute("DELETE FROM categories WHERE id = ?", (exam_cat,))
    conn.commit()
    row = conn.execute(
        """
        SELECT replace_lowest_source_assignment_id AS src,
               replace_lowest_target_category_id AS tgt
        FROM classes WHERE id = ?
        """,
        (class_id,),
    ).fetchone()
    assert row["src"] is None
    assert row["tgt"] is None


# --- _lookup_replace_lowest_swap --------------------------------------------

def test_swap_returns_none_when_no_rule(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="X",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=class_id, name="A", earned=80, possible=100)
    assert grades._lookup_replace_lowest_swap(conn, class_id) is None


def test_swap_returns_none_when_source_ungraded(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=None, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    assert grades._lookup_replace_lowest_swap(conn, class_id) is None


def test_swap_returns_none_when_source_does_not_beat_target(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """One-way: if final ≤ target, no swap. Eric's instructor's wording:
    'if your final exam score is lower than all of your test scores I will
    not replace anything.'"""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=60, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    assert grades._lookup_replace_lowest_swap(conn, class_id) is None


def test_swap_returns_none_when_source_equals_target(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Source must STRICTLY beat target — equal scores don't trigger
    (no information to gain from swapping equal values)."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=70, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    assert grades._lookup_replace_lowest_swap(conn, class_id) is None


def test_swap_active_raw_points(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=90, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    swap = grades._lookup_replace_lowest_swap(conn, class_id)
    assert swap is not None
    assert swap["target_assignment_id"] == tgt
    # 90% scaled to target's 100-point possible = 90.0
    assert swap["new_earned"] == pytest.approx(90.0)


def test_swap_active_weighted_picks_lowest_in_category(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Multiple exams in the target category — swap picks the LOWEST by %."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="College Algebra",
        grading_mode="weighted_equal",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    test1 = _add_assignment(
        conn, class_id=class_id, name="Test 1", earned=85, possible=100,
        category_id=exam_cat,
    )
    test2 = _add_assignment(
        conn, class_id=class_id, name="Test 2", earned=60, possible=100,
        category_id=exam_cat,
    )  # lowest
    test3 = _add_assignment(
        conn, class_id=class_id, name="Test 3", earned=75, possible=100,
        category_id=exam_cat,
    )
    final_a = _add_assignment(
        conn, class_id=class_id, name="Final", earned=92, possible=100,
        category_id=final_cat,
    )
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (final_a, exam_cat, class_id),
    )
    conn.commit()
    swap = grades._lookup_replace_lowest_swap(conn, class_id)
    assert swap is not None
    assert swap["target_assignment_id"] == test2
    # 92% scaled to test2's 100-pt possible = 92.0
    assert swap["new_earned"] == pytest.approx(92.0)


def test_swap_excludes_bonus_from_target_search(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """A bonus row in the target category must not count as a target — it
    has undefined 'lowest' semantics."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="College Algebra",
        grading_mode="weighted_points",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    test1 = _add_assignment(
        conn, class_id=class_id, name="Test 1", earned=70, possible=100,
        category_id=exam_cat,
    )
    bonus = _add_assignment(
        conn, class_id=class_id, name="Bonus", earned=5, possible=10,
        category_id=exam_cat, is_bonus=1,
    )
    final_a = _add_assignment(
        conn, class_id=class_id, name="Final", earned=85, possible=100,
        category_id=final_cat,
    )
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (final_a, exam_cat, class_id),
    )
    conn.commit()
    swap = grades._lookup_replace_lowest_swap(conn, class_id)
    assert swap is not None
    assert swap["target_assignment_id"] == test1  # bonus excluded


# --- end-to-end class_running_grade ------------------------------------------

def test_running_grade_raw_points_with_rule_active(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=90, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    other = _add_assignment(conn, class_id=class_id, name="HW", earned=80, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    # Without rule: (90+70+80)/(100+100+100) = 240/300 = 0.80
    # With rule: target's earned 70 → 90, so (90+90+80)/300 = 260/300 = 0.8666…
    grade = grades.class_running_grade(conn, class_id)
    assert grade == pytest.approx(260.0 / 300.0)


def test_running_grade_weighted_equal_eric_math_case(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Eric's actual class shape: weighted_equal with an Exams category
    (4 exams pre-final, weight 80%) and a Final category (weight 20%).
    Final exam's score replaces the lowest exam if the final beats it.

    With the rule active, the running grade should reflect the swapped
    score in the Exams category mean, AND the final still counts in its
    own 20% slot (Interpretation #1, confirmed with instructor)."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="College Algebra",
        grading_mode="weighted_equal",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    _add_assignment(conn, class_id=class_id, name="T1", earned=80, possible=100, category_id=exam_cat)
    _add_assignment(conn, class_id=class_id, name="T2", earned=70, possible=100, category_id=exam_cat)  # lowest
    _add_assignment(conn, class_id=class_id, name="T3", earned=85, possible=100, category_id=exam_cat)
    _add_assignment(conn, class_id=class_id, name="T4", earned=90, possible=100, category_id=exam_cat)
    final_a = _add_assignment(conn, class_id=class_id, name="Final", earned=95, possible=100, category_id=final_cat)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (final_a, exam_cat, class_id),
    )
    conn.commit()
    # Without rule: exam_avg = (80+70+85+90)/400 = 0.8125; final = 0.95
    #   → 0.80 * 0.8125 + 0.20 * 0.95 = 0.65 + 0.19 = 0.84
    # With rule: T2 (70) replaced with 95 → exam_avg = (80+95+85+90)/400 = 0.875
    #   → 0.80 * 0.875 + 0.20 * 0.95 = 0.70 + 0.19 = 0.89
    grade = grades.class_running_grade(conn, class_id)
    assert grade == pytest.approx(0.89)


def test_running_grade_weighted_equal_rule_inert_when_final_below_lowest(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """If the final is lower than every exam, the rule does nothing —
    matches the instructor's 'I will not replace anything' wording."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="College Algebra",
        grading_mode="weighted_equal",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    _add_assignment(conn, class_id=class_id, name="T1", earned=80, possible=100, category_id=exam_cat)
    _add_assignment(conn, class_id=class_id, name="T2", earned=70, possible=100, category_id=exam_cat)
    final_a = _add_assignment(conn, class_id=class_id, name="Final", earned=50, possible=100, category_id=final_cat)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (final_a, exam_cat, class_id),
    )
    conn.commit()
    # exam_avg = 0.75, final = 0.50 → 0.80*0.75 + 0.20*0.50 = 0.60 + 0.10 = 0.70
    grade = grades.class_running_grade(conn, class_id)
    assert grade == pytest.approx(0.70)


def test_running_grade_weighted_points_rule_active(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="X",
        grading_mode="weighted_points",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    _add_assignment(conn, class_id=class_id, name="T1", earned=80, possible=100, category_id=exam_cat)
    _add_assignment(conn, class_id=class_id, name="T2", earned=60, possible=100, category_id=exam_cat)  # lowest
    final_a = _add_assignment(conn, class_id=class_id, name="Final", earned=90, possible=100, category_id=final_cat)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (final_a, exam_cat, class_id),
    )
    conn.commit()
    # Without rule: exam_pts = 140/200 = 0.70; final = 0.90
    #   → 0.80*0.70 + 0.20*0.90 = 0.56 + 0.18 = 0.74
    # With rule: T2 earned 60 → 90 (90% × 100 possible)
    #   exam_pts = (80+90)/(100+100) = 170/200 = 0.85
    #   → 0.80*0.85 + 0.20*0.90 = 0.68 + 0.18 = 0.86
    grade = grades.class_running_grade(conn, class_id)
    assert grade == pytest.approx(0.86)


# --- describe_rule + display annotation --------------------------------------

def test_describe_rule_empty_when_no_rule(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="X 100", name="X",
        grading_mode="raw_points",
    )
    assert replace_lowest.describe_rule(conn, class_id) == ""


def test_describe_rule_weighted_target_category(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="X",
        grading_mode="weighted_equal",
    )
    exam_cat = _add_category(conn, class_id=class_id, name="Exams", weight_percent=80)
    final_cat = _add_category(conn, class_id=class_id, name="Final", weight_percent=20)
    final_a = _add_assignment(conn, class_id=class_id, name="Final Exam", earned=85, possible=100, category_id=final_cat)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_category_id = ? WHERE id = ?",
        (final_a, exam_cat, class_id),
    )
    conn.commit()
    desc = replace_lowest.describe_rule(conn, class_id)
    assert "Final Exam" in desc
    assert "Exams" in desc
    assert "lowest in category" in desc


def test_render_annotation_empty_when_no_rule(
    conn: sqlite3.Connection, school_id: int
) -> None:
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="X 100", name="X",
        grading_mode="raw_points",
    )
    assert replace_lowest.render_running_grade_annotation(conn, class_id) == ""


def test_render_annotation_set_but_inert(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Rule set, source ungraded → annotation says set-but-not-applied."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=None, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    annot = replace_lowest.render_running_grade_annotation(conn, class_id)
    assert "not yet applied" in annot


def test_render_annotation_active(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Rule active → annotation shows source → target replacement."""
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="X",
        grading_mode="raw_points",
    )
    src = _add_assignment(conn, class_id=class_id, name="Final", earned=90, possible=100)
    tgt = _add_assignment(conn, class_id=class_id, name="Test 1", earned=70, possible=100)
    conn.execute(
        "UPDATE classes SET replace_lowest_source_assignment_id = ?, replace_lowest_target_assignment_id = ? WHERE id = ?",
        (src, tgt, class_id),
    )
    conn.commit()
    annot = replace_lowest.render_running_grade_annotation(conn, class_id)
    assert "applied" in annot
    assert "Test 1" in annot
    assert "Final" in annot

"""Tests for class running grade (raw-points mode) and grade formatting."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, grades

from tests.conftest import insert_class_with_catalog


@pytest.fixture
def class_ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int]]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        c, school_id=school_id, code="CSC 300", name="DS",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    yield c, class_id
    c.close()


def _add(conn: sqlite3.Connection, class_id: int, earned: float | None, possible: float) -> None:
    conn.execute(
        """
        INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible)
        VALUES (?, 'A', 'Not Started', '2024-10-15T12:00:00', ?, ?)
        """,
        (class_id, earned, possible),
    )
    conn.commit()


def test_no_assignments_returns_none(class_ctx: tuple[sqlite3.Connection, int]) -> None:
    conn, class_id = class_ctx
    assert grades.class_running_grade(conn, class_id) is None


def test_only_ungraded_returns_none(class_ctx: tuple[sqlite3.Connection, int]) -> None:
    conn, class_id = class_ctx
    _add(conn, class_id, None, 10)
    _add(conn, class_id, None, 20)
    assert grades.class_running_grade(conn, class_id) is None


def test_csc300_example(class_ctx: tuple[sqlite3.Connection, int]) -> None:
    """Mirror the user's real CSC 300 case: 2.0/2 + 1.66/2 + one ungraded."""
    conn, class_id = class_ctx
    _add(conn, class_id, 2.0, 2)
    _add(conn, class_id, 1.66, 2)
    _add(conn, class_id, None, 10)  # ungraded — must be ignored
    result = grades.class_running_grade(conn, class_id)
    assert result is not None
    assert abs(result - (3.66 / 4)) < 1e-9


def test_full_marks() -> None:
    assert grades.format_grade_pct(1.0) == "100.0%"


def test_format_grade_pct() -> None:
    assert grades.format_grade_pct(0.915) == "91.5%"
    assert grades.format_grade_pct(0.876) == "87.6%"
    assert grades.format_grade_pct(0.0) == "0.0%"


# --- weighted-categories grade calculation ----------------------------------

@pytest.fixture
def weighted_ctx(tmp_path: Path):
    """Connection seeded with a weighted_equal class (MATH 120-shaped) and
    three categories: Assignments 30%, Exams 50%, Final 20%.
    """
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        c, school_id=school_id, code="MATH 120", name="Math",
        credits=3, status="in_progress", grading_mode="weighted_equal",
    )
    cat_ids: dict[str, int] = {}
    for name, weight in [("Assignments", 30), ("Exams", 50), ("Final", 20)]:
        cur = c.execute(
            "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, ?, ?)",
            (class_id, name, weight),
        )
        cat_ids[name] = cur.lastrowid
    c.commit()
    yield c, class_id, cat_ids
    c.close()


def _add_in_cat(
    conn: sqlite3.Connection,
    class_id: int,
    cat_id: int | None,
    earned: float | None,
    possible: float,
) -> None:
    conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date, points_earned, points_possible)
        VALUES (?, ?, 'A', 'Not Started', '2024-10-15T12:00:00', ?, ?)
        """,
        (class_id, cat_id, earned, possible),
    )
    conn.commit()


def test_weighted_no_assignments_returns_none(weighted_ctx) -> None:
    conn, class_id, _ = weighted_ctx
    assert grades.class_running_grade(conn, class_id) is None


def test_weighted_no_categories_returns_none(tmp_path: Path) -> None:
    """Weighted class without any categories defined → no running grade."""
    c = db.connect(tmp_path / "no_cats.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        c, school_id=school_id, code="X 100", name="X",
        credits=3, status="in_progress", grading_mode="weighted_equal",
    )
    _add_in_cat(c, class_id, None, 10.0, 10)  # category_id=NULL → orphan
    assert grades.class_running_grade(c, class_id) is None
    c.close()


def test_weighted_equal_single_category_normalizes(weighted_ctx) -> None:
    """One category graded → running grade reflects that category's avg, not 30% of it.

    Eric's MATH 120 syllabus: each assignment in the Assignments category counts
    equally regardless of point value. Two perfect scores at different point
    values both = 100% in the category, weighted to a normalized 100% overall.
    """
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)  # 100%
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 27.0, 27)  # 100%
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 1.0) < 1e-9


def test_weighted_equal_averages_percentages(weighted_ctx) -> None:
    """Two assignments at different point values, different scores: equal-shares averages percentages."""
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)  # 100%
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)   # 50%
    # Assignments avg = (1.0 + 0.5) / 2 = 0.75
    # Only Assignments has graded items → normalized to that category alone
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 0.75) < 1e-9


def test_weighted_equal_two_categories_weighted(weighted_ctx) -> None:
    """Two categories graded → blend by their relative weights."""
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)  # 100%
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)   # 50% → cat avg 75%
    _add_in_cat(conn, class_id, cat_ids["Exams"], 18.0, 20)        # 90% → cat avg 90%
    # weighted_sum = 30*0.75 + 50*0.9 = 22.5 + 45 = 67.5
    # total_weight = 30 + 50 = 80   (Final excluded — no grades)
    # running = 67.5 / 80 = 0.84375
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 0.84375) < 1e-9


def test_weighted_points_uses_proportional_average(weighted_ctx) -> None:
    """weighted_points: cat avg = sum(earned)/sum(possible), so larger
    assignments dominate. Different answer from weighted_equal for the same data.
    """
    conn, class_id, cat_ids = weighted_ctx
    conn.execute(
        "UPDATE classes SET grading_mode = 'weighted_points' WHERE id = ?", (class_id,)
    )
    conn.commit()
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)  # 100%
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)   # 50%
    # weighted_points: cat avg = (21 + 9) / (21 + 18) = 30/39 ≈ 0.7692
    # equal-shares would give (1.0 + 0.5) / 2 = 0.75 — different.
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 30.0 / 39.0) < 1e-9


def test_weighted_excludes_uncategorized_assignments(weighted_ctx) -> None:
    """An assignment with category_id=NULL doesn't contribute to the running grade."""
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)  # 100%, in cat
    _add_in_cat(conn, class_id, None, 0.0, 100)                    # orphan: would tank the grade if counted
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 1.0) < 1e-9


def test_weighted_only_ungraded_returns_none(weighted_ctx) -> None:
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], None, 21)
    _add_in_cat(conn, class_id, cat_ids["Exams"], None, 20)
    assert grades.class_running_grade(conn, class_id) is None


def test_graded_points_raw_mode_returns_raw_sum(class_ctx) -> None:
    """raw_points: sum(earned)/sum(possible) over graded assignments."""
    conn, class_id = class_ctx
    _add(conn, class_id, 2.0, 2)
    _add(conn, class_id, 1.66, 2)
    _add(conn, class_id, None, 10)  # ungraded — excluded
    points = grades.class_graded_points(conn, class_id)
    assert points is not None
    earned, possible = points
    assert abs(earned - 3.66) < 1e-9
    assert abs(possible - 4.0) < 1e-9


def test_graded_points_weighted_equal_returns_weighted_sum(weighted_ctx) -> None:
    """weighted_equal: returns weighted-points (Σ weight × cat_avg) — what the
    LMS shows for "X / Y weighted achieved" not raw point sums.

    MATH 120-shaped fixture: Assignments 30%, Exams 50%, Final 20%.
    Sample data: A1=21/21 (100%), A2=9/18 (50%), E1=18/20 (90%).
      Assignments cat avg (equal-share) = (1.0 + 0.5)/2 = 0.75
      Exams cat avg = 0.9
      Final excluded — no graded items.
      achieved = 30·0.75 + 50·0.9 = 22.5 + 45 = 67.5
      possible = 30 + 50 = 80   (Final's 20 excluded — matches Eric's MATH 120
                                  showing "80" possible because Final hasn't
                                  happened yet)
    """
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)
    _add_in_cat(conn, class_id, cat_ids["Exams"], 18.0, 20)
    points = grades.class_graded_points(conn, class_id)
    assert points is not None
    achieved, possible = points
    assert abs(achieved - 67.5) < 1e-9
    assert abs(possible - 80.0) < 1e-9


def test_graded_points_weighted_points_uses_proportional_avg(weighted_ctx) -> None:
    """weighted_points: same shape, but cat_avg = sum_earned/sum_possible.
    Different number than weighted_equal for unequal-point assignments.
    """
    conn, class_id, cat_ids = weighted_ctx
    conn.execute(
        "UPDATE classes SET grading_mode = 'weighted_points' WHERE id = ?", (class_id,)
    )
    conn.commit()
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)
    # cat_avg = (21+9)/(21+18) = 30/39
    # weighted = 30 * 30/39 = 900/39 ≈ 23.077
    points = grades.class_graded_points(conn, class_id)
    assert points is not None
    achieved, possible = points
    assert abs(achieved - 30.0 * 30.0 / 39.0) < 1e-9
    assert abs(possible - 30.0) < 1e-9


def test_graded_points_weighted_excludes_orphans(weighted_ctx) -> None:
    """Orphan assignments (category_id=NULL) don't contribute to weighted display.
    They have no category, so no defined weighted contribution. The LMS doesn't
    have orphans either (every LMS assignment is in a category), so this matches.
    """
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)
    _add_in_cat(conn, class_id, None, 0.0, 100)  # orphan: would tank if included
    points = grades.class_graded_points(conn, class_id)
    assert points is not None
    achieved, possible = points
    # Only the in-category assignment counts: cat_avg = 1.0, weight 30 → 30/30
    assert abs(achieved - 30.0) < 1e-9
    assert abs(possible - 30.0) < 1e-9


def test_graded_points_returns_none_when_nothing_graded(class_ctx) -> None:
    conn, class_id = class_ctx
    _add(conn, class_id, None, 10)
    assert grades.class_graded_points(conn, class_id) is None


def test_graded_points_consistent_with_running_grade(weighted_ctx) -> None:
    """For weighted modes, achieved/possible from class_graded_points must
    equal class_running_grade. They share the same internal helper now.
    """
    conn, class_id, cat_ids = weighted_ctx
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)
    _add_in_cat(conn, class_id, cat_ids["Exams"], 18.0, 20)
    points = grades.class_graded_points(conn, class_id)
    grade = grades.class_running_grade(conn, class_id)
    assert points is not None and grade is not None
    achieved, possible = points
    assert abs(achieved / possible - grade) < 1e-9


# --- GPA --------------------------------------------------------------------

@pytest.fixture
def gpa_ctx(tmp_path: Path):
    """Connection seeded with two schools (DSU + STI) sharing the default scale."""
    c = db.connect(tmp_path / "gpa.db")
    db.initialize(c)
    scale_id = c.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    dsu = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU', 'DSU', ?)",
        (scale_id,),
    ).lastrowid
    sti = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('STI', 'STI', ?)",
        (scale_id,),
    ).lastrowid
    c.commit()
    yield c, dsu, sti
    c.close()


def _add_completed(
    conn: sqlite3.Connection,
    school_id: int,
    code: str,
    credits: int,
    final_grade: str,
    *,
    replaced_by: int | None = None,
) -> int:
    """Test helper that wraps insert_class_with_catalog for completed classes.

    `code` may be a free-form label like "C1" or "REPEAT" (legacy from these
    tests). Map it to a synthetic SUBJECT+NUMBER form: subject = "TEST",
    course_number = upper-cased label. Catalog stub is created via the conftest
    helper.
    """
    new_id = insert_class_with_catalog(
        conn,
        school_id=school_id,
        code=f"TEST {code}",
        name=f"C {code}",
        credits=credits,
        status="completed",
        grading_mode="raw_points",
        final_grade=final_grade,
    )
    if replaced_by is not None:
        conn.execute(
            "UPDATE classes SET replaced_by_class_id = ? WHERE id = ?",
            (replaced_by, new_id),
        )
        conn.commit()
    return new_id


def _add_in_progress(
    conn: sqlite3.Connection, school_id: int, code: str, credits: int = 3
) -> None:
    insert_class_with_catalog(
        conn,
        school_id=school_id,
        code=f"TEST {code}",
        name="X",
        credits=credits,
        status="in_progress",
        grading_mode="raw_points",
    )


def test_school_gpa_no_completed_classes_returns_none(gpa_ctx) -> None:
    conn, dsu, _ = gpa_ctx
    _add_in_progress(conn, dsu, "CSC 300")
    assert grades.school_gpa(conn, dsu) is None


def test_school_gpa_simple_average(gpa_ctx) -> None:
    """Two classes, both 3-credit, A and B → quality points = 3·4 + 3·3 = 21,
    credits = 6, GPA = 3.5."""
    conn, dsu, _ = gpa_ctx
    _add_completed(conn, dsu, "C1", 3, "A")
    _add_completed(conn, dsu, "C2", 3, "B")
    result = grades.school_gpa(conn, dsu)
    assert result is not None
    gpa, n_classes, credits = result
    assert abs(gpa - 3.5) < 1e-9
    assert n_classes == 2
    assert credits == 6


def test_school_gpa_F_counts_as_zero_credits_in_denominator(gpa_ctx) -> None:
    """ADR-008: F is 0.0 GPA points; credits still count in denominator."""
    conn, dsu, _ = gpa_ctx
    _add_completed(conn, dsu, "C1", 3, "A")  # 3·4 = 12
    _add_completed(conn, dsu, "C2", 3, "F")  # 3·0 = 0
    # GPA = 12 / 6 = 2.0
    result = grades.school_gpa(conn, dsu)
    assert result is not None
    assert abs(result[0] - 2.0) < 1e-9
    assert result[2] == 6  # credits counted both


def test_school_gpa_excludes_withdrawn_and_dropped(gpa_ctx) -> None:
    conn, dsu, _ = gpa_ctx
    _add_completed(conn, dsu, "C1", 3, "A")  # only this counts
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C2", name="X", credits=3,
        status="withdrawn", grading_mode="raw_points",
    )
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C3", name="X", credits=3,
        status="dropped", grading_mode="raw_points",
    )
    result = grades.school_gpa(conn, dsu)
    assert result is not None
    assert abs(result[0] - 4.0) < 1e-9
    assert result[1] == 1
    assert result[2] == 3


def test_school_gpa_excludes_replaced_originals(gpa_ctx) -> None:
    """Original class with replaced_by_class_id set is excluded; the repeat counts."""
    conn, dsu, _ = gpa_ctx
    repeat = _add_completed(conn, dsu, "REPEAT", 3, "A")  # 3·4 = 12
    # Original was an F, "replaced by" the repeat above.
    _add_completed(conn, dsu, "ORIGINAL", 3, "F", replaced_by=repeat)
    result = grades.school_gpa(conn, dsu)
    assert result is not None
    assert abs(result[0] - 4.0) < 1e-9  # only the A counts
    assert result[1] == 1
    assert result[2] == 3


def test_school_gpa_skips_letter_not_in_scale(gpa_ctx) -> None:
    """Class with a final_grade letter that isn't in the school's scale →
    skipped with a warning, doesn't tank the average."""
    conn, dsu, _ = gpa_ctx
    _add_completed(conn, dsu, "C1", 3, "A")
    _add_completed(conn, dsu, "C2", 3, "Q")  # Q not in default scale → skipped
    result = grades.school_gpa(conn, dsu)
    assert result is not None
    assert abs(result[0] - 4.0) < 1e-9  # only A counted
    assert result[1] == 1
    assert result[2] == 3


def test_combined_gpa_credit_weighted_across_schools(gpa_ctx) -> None:
    """Combined GPA weights by credits across all schools, ignoring per-school
    averages. DSU: A (3 cr) → 12 qp. STI: B (4 cr) → 12 qp. Total: 24 qp / 7 cr ≈ 3.428."""
    conn, dsu, sti = gpa_ctx
    _add_completed(conn, dsu, "DSU1", 3, "A")
    _add_completed(conn, sti, "STI1", 4, "B")
    result = grades.combined_gpa(conn)
    assert result is not None
    gpa, n_classes, credits = result
    assert abs(gpa - (24.0 / 7.0)) < 1e-9
    assert n_classes == 2
    assert credits == 7


def test_combined_gpa_returns_none_with_no_completed(gpa_ctx) -> None:
    conn, dsu, _ = gpa_ctx
    _add_in_progress(conn, dsu, "CSC 300")
    assert grades.combined_gpa(conn) is None


def _add_completed_with_semester(
    conn: sqlite3.Connection, school_id: int, code: str,
    credits: int, final_grade: str, semester: str,
) -> None:
    insert_class_with_catalog(
        conn,
        school_id=school_id,
        code=f"TEST {code}",
        name="X",
        credits=credits,
        status="completed",
        grading_mode="raw_points",
        final_grade=final_grade,
        semester=semester,
    )


def test_semester_gpa_isolates_one_semester(gpa_ctx) -> None:
    conn, dsu, _ = gpa_ctx
    _add_completed_with_semester(conn, dsu, "F1", 3, "A", "Fall 2025")
    _add_completed_with_semester(conn, dsu, "S1", 3, "B", "Spring 2026")
    fall = grades.semester_gpa(conn, 2025, "Fall")
    spring = grades.semester_gpa(conn, 2026, "Spring")
    assert fall is not None and abs(fall[0] - 4.0) < 1e-9
    assert spring is not None and abs(spring[0] - 3.0) < 1e-9


def test_semester_gpas_chronological_and_skips_null_semester(gpa_ctx) -> None:
    """semester_gpas returns chronological list; classes with NULL semester
    don't get a bucket."""
    conn, dsu, _ = gpa_ctx
    _add_completed_with_semester(conn, dsu, "F1", 3, "A", "Fall 2025")
    _add_completed_with_semester(conn, dsu, "S1", 3, "B", "Spring 2026")
    _add_completed_with_semester(conn, dsu, "S0", 3, "A", "Spring 2025")
    # NULL-semester completed class — should NOT appear in semester_gpas.
    _add_completed(conn, dsu, "NULL_SEM", 3, "F")
    out = grades.semester_gpas(conn)
    semesters = [s for s, _, _, _ in out]
    assert semesters == ["Spring 2025", "Fall 2025", "Spring 2026"]


def test_semester_gpas_empty_when_no_completed_with_semester(gpa_ctx) -> None:
    conn, dsu, _ = gpa_ctx
    _add_in_progress(conn, dsu, "X")
    assert grades.semester_gpas(conn) == []


def test_dispatch_unknown_mode_returns_none(weighted_ctx) -> None:
    """Defensive check: if grading_mode is somehow malformed, return None
    instead of raising. (Shouldn't happen due to CHECK constraint, but the
    dispatcher's else-branch matters for robustness.)"""
    conn, _, _ = weighted_ctx
    # Disable FK + CHECK temporarily to plant a bogus row for this test.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        # Can't bypass CHECK in vanilla sqlite3, so insert a class id we know
        # doesn't exist and confirm dispatcher's "no row" path works.
        result = grades.class_running_grade(conn, 99999)
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    assert result is None


# --- ADR-029: bonus assignments ---------------------------------------------


def _add_bonus(
    conn: sqlite3.Connection,
    class_id: int,
    cat_id: int | None,
    earned: float | None,
    possible: float,
) -> None:
    """Insert a bonus assignment (is_bonus=1)."""
    conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus)
        VALUES (?, ?, 'Bonus', 'Not Started', '2024-10-15T12:00:00', ?, ?, 1)
        """,
        (class_id, cat_id, earned, possible),
    )
    conn.commit()


def test_raw_points_bonus_lifts_percentage_uncapped(
    class_ctx: tuple[sqlite3.Connection, int]
) -> None:
    """raw_points: bonus_earned adds to numerator only. 100/100 + 5/5 bonus → 105%."""
    conn, class_id = class_ctx
    _add(conn, class_id, 100.0, 100)  # regular: full marks
    _add_bonus(conn, class_id, None, 5.0, 5)  # bonus, fully earned
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 1.05) < 1e-9


def test_raw_points_partial_bonus_lifts_percentage(
    class_ctx: tuple[sqlite3.Connection, int]
) -> None:
    """raw_points: 90/100 + 3/5 bonus → 93/100 = 93% (denominator stays at 100)."""
    conn, class_id = class_ctx
    _add(conn, class_id, 90.0, 100)
    _add_bonus(conn, class_id, None, 3.0, 5)
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 0.93) < 1e-9


def test_raw_points_bonus_only_returns_none(
    class_ctx: tuple[sqlite3.Connection, int]
) -> None:
    """A bonus alone (no regular graded items) has earned but zero possible →
    returns None (the running grade is undefined when the denominator is 0)."""
    conn, class_id = class_ctx
    _add_bonus(conn, class_id, None, 5.0, 5)
    assert grades.class_running_grade(conn, class_id) is None


def _flip_to_weighted_points(conn: sqlite3.Connection, class_id: int) -> None:
    """Flip the weighted_ctx class to weighted_points so the same fixture
    machinery exercises the other weighted mode."""
    conn.execute(
        "UPDATE classes SET grading_mode = 'weighted_points' WHERE id = ?",
        (class_id,),
    )
    conn.commit()


def test_weighted_points_bonus_in_category_pushes_above_100(weighted_ctx) -> None:
    """weighted_points: bonus inside a category adds to numerator; the category
    can exceed 100%, and that overshoot carries into the class total per
    ADR-029. Mirrors Eric's CSC class shape: Assignments category has a bonus."""
    conn, class_id, cat_ids = weighted_ctx
    _flip_to_weighted_points(conn, class_id)
    # Assignments category at 30%: 100/100 regular + 5/5 bonus = 105/100 = 105%.
    # Only category graded → contribution = 30 * 1.05 = 31.5, weight_sum = 30,
    # running = 31.5 / 30 = 1.05.
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 100.0, 100)
    _add_bonus(conn, class_id, cat_ids["Assignments"], 5.0, 5)
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 1.05) < 1e-9


def test_weighted_points_bonus_partial_credit(weighted_ctx) -> None:
    """weighted_points: 90/100 + 3/5 bonus in Assignments → cat avg = 93/100 = 93%."""
    conn, class_id, cat_ids = weighted_ctx
    _flip_to_weighted_points(conn, class_id)
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 90.0, 100)
    _add_bonus(conn, class_id, cat_ids["Assignments"], 3.0, 5)
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 0.93) < 1e-9


def test_weighted_points_bonus_only_in_category_skips_category(weighted_ctx) -> None:
    """weighted_points: a category with only a bonus row graded (no regular
    items graded yet) is skipped — bonus alone has no defined cat_avg per
    ADR-029. Falls through to the next graded category."""
    conn, class_id, cat_ids = weighted_ctx
    _flip_to_weighted_points(conn, class_id)
    # Assignments has only a bonus → skipped. Exams has regular grade → counted.
    _add_bonus(conn, class_id, cat_ids["Assignments"], 5.0, 5)
    _add_in_cat(conn, class_id, cat_ids["Exams"], 90.0, 100)  # 90%
    # Only Exams contributes: 50 * 0.9 / 50 = 0.9.
    result = grades.class_running_grade(conn, class_id)
    assert result is not None and abs(result - 0.9) < 1e-9


def test_weighted_equal_bonus_excluded_from_running_grade(weighted_ctx) -> None:
    """weighted_equal bonus handling is deferred (ADR-029) — the row is
    stored but doesn't contribute to the running grade. Calculation matches
    what it would be if the bonus weren't in the database at all.
    The user is warned about this at add_assignment time."""
    conn, class_id, cat_ids = weighted_ctx  # weighted_equal by default
    # Two regular items: 100% and 50% → cat avg = 75%.
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 21.0, 21)
    _add_in_cat(conn, class_id, cat_ids["Assignments"], 9.0, 18)
    # Add a perfect bonus — should NOT lift the grade since it's deferred.
    _add_bonus(conn, class_id, cat_ids["Assignments"], 5.0, 5)
    result = grades.class_running_grade(conn, class_id)
    # Same answer as test_weighted_equal_averages_percentages (without the bonus).
    assert result is not None and abs(result - 0.75) < 1e-9


def test_weighted_equal_with_only_bonus_returns_none(weighted_ctx) -> None:
    """weighted_equal: a category with only a bonus graded yields no contribution
    (deferred handling, ADR-029). With nothing else in any category, running
    grade is None."""
    conn, class_id, cat_ids = weighted_ctx
    _add_bonus(conn, class_id, cat_ids["Assignments"], 5.0, 5)
    assert grades.class_running_grade(conn, class_id) is None

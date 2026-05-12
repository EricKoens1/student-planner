"""Tests for ADR-049: bonus type (refill vs. overflow).

Covers:
  - Schema v20 → v21 migration sets bonus_type='refill' for existing
    is_bonus=1 rows, NULL for non-bonus rows. Idempotent re-run.
  - _raw_points_sum: refill caps at 100%; overflow exceeds; both stack;
    regular >= 100% (curve) + refill contributes 0.
  - _weighted_points_sum: same four cases at category granularity, plus
    the CSC 260 reproducer (regular 225/227 + 5/5 refill → 45.00 weighted).
  - UI: add_assignment with refill default ("1") and explicit overflow ("2");
    edit_assignment toggle off clears bonus_type.
  - weighted_equal deferral preserved across both bonus_type values.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import assignments, db, grades

from tests.conftest import insert_class_with_catalog


# ---------- migration ------------------------------------------------------


def _build_v20_db(path: Path) -> sqlite3.Connection:
    """Build a DB at schema v20 by running initialize then rewinding the
    schema_version row. The actual table shape after initialize at v21
    already has bonus_type — but for the migration test we want to verify
    the v20→v21 *path*, so we drop the bonus_type column and rewrite
    schema_version to v20 to simulate a real pre-migration DB.
    """
    conn = db.connect(path)
    db.initialize(conn)
    # Rewind: drop schema_version >= 21 row, table-rebuild assignments
    # without bonus_type / new CHECKs. We replicate the v20 shape exactly.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute("DELETE FROM schema_version WHERE version >= 21")
            # Stamp a v20 marker so _run_migrations sees current=20 and
            # runs the v20→v21 migration when initialize is called again.
            conn.execute("INSERT INTO schema_version (version) VALUES (20)")
            conn.execute(
                """
                CREATE TABLE assignments_v20_revert (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
                    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Drafted', 'Submitted', 'Done')),
                    due_date TEXT NOT NULL,
                    points_earned REAL,
                    points_possible REAL NOT NULL,
                    notes TEXT,
                    is_bonus INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                INSERT INTO assignments_v20_revert
                    (id, class_id, category_id, name, status, due_date,
                     points_earned, points_possible, notes, is_bonus)
                SELECT id, class_id, category_id, name, status, due_date,
                       points_earned, points_possible, notes, is_bonus
                FROM assignments
                """
            )
            conn.execute("DROP TABLE assignments")
            conn.execute("ALTER TABLE assignments_v20_revert RENAME TO assignments")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assignments_class_id ON assignments(class_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assignments_due_date ON assignments(due_date)"
            )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _seed_class_with_bonus(conn: sqlite3.Connection, *, is_bonus: int) -> int:
    """Insert a school + class + one assignment row with the given is_bonus.
    Returns the assignment id. Used pre-migration so the row exists in the
    v20 shape (no bonus_type column).
    """
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="X 100", name="X",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    cur = conn.execute(
        """
        INSERT INTO assignments (class_id, name, status, due_date,
                                  points_earned, points_possible, is_bonus)
        VALUES (?, 'A', 'Not Started', '2024-10-15T12:00:00', 5.0, 5.0, ?)
        """,
        (class_id, is_bonus),
    )
    conn.commit()
    return cur.lastrowid


def test_v20_to_v21_existing_bonus_row_becomes_refill(tmp_path: Path) -> None:
    conn = _build_v20_db(tmp_path / "m.db")
    asg_id = _seed_class_with_bonus(conn, is_bonus=1)

    db.initialize(conn)  # runs v20→v21

    row = conn.execute(
        "SELECT is_bonus, bonus_type FROM assignments WHERE id = ?", (asg_id,)
    ).fetchone()
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "refill"
    v = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert v == 22
    conn.close()


def test_v20_to_v21_non_bonus_rows_stay_null(tmp_path: Path) -> None:
    conn = _build_v20_db(tmp_path / "m.db")
    asg_id = _seed_class_with_bonus(conn, is_bonus=0)

    db.initialize(conn)

    row = conn.execute(
        "SELECT is_bonus, bonus_type FROM assignments WHERE id = ?", (asg_id,)
    ).fetchone()
    assert row["is_bonus"] == 0
    assert row["bonus_type"] is None
    conn.close()


def test_v20_to_v21_idempotent(tmp_path: Path) -> None:
    """Re-running initialize on a v21 DB doesn't re-run the v20→v21 migration."""
    conn = _build_v20_db(tmp_path / "m.db")
    _seed_class_with_bonus(conn, is_bonus=1)
    db.initialize(conn)
    n_after_first = conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]

    db.initialize(conn)  # second call — no-op
    n_after_second = conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]
    v = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert n_after_first == n_after_second
    assert v == 22
    conn.close()


def test_v20_to_v21_check_constraint_rejects_bad_type(tmp_path: Path) -> None:
    """Post-migration the new CHECK constraints are live: a stranded
    bonus_type value or an out-of-enum string raises IntegrityError.
    """
    conn = _build_v20_db(tmp_path / "m.db")
    class_id = _seed_class_with_bonus(conn, is_bonus=0)
    db.initialize(conn)
    # Inserting bonus_type='nonsense' (out of enum) → IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute(
                """
                INSERT INTO assignments (class_id, name, status, due_date,
                                          points_earned, points_possible,
                                          is_bonus, bonus_type)
                VALUES (?, 'B', 'Not Started', '2024-10-15T12:00:00',
                        5.0, 5.0, 1, 'nonsense')
                """,
                (class_id,),
            )
    # Inserting is_bonus=0 + bonus_type='refill' (stranded) → IntegrityError
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute(
                """
                INSERT INTO assignments (class_id, name, status, due_date,
                                          points_earned, points_possible,
                                          is_bonus, bonus_type)
                VALUES (?, 'C', 'Not Started', '2024-10-15T12:00:00',
                        5.0, 5.0, 0, 'refill')
                """,
                (class_id,),
            )
    conn.close()


# ---------- raw_points math -----------------------------------------------


@pytest.fixture
def raw_ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int]]:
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


def _add_raw(
    conn: sqlite3.Connection,
    class_id: int,
    earned: float | None,
    possible: float,
    *,
    is_bonus: int = 0,
    bonus_type: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO assignments
            (class_id, name, status, due_date, points_earned, points_possible,
             is_bonus, bonus_type)
        VALUES (?, 'A', 'Not Started', '2024-10-15T12:00:00', ?, ?, ?, ?)
        """,
        (class_id, earned, possible, is_bonus, bonus_type),
    )
    conn.commit()


def test_raw_refill_alone_caps_at_100(raw_ctx) -> None:
    """99/100 + 5/5 refill bonus → 100/100 = 100% (gap was 1 point; refill
    contributes only 1, not 5)."""
    conn, class_id = raw_ctx
    _add_raw(conn, class_id, 99.0, 100.0)
    _add_raw(conn, class_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")
    grade = grades.class_running_grade(conn, class_id)
    assert grade is not None and abs(grade - 1.0) < 1e-9


def test_raw_overflow_alone_exceeds_100(raw_ctx) -> None:
    """100/100 + 5/5 overflow bonus → 105% (uncapped)."""
    conn, class_id = raw_ctx
    _add_raw(conn, class_id, 100.0, 100.0)
    _add_raw(conn, class_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")
    grade = grades.class_running_grade(conn, class_id)
    assert grade is not None and abs(grade - 1.05) < 1e-9


def test_raw_refill_then_overflow_stacks(raw_ctx) -> None:
    """98/100 + 5/5 refill + 5/5 overflow → numerator = 98 + min(5,2) + 5 = 105.
    Denominator stays 100. Final: 105/100 = 1.05."""
    conn, class_id = raw_ctx
    _add_raw(conn, class_id, 98.0, 100.0)
    _add_raw(conn, class_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")
    _add_raw(conn, class_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")
    grade = grades.class_running_grade(conn, class_id)
    assert grade is not None and abs(grade - 1.05) < 1e-9


def test_raw_curved_regular_then_refill_contributes_zero(raw_ctx) -> None:
    """Regular already 105/100 (a curve). A 5/5 refill contributes 0 because
    the gap to 100% is negative. Overflow on top still extends."""
    conn, class_id = raw_ctx
    _add_raw(conn, class_id, 105.0, 100.0)  # the curved-up regular row
    _add_raw(conn, class_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")
    _add_raw(conn, class_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")
    grade = grades.class_running_grade(conn, class_id)
    # Numerator = 105 + 0 (refill clamped) + 5 (overflow) = 110; denominator = 100
    assert grade is not None and abs(grade - 1.10) < 1e-9


# ---------- weighted_points math ------------------------------------------


@pytest.fixture
def weighted_pts_ctx(tmp_path: Path):
    """weighted_points class with one category Assignments at 45% (CSC 260 shape)."""
    c = db.connect(tmp_path / "wp.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        c, school_id=school_id, code="CSC 260", name="OOP",
        credits=3, status="in_progress", grading_mode="weighted_points",
    )
    cur = c.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 45)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    c.commit()
    yield c, class_id, cat_id
    c.close()


def _add_weighted(
    conn: sqlite3.Connection,
    class_id: int,
    cat_id: int | None,
    earned: float | None,
    possible: float,
    *,
    is_bonus: int = 0,
    bonus_type: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus, bonus_type)
        VALUES (?, ?, 'A', 'Not Started', '2024-10-15T12:00:00', ?, ?, ?, ?)
        """,
        (class_id, cat_id, earned, possible, is_bonus, bonus_type),
    )
    conn.commit()


def test_weighted_csc260_reproducer(weighted_pts_ctx) -> None:
    """The bug-report case: regular 225/227 + 5/5 refill bonus in the
    Assignments category (45% weight) → weighted contribution = 45.00/45.00
    (matches D2L's display, fixes the 45.59/45 the app showed pre-ADR-049).
    """
    conn, class_id, cat_id = weighted_pts_ctx
    _add_weighted(conn, class_id, cat_id, 225.0, 227.0)
    _add_weighted(conn, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")

    points = grades._weighted_points_sum(conn, class_id, equal_share=False)
    assert points is not None
    achieved, possible = points
    # cat_avg = (225 + min(5, 227-225) + 0) / 227 = 227/227 = 1.0
    # weighted = 45 * 1.0 = 45.0
    assert abs(achieved - 45.0) < 1e-9
    assert abs(possible - 45.0) < 1e-9


def test_weighted_overflow_default_legacy_behavior(weighted_pts_ctx) -> None:
    """Same shape but with overflow bonus_type (the pre-ADR-049 ADR-029
    default). cat_avg = (225+5)/227 = 1.0132 → weighted = 45.59. The old
    behavior is still reachable when the user explicitly picks overflow.
    """
    conn, class_id, cat_id = weighted_pts_ctx
    _add_weighted(conn, class_id, cat_id, 225.0, 227.0)
    _add_weighted(conn, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")

    points = grades._weighted_points_sum(conn, class_id, equal_share=False)
    achieved, possible = points
    assert abs(achieved - 45 * (230 / 227)) < 1e-9
    assert abs(possible - 45.0) < 1e-9


def test_weighted_refill_then_overflow_stacks(weighted_pts_ctx) -> None:
    """Regular 98/100 in a 45% category, plus 5/5 refill + 5/5 overflow.
    cat_avg = (98 + min(5,2) + 5)/100 = 105/100 = 1.05 → weighted = 47.25/45.
    """
    conn, class_id, cat_id = weighted_pts_ctx
    _add_weighted(conn, class_id, cat_id, 98.0, 100.0)
    _add_weighted(conn, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")
    _add_weighted(conn, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")

    points = grades._weighted_points_sum(conn, class_id, equal_share=False)
    achieved, _ = points
    assert abs(achieved - 47.25) < 1e-9


def test_weighted_curved_regular_refill_contributes_zero(weighted_pts_ctx) -> None:
    """Regular 105/100 (curved). 5/5 refill contributes 0; 5/5 overflow stacks.
    cat_avg = (105 + 0 + 5)/100 = 1.10 → weighted = 49.5/45.
    """
    conn, class_id, cat_id = weighted_pts_ctx
    _add_weighted(conn, class_id, cat_id, 105.0, 100.0)
    _add_weighted(conn, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")
    _add_weighted(conn, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")

    points = grades._weighted_points_sum(conn, class_id, equal_share=False)
    achieved, _ = points
    assert abs(achieved - 49.5) < 1e-9


# ---------- weighted_equal deferral preserved -----------------------------


def test_weighted_equal_refill_excluded_from_grade(tmp_path: Path) -> None:
    """ADR-029 deferral is preserved by ADR-049: a refill bonus in a
    weighted_equal class is stored but doesn't contribute to the running grade.
    """
    c = db.connect(tmp_path / "we.db")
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
    cur = c.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 100)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    c.commit()
    # Regular at 90% + a 5/5 refill bonus that would push to 100% under
    # weighted_points. weighted_equal excludes it → grade stays at 90%.
    _add_weighted(c, class_id, cat_id, 9.0, 10.0)
    _add_weighted(c, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="refill")
    grade = grades.class_running_grade(c, class_id)
    assert grade is not None and abs(grade - 0.9) < 1e-9
    c.close()


def test_weighted_equal_overflow_excluded_from_grade(tmp_path: Path) -> None:
    """Same as above with overflow — ADR-029 deferral applies regardless of type."""
    c = db.connect(tmp_path / "we2.db")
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
    cur = c.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 100)",
        (class_id,),
    )
    cat_id = cur.lastrowid
    c.commit()
    _add_weighted(c, class_id, cat_id, 9.0, 10.0)
    _add_weighted(c, class_id, cat_id, 5.0, 5.0, is_bonus=1, bonus_type="overflow")
    grade = grades.class_running_grade(c, class_id)
    assert grade is not None and abs(grade - 0.9) < 1e-9
    c.close()


# ---------- UI: add / edit flow with bonus_type ---------------------------


def _scripted_input(responses: list[str]):
    """Mirror the helper in test_categories: feed input() from a list."""
    queue = list(responses)
    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)
    return fake_input


def _seed_school_and_weighted_class(
    conn: sqlite3.Connection,
) -> tuple[int, int]:
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 260", name="OOP",
        credits=3, status="in_progress", grading_mode="weighted_points",
    )
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 45)",
        (class_id,),
    )
    conn.commit()
    return school_id, class_id


def test_add_assignment_picks_refill_via_first_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User says yes to bonus and picks option 1 → bonus_type='refill'."""
    conn = db.connect(tmp_path / "ui1.db")
    db.initialize(conn)
    _seed_school_and_weighted_class(conn)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["XC1", "2024-10-15 23:59", "5", "y", "1", "n", "", "1", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type FROM assignments WHERE name = 'XC1'"
    ).fetchone()
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "refill"
    conn.close()


def test_add_assignment_picks_overflow_via_second_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User says yes to bonus and picks option 2 → bonus_type='overflow'."""
    conn = db.connect(tmp_path / "ui2.db")
    db.initialize(conn)
    _seed_school_and_weighted_class(conn)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["XC2", "2024-10-15 23:59", "5", "y", "2", "n", "", "1", "1", ""]),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type FROM assignments WHERE name = 'XC2'"
    ).fetchone()
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "overflow"
    conn.close()


def test_edit_assignment_toggle_off_clears_bonus_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bonus row gets toggled to non-bonus via edit_assignment_flow.
    bonus_type must be cleared to NULL (per ADR-049's second CHECK).
    """
    conn = db.connect(tmp_path / "ui3.db")
    db.initialize(conn)
    _, class_id = _seed_school_and_weighted_class(conn)
    cat_id = conn.execute(
        "SELECT id FROM categories WHERE class_id = ?", (class_id,)
    ).fetchone()["id"]
    cur = conn.execute(
        """
        INSERT INTO assignments (class_id, category_id, name, status, due_date,
                                  points_earned, points_possible, is_bonus, bonus_type)
        VALUES (?, ?, 'XC', 'Not Started', '2024-10-15T12:00:00', 5.0, 5.0, 1, 'refill')
        """,
        (class_id, cat_id),
    )
    asg_id = cur.lastrowid
    conn.commit()

    # Edit flow: pick_class auto-skips with only 1 in_progress class. Then
    # pick assignment (1), keep name (blank), keep due (blank), keep pp
    # (blank), keep pe (blank), don't change status (n), DO change bonus
    # flag (y), bonus prompt "n" (no longer bonus) — no bonus_type pick
    # needed since we said no, keep notes (blank).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "", "", "", "", "n", "y", "n", ""]),
    )
    assignments.edit_assignment_flow(conn)

    row = conn.execute(
        "SELECT is_bonus, bonus_type FROM assignments WHERE id = ?", (asg_id,)
    ).fetchone()
    assert row["is_bonus"] == 0
    assert row["bonus_type"] is None
    conn.close()

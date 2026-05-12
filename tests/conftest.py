"""Shared pytest fixtures + test helpers for student-planner tests."""
from __future__ import annotations

import sqlite3

import color_logger
import pytest


@pytest.fixture(autouse=True)
def _reset_color_logger() -> None:
    # Drop any cached default logger so a test that calls init() with a
    # non-default mode/theme can't leak that config into the next test.
    color_logger.shutdown()


def insert_class_with_catalog(
    conn: sqlite3.Connection,
    *,
    school_id: int,
    code: str,
    name: str,
    credits: int = 3,
    status: str = "in_progress",
    grading_mode: str = "raw_points",
    final_grade: str | None = None,
    semester: str | None = None,
    semester_year: int | None = None,
    semester_season: str | None = None,
    instructor: str | None = None,
    notes: str | None = None,
) -> int:
    """Test helper: insert a class with catalog backing.

    Per ADR-034 (schema v11), `classes.code` is gone — the SUBJECT NUMBER
    pair lives on a `course_catalog` row and `classes.catalog_course_id`
    points at it. This helper takes the legacy `code` form ("CSC 150") and
    auto-creates the subject + catalog stub if missing, then INSERTs a
    matching class. Returns the new `classes.id`.

    Per ADR-035 (schema v12), the semester is now stored as
    `(semester_year, semester_season)`. This helper accepts either:
      - the legacy free-text `semester="Fall 2024"` form (parsed via
        `db._parse_semester`, same as the v12 migration); convenient for
        existing tests during the migration crossover.
      - the structured `semester_year=2024, semester_season="Fall"` form.

    Usage:
        class_id = insert_class_with_catalog(
            conn, school_id=school_id, code="CSC 150", name="Intro CS"
        )
    """
    # Resolve semester: structured kwargs win over the parsed free-text
    # `semester` if both are provided.
    if semester_year is None and semester_season is None and semester is not None:
        from student_planner.db import _parse_semester
        result = _parse_semester(semester)
        if result is not None:
            semester_year, semester_season = result
    parts = code.strip().split(maxsplit=1)
    if len(parts) != 2:
        raise ValueError(
            f"insert_class_with_catalog: code {code!r} must split into subject + number"
        )
    subject_code, course_number = parts[0].upper(), parts[1]

    # Subject auto-create (per-school).
    subj_row = conn.execute(
        "SELECT id FROM subjects WHERE school_id = ? AND code = ?",
        (school_id, subject_code),
    ).fetchone()
    if subj_row is None:
        cur = conn.execute(
            "INSERT INTO subjects (school_id, code, name) VALUES (?, ?, ?)",
            (school_id, subject_code, subject_code),
        )
        subject_id = cur.lastrowid
    else:
        subject_id = subj_row["id"]

    # Catalog stub auto-create (matching credits).
    cat_row = conn.execute(
        """
        SELECT id FROM course_catalog
        WHERE school_id = ? AND subject_id = ? AND course_number = ?
        """,
        (school_id, subject_id, course_number),
    ).fetchone()
    if cat_row is None:
        cur = conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (school_id, subject_id, course_number, name, credits, credits),
        )
        catalog_course_id = cur.lastrowid
    else:
        catalog_course_id = cat_row["id"]

    cur = conn.execute(
        """
        INSERT INTO classes
            (school_id, catalog_course_id, name, semester_year, semester_season,
             credits, status, final_grade, grading_mode, notes, instructor)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            school_id, catalog_course_id, name, semester_year, semester_season,
            credits, status, final_grade, grading_mode, notes, instructor,
        ),
    )
    conn.commit()
    return cur.lastrowid

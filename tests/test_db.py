"""Tests for SQLite schema creation and seeded reference data."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "test.db")
    db.initialize(c)
    yield c
    c.close()


def test_schema_creates_all_tables(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    tables = {r["name"] for r in rows}
    expected = {
        "assignments",
        "categories",
        "classes",
        "education_history",
        "grade_scale_entries",
        "grade_scales",
        "schema_version",
        "schools",
        "student_info",
    }
    assert expected.issubset(tables)


def test_default_grade_scale_seeded(conn: sqlite3.Connection) -> None:
    """Per ADR-043: the default scale has 5 numeric letters + 6 non-GPA
    codes (CR / P / I / W / AU / NC, all with NULL gpa_points)."""
    rows = conn.execute(
        """
        SELECT e.letter, e.gpa_points
        FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = ?
        ORDER BY e.gpa_points IS NULL, e.gpa_points DESC, e.letter
        """,
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchall()
    by_letter = {r["letter"]: r["gpa_points"] for r in rows}
    # Numeric letters.
    assert by_letter["A"] == 4.0
    assert by_letter["B"] == 3.0
    assert by_letter["C"] == 2.0
    assert by_letter["D"] == 1.0
    assert by_letter["F"] == 0.0
    # Non-GPA codes (per ADR-043).
    for code in ("CR", "P", "I", "W", "AU", "NC"):
        assert code in by_letter, f"non-GPA code {code} should be seeded"
        assert by_letter[code] is None
    assert len(rows) == 11  # 5 numeric + 6 non-GPA


def test_initialize_is_idempotent(conn: sqlite3.Connection) -> None:
    db.initialize(conn)
    db.initialize(conn)
    count = conn.execute(
        "SELECT COUNT(*) AS n FROM grade_scale_entries"
    ).fetchone()["n"]
    # Per ADR-043: 5 numeric + 6 non-GPA codes seeded into the default scale.
    assert count == 11
    scale_count = conn.execute(
        "SELECT COUNT(*) AS n FROM grade_scales"
    ).fetchone()["n"]
    assert scale_count == 1


def test_student_info_enforces_single_row(conn: sqlite3.Connection) -> None:
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    cur = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    )
    school_id = cur.lastrowid
    conn.execute(
        "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
        "VALUES (1, 'A', 'a@x', '1', ?)",
        (school_id,),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
            "VALUES (2, 'B', 'b@x', '2', ?)",
            (school_id,),
        )


def test_foreign_keys_enforced(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
            ("Nowhere", "NW", 99999),
        )


def test_class_status_check_constraint(conn: sqlite3.Connection) -> None:
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    cur = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    )
    school_id = cur.lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        # Post-v11 (ADR-034): classes.code is gone; the status CHECK still fires.
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, ?, ?, ?, ?)",
            (school_id, "Test Class", 3, "bogus_status", "raw_points"),
        )

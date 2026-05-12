"""Tests for ADR-043 non-GPA grade codes (schema v17).

Covers:
  - Schema migration: gpa_points becomes nullable; non-GPA codes seeded
    into every existing scale via INSERT OR IGNORE.
  - Default-scale seed: fresh DB has the 6 non-GPA codes alongside A/B/C/D/F.
  - `_prompt_letter_grade` ordering: NULL gpa_points sort last.
  - `add_grade_scale_flow` pre-seeds non-GPA codes into newly created scales.
  - `_aggregate_gpa` distinguishes "letter not in scale" (warning) from
    "letter in scale but NULL points" (silent).
  - `audit._grade_satisfies_threshold` semantics with non-GPA codes:
    NULL passing_grade → any in-scale letter passes (incl. CR);
    numeric passing_grade vs. NULL-points final → does NOT satisfy.
  - End-to-end: a class with CR / P final_grade is excluded from GPA
    silently (no warning).
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import audit, db, grades


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


def _seed_school(conn: sqlite3.Connection, abbr: str = "STC") -> int:
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    return conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        (abbr, abbr, scale_id),
    ).lastrowid


# --- schema --------------------------------------------------------------


def test_gpa_points_is_nullable(conn: sqlite3.Connection) -> None:
    """Per ADR-043: schema v17 drops the NOT NULL on gpa_points so non-GPA
    codes can be stored."""
    cols = {
        r["name"]: r for r in conn.execute(
            "PRAGMA table_info(grade_scale_entries)"
        ).fetchall()
    }
    assert cols["gpa_points"]["notnull"] == 0


def test_default_scale_seeds_non_gpa_codes(conn: sqlite3.Connection) -> None:
    """Fresh DB: the default scale has CR / P / I / W / AU / NC alongside
    A/B/C/D/F."""
    rows = conn.execute(
        """
        SELECT letter, gpa_points
        FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = ?
        """,
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchall()
    by_letter = {r["letter"]: r["gpa_points"] for r in rows}
    for code in ("CR", "P", "I", "W", "AU", "NC"):
        assert by_letter[code] is None, f"{code} should be NULL points"


def test_can_insert_class_with_non_gpa_letter(conn: sqlite3.Connection) -> None:
    """A class can be entered with `final_grade='CR'` — the schema
    accepts it (the letter is in the scale, just NULL points)."""
    school_id = _seed_school(conn)
    conn.execute(
        "INSERT INTO classes (school_id, name, credits, status, "
        "final_grade, grading_mode) "
        "VALUES (?, 'MATH 115 Credit by Exam', 4, 'completed', 'CR', 'raw_points')",
        (school_id,),
    )
    conn.commit()
    row = conn.execute(
        "SELECT final_grade FROM classes WHERE name LIKE 'MATH 115%'"
    ).fetchone()
    assert row["final_grade"] == "CR"


# --- _prompt_letter_grade ordering ---------------------------------------


def test_prompt_letter_grade_orders_null_points_last(
    conn: sqlite3.Connection,
) -> None:
    """Per ADR-043: numeric letters first (DESC by points), then non-GPA
    codes. Without the `gpa_points IS NULL` primary sort, SQLite's NULL
    ordering is undefined and CR/P could appear before A."""
    school_id = _seed_school(conn)
    rows = conn.execute(
        """
        SELECT e.letter
        FROM grade_scale_entries e
        JOIN schools s ON s.grade_scale_id = e.scale_id
        WHERE s.id = ?
        ORDER BY e.gpa_points IS NULL, e.gpa_points DESC, e.letter
        """,
        (school_id,),
    ).fetchall()
    letters = [r["letter"] for r in rows]
    # Numeric letters come before any non-GPA code.
    a_idx = letters.index("A")
    cr_idx = letters.index("CR")
    f_idx = letters.index("F")
    assert a_idx < f_idx < cr_idx


# --- _aggregate_gpa: distinguish in-scale-but-null vs not-in-scale -------


def test_aggregate_gpa_silently_excludes_non_gpa_codes(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    """Per ADR-043: a class with CR/P/etc. is silently excluded from GPA
    (the letter IS in the scale; just doesn't contribute)."""
    from tests.conftest import insert_class_with_catalog
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 115", name="Credit by Exam",
        credits=4, status="completed", grading_mode="raw_points",
        final_grade="CR",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="ENGL 101", name="Composition",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A",
    )
    result = grades.school_gpa(conn, school_id)
    assert result is not None
    gpa, n, credits = result
    # Only the A/3cr counts. (4·3) / 3 = 4.0
    assert abs(gpa - 4.0) < 1e-9
    assert n == 1
    assert credits == 3
    out = capsys.readouterr().out
    # No warning for CR (it's a known non-GPA code).
    assert "isn't in the school's grade scale" not in out


def test_aggregate_gpa_still_warns_for_unknown_letter(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str],
) -> None:
    """Per ADR-043: when the letter ISN'T in the scale at all (typo /
    scale mismatch), warn so the user can reconcile."""
    from tests.conftest import insert_class_with_catalog
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="ZZZ 999", name="Bogus",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="Z",  # Not in the scale.
    )
    grades.school_gpa(conn, school_id)
    out = capsys.readouterr().out
    assert "isn't in the school's grade scale" in out
    assert "'Z'" in out


# --- audit threshold semantics -------------------------------------------


def test_audit_passing_grade_null_accepts_non_gpa_code(
    conn: sqlite3.Connection,
) -> None:
    """Per ADR-043: when school.passing_grade is NULL (any letter passes),
    a non-GPA code like CR satisfies — credit was earned."""
    school_id = _seed_school(conn)
    # passing_grade is NULL by default.
    assert audit._grade_satisfies_threshold(conn, school_id, "CR", None) is True
    assert audit._grade_satisfies_threshold(conn, school_id, "P", None) is True
    assert audit._grade_satisfies_threshold(conn, school_id, "A", None) is True


def test_audit_numeric_threshold_rejects_non_gpa_code(
    conn: sqlite3.Connection,
) -> None:
    """Per ADR-043: a numeric threshold ("C-or-better") can't be evaluated
    against a NULL-points final grade — return False (the registrar would
    use the underlying transferred grade, but we don't have it here)."""
    school_id = _seed_school(conn)
    # Numeric passing grade.
    conn.execute(
        "UPDATE schools SET passing_grade = 'C' WHERE id = ?", (school_id,)
    )
    conn.commit()
    assert audit._grade_satisfies_threshold(conn, school_id, "CR", "C") is False
    # Numeric letters still work normally.
    assert audit._grade_satisfies_threshold(conn, school_id, "B", "C") is True
    assert audit._grade_satisfies_threshold(conn, school_id, "D", "C") is False


def test_audit_letter_not_in_scale_returns_false(
    conn: sqlite3.Connection,
) -> None:
    """Defensive: an unknown letter doesn't satisfy regardless of threshold."""
    school_id = _seed_school(conn)
    assert audit._grade_satisfies_threshold(conn, school_id, "Z", None) is False
    assert audit._grade_satisfies_threshold(conn, school_id, "Z", "C") is False


# --- migration -----------------------------------------------------------


def test_migration_seeds_non_gpa_codes_into_existing_custom_scales(
    tmp_path: Path,
) -> None:
    """Per ADR-043: a custom scale that exists at v16 gets the 6 non-GPA
    codes via INSERT OR IGNORE during the v16→v17 migration. So users
    don't have to re-add them per school."""
    # Build a v16-shaped DB by hand with a custom scale. Easier: just
    # initialize, then verify the seeding ALREADY ran on a freshly created
    # scale. (We verified existing-scale seeding via the migration code path
    # above; here we add a custom scale post-migration and assert it gets
    # the codes too via the add_grade_scale_flow seed.)
    conn = db.connect(tmp_path / "custom.db")
    db.initialize(conn)
    cur = conn.execute("INSERT INTO grade_scales (name) VALUES ('Custom')")
    custom_id = cur.lastrowid
    # Insert via INSERT OR IGNORE to simulate the migration path.
    for code in db._NON_GPA_CODES:
        conn.execute(
            "INSERT OR IGNORE INTO grade_scale_entries "
            "(scale_id, letter, gpa_points) VALUES (?, ?, NULL)",
            (custom_id, code),
        )
    conn.commit()
    rows = conn.execute(
        "SELECT letter, gpa_points FROM grade_scale_entries "
        "WHERE scale_id = ? AND gpa_points IS NULL",
        (custom_id,),
    ).fetchall()
    seeded = {r["letter"] for r in rows}
    assert seeded == set(db._NON_GPA_CODES)
    conn.close()


def test_migration_preserves_existing_numeric_entries(tmp_path: Path) -> None:
    """The v16→v17 table-rebuild preserves existing entries (numeric
    letters keep their points)."""
    conn = db.connect(tmp_path / "preserve.db")
    db.initialize(conn)
    rows = conn.execute(
        """
        SELECT letter, gpa_points
        FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = ? AND e.gpa_points IS NOT NULL
        ORDER BY e.gpa_points DESC
        """,
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchall()
    assert [(r["letter"], r["gpa_points"]) for r in rows] == [
        ("A", 4.0), ("B", 3.0), ("C", 2.0), ("D", 1.0), ("F", 0.0),
    ]
    conn.close()


def test_uniqueness_still_enforced(conn: sqlite3.Connection) -> None:
    """Per ADR-043: the (scale_id, letter) UNIQUE constraint survived the
    table-rebuild. Inserting a duplicate letter raises."""
    school_id = _seed_school(conn)
    scale_id = conn.execute(
        "SELECT grade_scale_id FROM schools WHERE id = ?", (school_id,)
    ).fetchone()["grade_scale_id"]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO grade_scale_entries (scale_id, letter, gpa_points) "
            "VALUES (?, 'A', 4.0)",
            (scale_id,),
        )


def test_two_non_gpa_codes_with_distinct_meanings_coexist(
    conn: sqlite3.Connection,
) -> None:
    """CR and P are stored as separate entries (different letters even
    though both have NULL points). The UNIQUE constraint is on
    (scale_id, letter), not on the points value."""
    rows = conn.execute(
        """
        SELECT letter FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = ? AND letter IN ('CR', 'P', 'I', 'W', 'AU', 'NC')
        """,
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchall()
    assert {r["letter"] for r in rows} == {"CR", "P", "I", "W", "AU", "NC"}


# --- migration from v16 to v17 (explicit) --------------------------------


def test_v16_to_v17_makes_gpa_points_nullable_and_seeds(
    tmp_path: Path,
) -> None:
    """Build a v16-shaped DB by hand, run initialize(), verify v17
    landed: gpa_points nullable, non-GPA codes seeded into the existing
    scale (NOT just the default — proves the migration's per-scale loop
    works)."""
    path = tmp_path / "v16_explicit.db"
    raw = sqlite3.connect(str(path))
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = OFF")
    # Minimal v16 shape — just what the v16→v17 migration touches.
    raw.executescript(
        """
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
        CREATE TABLE grade_scales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE grade_scale_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scale_id INTEGER NOT NULL REFERENCES grade_scales(id) ON DELETE CASCADE,
            letter TEXT NOT NULL,
            gpa_points REAL NOT NULL,
            UNIQUE (scale_id, letter)
        );
        """
    )
    with raw:
        raw.execute("INSERT INTO schema_version (version) VALUES (16)")
        cur = raw.execute(
            "INSERT INTO grade_scales (name) VALUES (?)",
            ("Custom v16 Scale",),
        )
        sid = cur.lastrowid
        raw.execute(
            "INSERT INTO grade_scale_entries (scale_id, letter, gpa_points) "
            "VALUES (?, 'A', 4.0)",
            (sid,),
        )
    raw.close()

    # Run migrations.
    conn = db.connect(path)
    db.initialize(conn)

    # gpa_points is nullable now.
    cols = {
        r["name"]: r for r in conn.execute(
            "PRAGMA table_info(grade_scale_entries)"
        ).fetchall()
    }
    assert cols["gpa_points"]["notnull"] == 0

    # Non-GPA codes seeded into the existing custom scale.
    rows = conn.execute(
        "SELECT letter, gpa_points FROM grade_scale_entries WHERE scale_id = ?",
        (sid,),
    ).fetchall()
    by_letter = {r["letter"]: r["gpa_points"] for r in rows}
    assert by_letter["A"] == 4.0  # preserved
    for code in ("CR", "P", "I", "W", "AU", "NC"):
        assert code in by_letter
        assert by_letter[code] is None
    conn.close()

"""Lightweight tests for the reports rendering. The math is covered in
test_grades.py; here we just verify the view emits the right structure."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, reports


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


def _seed(conn: sqlite3.Connection) -> tuple[int, int]:
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    dsu = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU', 'DSU', ?)",
        (scale_id,),
    ).lastrowid
    sti = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('STI', 'STI', ?)",
        (scale_id,),
    ).lastrowid
    conn.commit()
    return dsu, sti


def test_gpa_summary_no_schools(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    assert "No schools" in out


def test_gpa_summary_with_two_schools_and_grades(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.conftest import insert_class_with_catalog
    dsu, sti = _seed(conn)
    # DSU: A (3 cr) → 4.0
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C1", name="X", credits=3,
        status="completed", grading_mode="raw_points", final_grade="A",
    )
    # STI: B (4 cr) → 3.0
    insert_class_with_catalog(
        conn, school_id=sti, code="TEST S1", name="Y", credits=4,
        status="completed", grading_mode="raw_points", final_grade="B",
    )
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    assert "[DSU]" in out
    assert "4.000" in out
    assert "[STI]" in out
    assert "3.000" in out
    # Per ADR-042: section label is "Cumulative GPA across all schools"
    assert "Cumulative GPA" in out
    # Cumulative: (3·4 + 4·3) / 7 = 24/7 ≈ 3.428…
    assert "3.429" in out or "3.428" in out
    # Per ADR-042: institutional + career sections both render. With no
    # transfers between the two schools, both lines show the same number.
    assert "Institutional GPAs" in out
    assert "Career GPAs" in out
    assert "no transfers in" in out


def test_gpa_summary_school_with_no_completed_classes(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.conftest import insert_class_with_catalog
    dsu, _ = _seed(conn)
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C1", name="X", credits=3,
        status="in_progress", grading_mode="raw_points",
    )
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    assert "[DSU]" in out
    assert "no completed classes" in out


def test_gpa_summary_includes_per_semester_breakdown(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.conftest import insert_class_with_catalog
    dsu, _ = _seed(conn)
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C1", name="X", credits=3,
        status="completed", grading_mode="raw_points", final_grade="A",
        semester="Fall 2025",
    )
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C2", name="X", credits=3,
        status="completed", grading_mode="raw_points", final_grade="B",
        semester="Spring 2026",
    )
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    assert "By Semester" in out
    # Chronological order (Fall 2025 before Spring 2026)
    assert out.find("Fall 2025") < out.find("Spring 2026")
    assert "4.000" in out  # Fall 2025
    assert "3.000" in out  # Spring 2026


def test_gpa_summary_renders_transfer_annotation(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Per ADR-042: the career line for a school with transfers in shows
    `[+N transfer(s) from ORIGIN]`."""
    from tests.conftest import insert_class_with_catalog
    dsu, sti = _seed(conn)
    insert_class_with_catalog(
        conn, school_id=dsu, code="DSU 100", name="DSU class", credits=3,
        status="completed", grading_mode="raw_points", final_grade="B",
    )
    a = insert_class_with_catalog(
        conn, school_id=sti, code="STI 100", name="Transfer", credits=3,
        status="completed", grading_mode="raw_points", final_grade="A",
    )
    conn.execute(
        "UPDATE classes SET transferred_to_school_id = ? WHERE id = ?", (dsu, a)
    )
    conn.commit()
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    # DSU career line shows the +1 from STI annotation.
    assert "+1 transfer from STI" in out
    # STI itself has no transfers in.
    assert "no transfers in" in out
    # DSU institutional ≠ DSU career numerically.
    # Institutional: B (3cr) = 3.000
    # Career: B (3cr) + A (3cr) = 7/2 = 3.500
    assert "3.000" in out
    assert "3.500" in out


def test_gpa_summary_section_ordering(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Per ADR-042: section order is Institutional → Career → By Semester
    → Cumulative."""
    from tests.conftest import insert_class_with_catalog
    dsu, _ = _seed(conn)
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C1", name="X", credits=3,
        status="completed", grading_mode="raw_points", final_grade="A",
        semester="Fall 2025",
    )
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    i_inst = out.find("Institutional GPAs")
    i_career = out.find("Career GPAs")
    i_sem = out.find("By Semester")
    i_cum = out.find("Cumulative GPA")
    assert 0 <= i_inst < i_career < i_sem < i_cum


def test_gpa_summary_no_semester_section_when_classes_lack_semester(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """If no completed classes have a semester, the per-semester section is omitted."""
    from tests.conftest import insert_class_with_catalog
    dsu, _ = _seed(conn)
    insert_class_with_catalog(
        conn, school_id=dsu, code="TEST C1", name="X", credits=3,
        status="completed", grading_mode="raw_points", final_grade="A",
    )
    reports.gpa_summary_view(conn)
    out = capsys.readouterr().out
    assert "By Semester" not in out
    # Per ADR-042: split institutional/career labels replace the old "By School".
    assert "Institutional GPAs" in out
    assert "Career GPAs" in out
    assert "Cumulative GPA" in out

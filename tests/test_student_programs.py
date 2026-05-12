"""Tests for the student_programs junction (per ADR-045) and the
type-based grouping introduced in ADR-048 step 5.

Coverage:
  - Schema migration: `student_programs` table appears (added in v19;
    rebuilt without `role` in v20). Default-empty. Explicit v19→v20 wipe
    + column-drop coverage lives in test_migration.py.
  - `manage_assigned_programs_flow` happy-path actions: list, assign,
    remove.
  - `assign_program_flow` excludes already-assigned programs.
  - `assign_program_flow` refuses up-front when no schools have any
    unassigned programs.
  - UNIQUE(program_id) constraint at the DB layer.
  - `list_assigned_programs_view` groups by `programs.type` in the
    canonical render order (Major → Specialization → Minor →
    Certification → Gen-Ed → Other), and annotates specialization rows
    with their parent major's name.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, student_info


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


# --- shared fixture ----------------------------------------------------------


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, dict[str, int]]]:
    """Initialize a fresh DB with two schools, two programs at school A,
    one program at school B. Insert the obligatory student_info row.

    Per ADR-048: program type is set explicitly per program (not via the
    DEFAULT 'major'). prog_a1 is a major, prog_a2 is a gen-ed, prog_b1 is
    a certification — covers three render-order buckets.
    """
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_a = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) "
        "VALUES ('Dakota State', 'DSU', ?)",
        (scale_id,),
    ).lastrowid
    school_b = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) "
        "VALUES ('South Texas', 'STC', ?)",
        (scale_id,),
    ).lastrowid
    c.execute(
        """
        INSERT INTO student_info (id, name, email, student_id, current_school_id)
        VALUES (1, 'Eric', 'eric@example.com', 'E1', ?)
        """,
        (school_a,),
    )
    prog_a1 = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'BS Computer Science', 'major')",
        (school_a,),
    ).lastrowid
    prog_a2 = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'GenEd Goal 1', 'gen_ed')",
        (school_a,),
    ).lastrowid
    prog_b1 = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'AS Welding', 'certification')",
        (school_b,),
    ).lastrowid
    c.commit()
    yield c, {
        "school_a": school_a,
        "school_b": school_b,
        "prog_a1": prog_a1,
        "prog_a2": prog_a2,
        "prog_b1": prog_b1,
    }
    c.close()


# --- schema migration --------------------------------------------------------


def test_student_programs_table_default_empty(tmp_path: Path) -> None:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    rows = c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='student_programs'"
    ).fetchall()
    assert len(rows) == 1
    count = c.execute("SELECT COUNT(*) FROM student_programs").fetchone()[0]
    assert count == 0
    # Per ADR-048 the v20 rebuild drops `role` — the column should not exist.
    cols = {row["name"] for row in c.execute("PRAGMA table_info(student_programs)").fetchall()}
    assert "role" not in cols
    assert "program_id" in cols
    c.close()


# --- DB-level UNIQUE constraint ---------------------------------------------


def test_unique_program_id_blocks_duplicate_assignment(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a1"],),
    )
    c.commit()
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(
            "INSERT INTO student_programs (program_id) VALUES (?)",
            (ids["prog_a1"],),
        )


# --- assign_program_flow -----------------------------------------------------


def test_assign_program_flow_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Pick school A → pick BS-CS → row inserted. No role prompt under ADR-048."""
    c, ids = ctx
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "1"])
    )
    student_info.assign_program_flow(c)
    rows = c.execute(
        "SELECT program_id FROM student_programs"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["program_id"] == ids["prog_a1"]


def test_assign_program_flow_excludes_already_assigned(
    monkeypatch: pytest.MonkeyPatch,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """After assigning prog_a1, a subsequent assign at school A should
    only see prog_a2 in the program picker."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a1"],),
    )
    c.commit()
    # School A, then *only* prog_a2 should be option 1.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "1"])
    )
    student_info.assign_program_flow(c)
    rows = c.execute(
        "SELECT program_id FROM student_programs ORDER BY id"
    ).fetchall()
    assert [r["program_id"] for r in rows] == [ids["prog_a1"], ids["prog_a2"]]


def test_assign_program_flow_refuses_when_nothing_unassigned(
    monkeypatch: pytest.MonkeyPatch,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    for pid in (ids["prog_a1"], ids["prog_a2"], ids["prog_b1"]):
        c.execute(
            "INSERT INTO student_programs (program_id) VALUES (?)",
            (pid,),
        )
    c.commit()
    # Should refuse without prompting; empty queue would assert if hit.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.assign_program_flow(c)
    count = c.execute("SELECT COUNT(*) FROM student_programs").fetchone()[0]
    assert count == 3


def test_assign_program_flow_surfaces_type_label_in_picker(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048: the program picker labels each option with its type so
    the user knows what they're committing to. School A only has BS-CS
    (Major) and GenEd Goal 1 (Gen-Ed)."""
    c, _ = ctx
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "1"])
    )
    student_info.assign_program_flow(c)
    out = capsys.readouterr().out
    assert "[Major]" in out
    # Success message also surfaces the type label.
    assert "Major" in out
    assert "BS Computer Science" in out


# --- remove_program_assignment_flow -----------------------------------------


def test_remove_program_assignment_flow_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a1"],),
    )
    c.commit()
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "y"])
    )
    student_info.remove_program_assignment_flow(c)
    count = c.execute("SELECT COUNT(*) FROM student_programs").fetchone()[0]
    assert count == 0


def test_remove_program_assignment_flow_empty_state(
    monkeypatch: pytest.MonkeyPatch,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, _ = ctx
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.remove_program_assignment_flow(c)


def test_remove_program_assignment_flow_shows_type_label(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """The remove picker annotates each row with its program's type label
    so the user can disambiguate without flipping back to List."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a1"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a2"],),
    )
    c.commit()
    # User backs out of the picker (option 0 / cancel via empty pick).
    # We just need the menu to render.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "n"])
    )
    student_info.remove_program_assignment_flow(c)
    out = capsys.readouterr().out
    assert "Major" in out
    assert "Gen-Ed" in out


# --- list_assigned_programs_view --------------------------------------------


def test_list_assigned_programs_view_groups_by_type(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048: grouping is by `programs.type`, not by a per-assignment
    role column. Section header uses the canonical type label pluralized."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a1"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a2"],),
    )
    c.commit()
    student_info.list_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "Majors:" in out
    assert "Gen-Eds:" in out
    assert "BS Computer Science" in out
    assert "GenEd Goal 1" in out


def test_list_assigned_programs_view_empty(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, _ = ctx
    student_info.list_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "No programs assigned" in out


def test_list_assigned_programs_view_specialization_section_with_parent(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048 § Locked answers Q1: specializations render in their own
    section (between Majors and Minors) with parent-major name annotated.
    """
    c, ids = ctx
    spec_id = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS – Software Engineering', 'specialization', ?)",
        (ids["school_a"], ids["prog_a1"]),
    ).lastrowid
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["prog_a1"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (spec_id,),
    )
    c.commit()
    student_info.list_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "Majors:" in out
    assert "Specializations:" in out
    assert "CS – Software Engineering" in out
    assert "specialization of BS Computer Science" in out
    # Major section appears before Specialization section in the canonical order.
    assert out.index("Majors:") < out.index("Specializations:")


def test_list_assigned_programs_view_canonical_render_order(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Render order: major → specialization → minor → certification → gen_ed → other."""
    c, ids = ctx
    minor_id = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'Math Minor', 'minor')",
        (ids["school_a"],),
    ).lastrowid
    other_id = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'Honors Track', 'other')",
        (ids["school_a"],),
    ).lastrowid
    spec_id = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS – AI', 'specialization', ?)",
        (ids["school_a"], ids["prog_a1"]),
    ).lastrowid
    for pid in (
        ids["prog_a1"],   # major
        ids["prog_a2"],   # gen_ed
        ids["prog_b1"],   # certification
        minor_id,
        other_id,
        spec_id,
    ):
        c.execute(
            "INSERT INTO student_programs (program_id) VALUES (?)",
            (pid,),
        )
    c.commit()
    student_info.list_assigned_programs_view(c)
    out = capsys.readouterr().out
    # Verify all six section headers present in canonical order.
    expected = [
        "Majors:",
        "Specializations:",
        "Minors:",
        "Certifications:",
        "Gen-Eds:",
        "Others:",
    ]
    indices = [out.index(label) for label in expected]
    assert indices == sorted(indices), (
        f"Sections out of order: got {list(zip(expected, indices))}"
    )

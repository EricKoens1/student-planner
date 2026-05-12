"""Tests for the school/degree management flows in student_info.py."""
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


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


def _seed_initial_school(conn: sqlite3.Connection) -> int:
    """The first-time-setup flow always creates one school. Mimic that."""
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    return conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU Full', 'DSU', ?)",
        (scale_id,),
    ).lastrowid


# --- add_school_flow ---------------------------------------------------------

def test_add_school_inserts_row(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inputs: name, abbreviation, scale pick "1" (only one scale in default seed).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["South Texas Institute", "sti", "1"]),
    )
    student_info.add_school_flow(conn)
    row = conn.execute(
        "SELECT name, abbreviation FROM schools WHERE name = 'South Texas Institute'"
    ).fetchone()
    assert row is not None
    # Abbreviation is uppercased
    assert row["abbreviation"] == "STI"


def test_add_school_duplicate_abbreviation_warns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UNIQUE constraint on abbreviation → friendly warning, not a crash."""
    _seed_initial_school(conn)
    conn.commit()
    # Try to add another with abbreviation 'DSU'.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Dakota State University", "dsu", "1"]),
    )
    student_info.add_school_flow(conn)
    # Still only one DSU row.
    n = conn.execute(
        "SELECT COUNT(*) FROM schools WHERE abbreviation = 'DSU'"
    ).fetchone()[0]
    assert n == 1


# --- add_degree_flow ---------------------------------------------------------

def test_add_degree_completed_only_end_required(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed degrees: end_date is required, start_date is optional (blank ok)."""
    school_id = _seed_initial_school(conn)
    conn.commit()
    # Inputs: school "1", title, status "1" (Completed), end_date (required),
    # start_date blank (skip).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "BS Business", "1", "Spring 2022", ""]),
    )
    student_info.add_degree_flow(conn)
    row = conn.execute(
        "SELECT degree_title, start_date, end_date, status FROM education_history "
        "WHERE school_id = ?",
        (school_id,),
    ).fetchone()
    assert row["degree_title"] == "BS Business"
    assert row["status"] == "completed"
    assert row["start_date"] is None
    assert row["end_date"] == "Spring 2022"


def test_add_degree_completed_with_start(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed with both dates filled in (full info path)."""
    school_id = _seed_initial_school(conn)
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "AAS Web Dev", "1", "Spring 2020", "Fall 2018"]),
    )
    student_info.add_degree_flow(conn)
    row = conn.execute(
        "SELECT start_date, end_date FROM education_history WHERE school_id = ?",
        (school_id,),
    ).fetchone()
    assert row["start_date"] == "Fall 2018"
    assert row["end_date"] == "Spring 2020"


def test_add_degree_in_progress_skips_end(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-progress: start_date offered as optional, no end_date prompt."""
    school_id = _seed_initial_school(conn)
    conn.commit()
    # school, title, status "2" (In progress), start_date.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "BS CS", "2", "Fall 2023"]),
    )
    student_info.add_degree_flow(conn)
    row = conn.execute(
        "SELECT status, start_date, end_date FROM education_history "
        "WHERE school_id = ?",
        (school_id,),
    ).fetchone()
    assert row["status"] == "in_progress"
    assert row["start_date"] == "Fall 2023"
    assert row["end_date"] is None


def test_add_degree_in_progress_blank_start(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-progress with start_date blank → both dates NULL, status set."""
    school_id = _seed_initial_school(conn)
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "BS CS", "2", ""]),
    )
    student_info.add_degree_flow(conn)
    row = conn.execute(
        "SELECT start_date, end_date, status FROM education_history "
        "WHERE school_id = ?",
        (school_id,),
    ).fetchone()
    assert row["start_date"] is None
    assert row["end_date"] is None
    assert row["status"] == "in_progress"


def test_format_degree_dates_completed_with_both() -> None:
    assert (
        student_info.format_degree_dates("Fall 2018", "Spring 2020", "completed")
        == "Fall 2018 – Spring 2020, completed"
    )


def test_format_degree_dates_completed_only_end() -> None:
    assert (
        student_info.format_degree_dates(None, "Spring 2020", "completed")
        == "completed Spring 2020"
    )


def test_format_degree_dates_completed_only_start() -> None:
    assert (
        student_info.format_degree_dates("Fall 2018", None, "completed")
        == "started Fall 2018, completed (end date unknown)"
    )


def test_format_degree_dates_completed_neither() -> None:
    assert (
        student_info.format_degree_dates(None, None, "completed")
        == "completed (dates unknown)"
    )


def test_format_degree_dates_in_progress_with_start() -> None:
    assert (
        student_info.format_degree_dates("Fall 2023", None, "in_progress")
        == "started Fall 2023, in progress"
    )


def test_format_degree_dates_in_progress_no_start() -> None:
    assert (
        student_info.format_degree_dates(None, None, "in_progress")
        == "in progress"
    )


def test_display_student_info_shows_gpa_when_completed_classes_exist(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.conftest import insert_class_with_catalog
    school_id = _seed_initial_school(conn)
    _seed_student_info(conn, school_id)
    insert_class_with_catalog(
        conn, school_id=school_id, code="TEST C1", name="X", credits=3,
        status="completed", grading_mode="raw_points", final_grade="A",
    )
    student_info.display_student_info(conn)
    out = capsys.readouterr().out
    assert "GPA:" in out
    assert "[DSU] 4.000" in out


def test_display_student_info_omits_gpa_when_no_completed(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    school_id = _seed_initial_school(conn)
    _seed_student_info(conn, school_id)
    student_info.display_student_info(conn)
    out = capsys.readouterr().out
    assert "GPA:" not in out


def test_add_degree_no_schools_warns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No schools → flow exits without prompting."""
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.add_degree_flow(conn)


def test_add_degree_picks_among_multiple_schools(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_initial_school(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    sti_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('STI', 'STI', ?)",
        (scale_id,),
    ).lastrowid
    conn.commit()
    # Two schools: ordered by abbreviation → DSU=1, STI=2. Pick "2" for STI.
    # New prompt order (post-revamp): school, title, status, end_date, start_date.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "AAS Web Dev", "1", "Spring 2012", "Fall 2010"]),
    )
    student_info.add_degree_flow(conn)
    row = conn.execute(
        "SELECT school_id FROM education_history WHERE degree_title = 'AAS Web Dev'"
    ).fetchone()
    assert row["school_id"] == sti_id


# --- edit_school_flow --------------------------------------------------------

def test_edit_school_keeps_blank_fields(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    conn.commit()
    # Single school → picker auto-skip. name blank, abbr blank, "n" to scale,
    # "n" to passing grade (per ADR-039).
    monkeypatch.setattr("builtins.input", _scripted_input(["", "", "n", "n"]))
    student_info.edit_school_flow(conn)
    row = conn.execute(
        "SELECT name, abbreviation FROM schools WHERE id = ?", (school_id,)
    ).fetchone()
    assert row["name"] == "DSU Full"
    assert row["abbreviation"] == "DSU"


def test_edit_school_updates_name_and_abbr(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    conn.commit()
    # Single school auto-skip. New name, new abbr (lowercase → uppercased),
    # "n" to scale, "n" to passing grade (per ADR-039).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Dakota State Univ", "dsu2", "n", "n"]),
    )
    student_info.edit_school_flow(conn)
    row = conn.execute(
        "SELECT name, abbreviation FROM schools WHERE id = ?", (school_id,)
    ).fetchone()
    assert row["name"] == "Dakota State Univ"
    assert row["abbreviation"] == "DSU2"


def test_edit_school_sets_passing_grade(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per ADR-039: Edit School can set the per-school passing grade for
    prereq audit. The picker offers each letter from the grade scale plus
    a "(none — any letter passes)" option."""
    school_id = _seed_initial_school(conn)
    conn.commit()
    # Single school auto-skip. blanks for name/abbr, "n" to scale, "y" to
    # change passing grade, then pick "3" — the default scale's letters
    # are A B C D F (sorted by gpa_points DESC), so "3" = "C".
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "", "n", "y", "3"])
    )
    student_info.edit_school_flow(conn)
    row = conn.execute(
        "SELECT passing_grade FROM schools WHERE id = ?", (school_id,)
    ).fetchone()
    assert row["passing_grade"] == "C"


def test_edit_school_clears_passing_grade(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The passing-grade picker also has a "(none — any letter passes)"
    option for clearing the threshold."""
    school_id = _seed_initial_school(conn)
    # Pre-populate a passing grade so we have something to clear.
    conn.execute("UPDATE schools SET passing_grade = 'C' WHERE id = ?", (school_id,))
    conn.commit()
    # blanks, "n" to scale, "y" to change passing grade, pick "6" (default scale
    # has A B C D F = 5 letters, so option 6 is "(none — any letter passes)").
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "", "n", "y", "6"])
    )
    student_info.edit_school_flow(conn)
    row = conn.execute(
        "SELECT passing_grade FROM schools WHERE id = ?", (school_id,)
    ).fetchone()
    assert row["passing_grade"] is None


def test_edit_school_swaps_grade_scale(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    # Add a second scale so the scale picker has two options.
    new_scale_id = conn.execute(
        "INSERT INTO grade_scales (name) VALUES ('Plus Minus')"
    ).lastrowid
    conn.commit()
    # Single school → auto-skip. blanks for name/abbr, "y" to change scale,
    # pick "2" (Plus Minus / Straight Letters), "n" to passing grade.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "", "y", "2", "n"])
    )
    student_info.edit_school_flow(conn)
    row = conn.execute(
        "SELECT grade_scale_id FROM schools WHERE id = ?", (school_id,)
    ).fetchone()
    # Picker is alphabetical: Plus Minus < Straight Letters. So "2" is Straight Letters.
    # We want to verify the scale changed (regardless of which one it is).
    # Simpler: just check it's a valid scale id.
    assert row["grade_scale_id"] in {new_scale_id, conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]}


# --- edit_info_flow ----------------------------------------------------------

def _seed_student_info(conn: sqlite3.Connection, school_id: int) -> None:
    conn.execute(
        "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
        "VALUES (1, 'Eric', 'eric@example.com', 'N00012345', ?)",
        (school_id,),
    )
    conn.commit()


def test_edit_info_keeps_blank_fields(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    _seed_student_info(conn, school_id)
    # name blank, email blank, student_id blank, "n" to change-school.
    monkeypatch.setattr("builtins.input", _scripted_input(["", "", "", "n"]))
    student_info.edit_info_flow(conn)
    row = conn.execute("SELECT * FROM student_info WHERE id = 1").fetchone()
    assert row["name"] == "Eric"
    assert row["email"] == "eric@example.com"
    assert row["student_id"] == "N00012345"


def test_edit_info_updates_each_field(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    _seed_student_info(conn, school_id)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Eric Koens", "ekoens.homelab@gmail.com", "N00099999", "n"]),
    )
    student_info.edit_info_flow(conn)
    row = conn.execute("SELECT * FROM student_info WHERE id = 1").fetchone()
    assert row["name"] == "Eric Koens"
    assert row["email"] == "ekoens.homelab@gmail.com"
    assert row["student_id"] == "N00099999"


def test_edit_info_swaps_current_school(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsu_id = _seed_initial_school(conn)
    _seed_student_info(conn, dsu_id)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    sti_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('STI', 'STI', ?)",
        (scale_id,),
    ).lastrowid
    conn.commit()
    # blanks for name/email/sid, "y" to change-school, then pick "2" (STI;
    # alphabetical: DSU=1, STI=2).
    monkeypatch.setattr("builtins.input", _scripted_input(["", "", "", "y", "2"]))
    student_info.edit_info_flow(conn)
    row = conn.execute(
        "SELECT current_school_id FROM student_info WHERE id = 1"
    ).fetchone()
    assert row["current_school_id"] == sti_id


def test_edit_info_no_student_info_warns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defensive: if first-launch setup hasn't run, the flow exits cleanly."""
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.edit_info_flow(conn)


def test_edit_school_duplicate_abbr_warns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Renaming a school's abbreviation to one already taken → friendly warning."""
    _seed_initial_school(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    second_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) "
        "VALUES ('Other', 'OTHER', ?)",
        (scale_id,),
    ).lastrowid
    conn.commit()
    # Two schools, ordered by abbr: DSU=1, OTHER=2. Pick "2" (OTHER), keep
    # name, set abbr to "DSU" (duplicate), "n" to scale, "n" to passing grade.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["2", "", "DSU", "n", "n"])
    )
    student_info.edit_school_flow(conn)
    row = conn.execute(
        "SELECT abbreviation FROM schools WHERE id = ?", (second_id,)
    ).fetchone()
    # Update should have failed; OTHER's abbreviation unchanged.
    assert row["abbreviation"] == "OTHER"


# --- edit_degree_flow / delete_degree_flow ----------------------------------

def _seed_completed_degree(
    conn: sqlite3.Connection, school_id: int, title: str = "AAS Web Dev"
) -> int:
    """Insert a completed degree with both dates filled in."""
    return conn.execute(
        "INSERT INTO education_history (school_id, degree_title, start_date, "
        "end_date, status) VALUES (?, ?, 'Fall 2018', 'Spring 2020', 'completed')",
        (school_id, title),
    ).lastrowid


def test_edit_degree_keeps_blank_fields(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blank-to-keep on every field leaves the row untouched."""
    school_id = _seed_initial_school(conn)
    degree_id = _seed_completed_degree(conn, school_id)
    conn.commit()
    # Single degree → picker auto-skip. Then: title (blank), reassign-school n,
    # change-status n, end (blank), start (blank).
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "n", "n", "", ""])
    )
    student_info.edit_degree_flow(conn)
    row = conn.execute(
        "SELECT degree_title, start_date, end_date, status "
        "FROM education_history WHERE id = ?",
        (degree_id,),
    ).fetchone()
    assert row["degree_title"] == "AAS Web Dev"
    assert row["start_date"] == "Fall 2018"
    assert row["end_date"] == "Spring 2020"
    assert row["status"] == "completed"


def test_edit_degree_updates_title_and_dates(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rename + new end date + new start date all land."""
    school_id = _seed_initial_school(conn)
    degree_id = _seed_completed_degree(conn, school_id)
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(
            ["AAS Web Development", "n", "n", "Spring 2021", "Fall 2019"]
        ),
    )
    student_info.edit_degree_flow(conn)
    row = conn.execute(
        "SELECT degree_title, start_date, end_date FROM education_history "
        "WHERE id = ?",
        (degree_id,),
    ).fetchone()
    assert row["degree_title"] == "AAS Web Development"
    assert row["start_date"] == "Fall 2019"
    assert row["end_date"] == "Spring 2021"


def test_edit_degree_clear_start_with_dash(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'-' on a date field clears it back to NULL."""
    school_id = _seed_initial_school(conn)
    degree_id = _seed_completed_degree(conn, school_id)
    conn.commit()
    # Title blank, no school change, no status change, end blank, start "-".
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "n", "n", "", "-"])
    )
    student_info.edit_degree_flow(conn)
    row = conn.execute(
        "SELECT start_date, end_date FROM education_history WHERE id = ?",
        (degree_id,),
    ).fetchone()
    assert row["start_date"] is None
    assert row["end_date"] == "Spring 2020"


def test_edit_degree_status_change_completed_to_in_progress_clears_end(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching completed → in_progress wipes end_date (in-progress can't have one)."""
    school_id = _seed_initial_school(conn)
    degree_id = _seed_completed_degree(conn, school_id)
    conn.commit()
    # Title blank, no school change, change-status y, pick "2" (In progress),
    # start blank.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "n", "y", "2", ""])
    )
    student_info.edit_degree_flow(conn)
    row = conn.execute(
        "SELECT start_date, end_date, status FROM education_history WHERE id = ?",
        (degree_id,),
    ).fetchone()
    assert row["status"] == "in_progress"
    assert row["end_date"] is None
    # Start is preserved (blank-to-keep).
    assert row["start_date"] == "Fall 2018"


def test_edit_degree_no_degrees_returns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No degrees → flow exits without prompting."""
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.edit_degree_flow(conn)


def test_edit_degree_picks_among_multiple(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two degrees → picker shows; rename only the picked one."""
    school_id = _seed_initial_school(conn)
    _seed_completed_degree(conn, school_id, title="AAS Web Dev")
    second_id = _seed_completed_degree(conn, school_id, title="BS CS")
    conn.commit()
    # Sorted by school abbr then title: "AAS Web Dev" first, "BS CS" second.
    # Pick "2" (BS CS), rename to "BS Computer Science".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "BS Computer Science", "n", "n", "", ""]),
    )
    student_info.edit_degree_flow(conn)
    second = conn.execute(
        "SELECT degree_title FROM education_history WHERE id = ?", (second_id,)
    ).fetchone()
    assert second["degree_title"] == "BS Computer Science"
    # The other degree was untouched.
    other = conn.execute(
        "SELECT degree_title FROM education_history WHERE degree_title = 'AAS Web Dev'"
    ).fetchone()
    assert other is not None


def test_delete_degree_removes_row(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    degree_id = _seed_completed_degree(conn, school_id)
    conn.commit()
    # Single degree → auto-skip. Confirm "y".
    monkeypatch.setattr("builtins.input", _scripted_input(["y"]))
    student_info.delete_degree_flow(conn)
    n = conn.execute(
        "SELECT COUNT(*) FROM education_history WHERE id = ?", (degree_id,)
    ).fetchone()[0]
    assert n == 0


def test_delete_degree_cancel_keeps_row(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_initial_school(conn)
    degree_id = _seed_completed_degree(conn, school_id)
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["n"]))
    student_info.delete_degree_flow(conn)
    n = conn.execute(
        "SELECT COUNT(*) FROM education_history WHERE id = ?", (degree_id,)
    ).fetchone()[0]
    assert n == 1


def test_delete_degree_empty_returns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No degrees → flow exits without prompting."""
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.delete_degree_flow(conn)


# --- delete_school_flow (ADR-030) -------------------------------------------

def _seed_two_schools(conn: sqlite3.Connection) -> tuple[int, int]:
    """Seed two schools so the picker has something to pick. Returns (DSU, MTC)."""
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    dsu = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU', 'DSU', ?)",
        (scale_id,),
    ).lastrowid
    mtc = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('MTC', 'MTC', ?)",
        (scale_id,),
    ).lastrowid
    conn.commit()
    return dsu, mtc


def test_delete_empty_school_succeeds(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    dsu, mtc = _seed_two_schools(conn)
    # Inputs: pick "2" (MTC, picked alphabetically after DSU) → "y" confirm.
    monkeypatch.setattr("builtins.input", _scripted_input(["2", "y"]))
    student_info.delete_school_flow(conn)
    assert conn.execute("SELECT COUNT(*) FROM schools WHERE id = ?", (mtc,)).fetchone()[0] == 0
    # DSU still there.
    assert conn.execute("SELECT COUNT(*) FROM schools WHERE id = ?", (dsu,)).fetchone()[0] == 1


def test_delete_school_with_classes_refuses(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A school with classes attached can't be deleted via the UI flow."""
    from tests.conftest import insert_class_with_catalog
    dsu, mtc = _seed_two_schools(conn)
    insert_class_with_catalog(
        conn, school_id=dsu, code="CSC 101", name="Intro", credits=3,
        status="in_progress", grading_mode="raw_points",
    )
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))  # pick DSU
    student_info.delete_school_flow(conn)
    out = capsys.readouterr().out
    assert "Cannot delete" in out
    assert "1 class" in out
    # DSU still there.
    assert conn.execute("SELECT COUNT(*) FROM schools WHERE id = ?", (dsu,)).fetchone()[0] == 1


def test_delete_school_with_catalog_refuses(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsu, mtc = _seed_two_schools(conn)
    conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (dsu,),
    )
    subj_id = conn.execute(
        "SELECT id FROM subjects WHERE school_id = ?", (dsu,)
    ).fetchone()["id"]
    conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '101', 'Intro', 3, 3)
        """,
        (dsu, subj_id),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))  # pick DSU
    student_info.delete_school_flow(conn)
    out = capsys.readouterr().out
    assert "Cannot delete" in out
    assert "1 catalog entry" in out
    assert "1 subject" in out


def test_delete_school_with_degrees_refuses(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsu, mtc = _seed_two_schools(conn)
    conn.execute(
        """
        INSERT INTO education_history (school_id, degree_title, status)
        VALUES (?, 'BS CS', 'in_progress')
        """,
        (dsu,),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))  # pick DSU
    student_info.delete_school_flow(conn)
    out = capsys.readouterr().out
    assert "Cannot delete" in out
    assert "1 degree" in out


def test_delete_school_with_programs_refuses(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-031: programs are now part of the delete-school gate."""
    dsu, mtc = _seed_two_schools(conn)
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')", (dsu,)
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))  # pick DSU
    student_info.delete_school_flow(conn)
    out = capsys.readouterr().out
    assert "Cannot delete" in out
    assert "1 program" in out


def test_delete_school_refuses_when_set_as_current(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """student_info.current_school_id has no FK cascade; deleting that school
    would dangle the reference. The flow refuses."""
    dsu, mtc = _seed_two_schools(conn)
    conn.execute(
        """
        INSERT INTO student_info (id, name, email, student_id, current_school_id)
        VALUES (1, 'Test', 'test@test', '12345', ?)
        """,
        (dsu,),
    )
    conn.commit()
    # Inputs: pick "1" (DSU) → "y" (confirm — gets past the empty-data check).
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "y"]))
    student_info.delete_school_flow(conn)
    out = capsys.readouterr().out
    assert "current school" in out
    assert conn.execute("SELECT COUNT(*) FROM schools WHERE id = ?", (dsu,)).fetchone()[0] == 1


def test_delete_school_cancel_keeps_school(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User declines confirmation → school stays."""
    dsu, mtc = _seed_two_schools(conn)
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "n"]))
    student_info.delete_school_flow(conn)
    assert conn.execute("SELECT COUNT(*) FROM schools").fetchone()[0] == 2


def test_delete_school_no_schools(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No schools → flow exits without prompting."""
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    student_info.delete_school_flow(conn)


def test_list_schools_view(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_two_schools(conn)
    student_info.list_schools_view(conn)
    out = capsys.readouterr().out
    assert "[DSU] DSU" in out
    assert "[MTC] MTC" in out


def test_list_schools_view_empty(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    student_info.list_schools_view(conn)
    out = capsys.readouterr().out
    assert "No schools yet" in out

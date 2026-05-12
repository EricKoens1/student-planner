"""Tests for class-related flows: pick_class helper + delete_class_flow."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import classes, db

from tests.conftest import insert_class_with_catalog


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


def _add_class(
    conn: sqlite3.Connection,
    school_id: int,
    code: str,
    status: str = "in_progress",
) -> int:
    return insert_class_with_catalog(
        conn,
        school_id=school_id,
        code=code,
        name=f"Class {code}",
        credits=3,
        status=status,
        grading_mode="raw_points",
    )


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


# --- pick_class --------------------------------------------------------------

def test_pick_class_returns_none_when_empty(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No classes; should return None and never prompt.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert classes.pick_class(conn) is None


def test_pick_class_auto_skips_when_single(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    only_id = _add_class(conn, school_id, "CSC 101")
    conn.commit()
    # Single match → no prompt; helper returns the id directly.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert classes.pick_class(conn) == only_id


def test_pick_class_prompts_when_multiple(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    _ = _add_class(conn, school_id, "CSC 101")
    second_id = _add_class(conn, school_id, "MATH 120")
    conn.commit()
    # Two matches → prompt fires; pick option 2.
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    assert classes.pick_class(conn) == second_id


def test_pick_class_in_progress_only_filters_past(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    current_id = _add_class(conn, school_id, "CSC 101", status="in_progress")
    _ = _add_class(conn, school_id, "OLD 999", status="completed")
    conn.commit()
    # in_progress_only=True hides the past class → single match → auto-skip.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert classes.pick_class(conn, in_progress_only=True) == current_id


def test_pick_class_in_progress_false_includes_past(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    _ = _add_class(conn, school_id, "CSC 101", status="in_progress")
    past_id = _add_class(conn, school_id, "OLD 999", status="completed")
    conn.commit()
    # Two matches with in_progress_only=False → prompt fires; pick option 2.
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    assert classes.pick_class(conn, in_progress_only=False) == past_id


# --- delete_class_flow -------------------------------------------------------

def test_delete_class_cascades_assignments_and_categories(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 300")
    conn.execute(
        """
        INSERT INTO assignments (class_id, name, status, due_date, points_possible)
        VALUES (?, 'HW 1', 'Not Started', '2024-10-15T23:59:00', 10)
        """,
        (class_id,),
    )
    conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'HW', 30)",
        (class_id,),
    )
    conn.commit()
    # Per 2026-04-29 polish round 3: two-step semester → class flow.
    # Class has NULL semester (default) → bucket "(no semester)" is the
    # only bucket → option 1; only class in it → option 1; confirm "y".
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "y"]))
    classes.delete_class_flow(conn)

    assert conn.execute("SELECT COUNT(*) FROM classes").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0


def test_delete_class_cancel_keeps_data(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 300")
    conn.commit()
    # Two-step: pick semester (option 1) → pick class (option 1) → "n" to confirm.
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "n"]))
    classes.delete_class_flow(conn)
    assert conn.execute("SELECT id FROM classes").fetchone()["id"] == class_id


def test_delete_class_empty_state(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No classes → flow exits without consuming any input.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    classes.delete_class_flow(conn)


# --- semester sort + display helpers (per ADR-035) --------------------------

def test_semester_sort_key_orders_year_then_season() -> None:
    """Spring < Summer < Fall < Winter within a year; year is the primary key."""
    pairs = [
        (2010, "Fall"), (2011, "Spring"), (2010, "Summer"), (2010, "Spring"),
        (2011, "Fall"), (2010, "Winter"),
    ]
    pairs.sort(key=lambda p: classes._semester_sort_key(p[0], p[1]))
    assert pairs == [
        (2010, "Spring"),
        (2010, "Summer"),
        (2010, "Fall"),
        (2010, "Winter"),
        (2011, "Spring"),
        (2011, "Fall"),
    ]


def test_semester_sort_key_null_pair_sorts_last() -> None:
    """A `(None, None)` pair sorts to the end via the (9999, 9) sentinel."""
    pairs = [(2010, "Spring"), (None, None), (2009, "Fall")]
    pairs.sort(key=lambda p: classes._semester_sort_key(p[0], p[1]))
    assert pairs == [(2009, "Fall"), (2010, "Spring"), (None, None)]


def test_format_semester_renders_season_year_or_none() -> None:
    assert classes.format_semester(2024, "Fall") == "Fall 2024"
    assert classes.format_semester(None, None) is None
    # Defensive: partial pair falls back to whichever piece is present.
    assert classes.format_semester(2024, None) == "2024"
    assert classes.format_semester(None, "Fall") == "Fall"


# --- repeat_class_flow ------------------------------------------------------

def test_repeat_class_flow_links_original_to_replacement(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Picks the original (failed Fall 2022 CSC 100) and the replacement
    (the in-progress retake), confirms, and sets `replaced_by_class_id`."""
    school_id = _seed_school(conn)
    # Original — completed F.
    original_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="F",
    )
    # Replacement — in_progress retake.
    replacement_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    # Original picker has 1 option (the only past, not-yet-replaced); pick "1".
    # Replacement picker has 1 option (the only other class not replaced); pick "1".
    # Confirm "y".
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "y"]))
    classes.repeat_class_flow(conn)
    row = conn.execute(
        "SELECT replaced_by_class_id FROM classes WHERE id = ?", (original_id,)
    ).fetchone()
    assert row["replaced_by_class_id"] == replacement_id


def test_repeat_class_flow_cancel_keeps_link_unset(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    original_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="F",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    # Pick original "1", replacement "1", confirm "n".
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "n"]))
    classes.repeat_class_flow(conn)
    row = conn.execute(
        "SELECT replaced_by_class_id FROM classes WHERE id = ?", (original_id,)
    ).fetchone()
    assert row["replaced_by_class_id"] is None


def test_all_classes_browse_marks_replaced_originals(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replaced originals (per ADR-007) show "(replaced — excluded from GPA)"
    + a "Replaced by:" line pointing at the replacement, in the All Classes
    browse view (per ADR-038)."""
    school_id = _seed_school(conn)
    repl_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester="Spring 2023",
    )
    orig_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="F", semester="Fall 2018",
    )
    conn.execute(
        "UPDATE classes SET replaced_by_class_id = ? WHERE id = ?",
        (repl_id, orig_id),
    )
    conn.commit()
    # Pick the Fall 2018 semester (where the replaced original lives).
    # Semester options sort chronologically: Fall 2018 (1), Spring 2023 (2),
    # back (3). Pick "1".
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    assert "(replaced — excluded from GPA)" in out
    assert "Replaced by:" in out
    assert "[T/CSC 100] Intro" in out
    # The Replaced by line includes the replacement's semester.
    assert "(Spring 2023)" in out


def test_repeat_class_flow_no_other_classes_for_replacement(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only one class total → original picker fires, but no replacement candidates."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="F",
    )
    # Pick the only original "1"; then no replacement options → flow exits.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    classes.repeat_class_flow(conn)
    # Original's replaced_by stayed NULL.
    row = conn.execute(
        "SELECT replaced_by_class_id FROM classes WHERE status = 'completed'"
    ).fetchone()
    assert row["replaced_by_class_id"] is None


# --- edit_class_flow ---------------------------------------------------------

def test_edit_class_keeps_blank_fields(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All-blank inputs leave the class unchanged."""
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 101")
    # Per ADR-034 the edit-class flow no longer prompts for code (it's a
    # catalog-link property, changed via Reconcile). Per ADR-035 the
    # semester is now a (year, season) pair: blank year + blank season =
    # keep both NULL. Per 2026-04-29 polish round 3: two-step picker
    # prepends "1" (semester) + "1" (class) before edit prompts. Inputs:
    # semester "1", class "1", name blank, credits blank, semester year
    # blank, semester season blank, instructor blank, notes blank, "n"
    # to grading mode.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "", "", "", "", "", "", "n"]),
    )
    classes.edit_class_flow(conn)
    row = conn.execute(
        """
        SELECT c.name, c.credits, subj.code AS subject_code, cc.course_number
        FROM classes c
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    assert f"{row['subject_code']} {row['course_number']}" == "CSC 101"
    assert row["name"] == "Class CSC 101"
    assert row["credits"] == 3


def test_edit_class_changes_instructor_and_credits(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 101")
    # Per 2026-04-29 polish round 3: prepend "1" + "1" for two-step picker.
    # Then per ADR-034 inputs: name blank, credits "4", semester year blank,
    # semester season blank, instructor "Dr. X", notes blank, "n" to mode.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "", "4", "", "", "Dr. X", "", "n"]),
    )
    classes.edit_class_flow(conn)
    row = conn.execute(
        "SELECT credits, instructor FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["credits"] == 4
    assert row["instructor"] == "Dr. X"


def test_edit_class_clears_optional_via_dash(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 101", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
        instructor="Dr. Old",
    )
    # Per 2026-04-29 polish round 3: prepend "1" + "1" for two-step picker.
    # Then inputs: name blank, credits blank, semester year blank, semester
    # season blank, instructor "-" (clear), notes blank, "n" to mode.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "", "", "", "", "-", "", "n"]),
    )
    classes.edit_class_flow(conn)
    row = conn.execute(
        "SELECT instructor FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["instructor"] is None


def test_edit_class_switches_grading_mode(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching to a weighted mode triggers the inline-categories prompt
    when the class has no categories yet."""
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 101")  # raw_points by default
    # Per 2026-04-29 polish round 3: prepend "1" + "1" for two-step picker.
    # Then 6 keeps (semester is two slots), "y" to change mode, "2" for
    # weighted_equal, "y" to define categories, "Quiz" "100" "" to exit.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(
            ["1", "1", "", "", "", "", "", "", "y", "2", "y", "Quiz", "100", ""]
        ),
    )
    classes.edit_class_flow(conn)
    row = conn.execute(
        "SELECT grading_mode FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["grading_mode"] == "weighted_equal"
    cat_count = conn.execute(
        "SELECT COUNT(*) FROM categories WHERE class_id = ?", (class_id,)
    ).fetchone()[0]
    assert cat_count == 1


# --- end_class_flow ----------------------------------------------------------

def test_end_class_refuses_when_ungraded_assignments(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 101")
    # One graded, one ungraded.
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible) "
        "VALUES (?, 'A1', 'Done', '2024-10-01T23:59:00', 10, 10)",
        (class_id,),
    )
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible) "
        "VALUES (?, 'A2', 'Not Started', '2024-10-15T23:59:00', NULL, 10)",
        (class_id,),
    )
    conn.commit()
    # Single class → picker auto-skip. Pick "1" (Completed). Should refuse.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    classes.end_class_flow(conn)
    row = conn.execute(
        "SELECT status, final_grade FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "in_progress"  # unchanged
    assert row["final_grade"] is None


def test_end_class_completes_with_letter_grade(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 101")
    # Two graded, one perfect, one half — running grade = 15/20 = 75%
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible) "
        "VALUES (?, 'A1', 'Done', '2024-10-01T23:59:00', 10, 10)",
        (class_id,),
    )
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible) "
        "VALUES (?, 'A2', 'Done', '2024-10-15T23:59:00', 5, 10)",
        (class_id,),
    )
    conn.commit()
    # Single class → picker auto-skip. Pick "1" (Completed). Letter grade "C".
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "C"]))
    classes.end_class_flow(conn)
    row = conn.execute(
        "SELECT status, final_grade FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "completed"
    assert row["final_grade"] == "C"


def test_end_class_withdrawn_skips_grade_check(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Withdrawn / dropped don't require all assignments graded."""
    school_id = _seed_school(conn)
    class_id = _add_class(conn, school_id, "CSC 101")
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_earned, points_possible) "
        "VALUES (?, 'A1', 'Not Started', '2024-10-01T23:59:00', NULL, 10)",
        (class_id,),
    )
    conn.commit()
    # Single class → auto-skip. Pick "2" (Withdrawn).
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    classes.end_class_flow(conn)
    row = conn.execute(
        "SELECT status, final_grade FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "withdrawn"
    assert row["final_grade"] is None


def test_end_class_empty_state(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    classes.end_class_flow(conn)


# --- add_class_flow (ADR-034 catalog/stub fork) -----------------------------

def test_add_class_via_new_catalog_stub(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path 2 of the add_class fork: user enters subject/course_number/name +
    credits, the catalog stub gets created, then enrollment fields fill in.
    The class lands with catalog_course_id pointing at the new stub."""
    school_id = _seed_school(conn)
    # Inputs (per ADR-036 status picker first):
    #   "1" — status: Current
    #   "1" — pick school
    #   "2" — fork: Add new course to catalog + enroll
    #   "CSC" — subject code
    #   "" — accept "Add 'CSC' as a new subject?" yes (default)
    #   "Computer Science" — subject name
    #   "300" — course number
    #   "Data Structures" — course name (catalog row name)
    #   "3" — credits
    #   "" — class name (default = catalog name)
    #   "" — semester year (skip)
    #   "0" — semester season (skip)
    #   "" — instructor
    #   "" — notes
    #   "1" — grading mode (raw_points)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1", "1", "2",
            "CSC", "", "Computer Science", "300", "Data Structures", "3",
            "", "", "0", "", "",
            "1",
        ]),
    )
    classes.add_class_flow(conn)

    # Class created with catalog link.
    row = conn.execute(
        """
        SELECT c.name, c.catalog_course_id, subj.code AS subject_code,
               cc.course_number, cc.name AS catalog_name
        FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects subj ON cc.subject_id = subj.id
        """
    ).fetchone()
    assert row is not None
    assert row["subject_code"] == "CSC"
    assert row["course_number"] == "300"
    assert row["catalog_name"] == "Data Structures"
    # Class.name defaulted to catalog name when user pressed Enter.
    assert row["name"] == "Data Structures"


def test_add_class_via_existing_catalog_pick(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path 1 of the fork: pick from existing catalog. Auto-fills credits."""
    school_id = _seed_school(conn)
    # Pre-populate the catalog with a CSC 300 row.
    subj_id = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    ).lastrowid
    course_id = conn.execute(
        """
        INSERT INTO course_catalog (school_id, subject_id, course_number, name,
                                    credits_min, credits_max)
        VALUES (?, ?, '300', 'Data Structures', 3, 3)
        """,
        (school_id, subj_id),
    ).lastrowid
    conn.commit()
    # Inputs (per ADR-036 status picker first):
    #   "1" status (Current) → "1" school → "1" fork (pick from catalog)
    #   subject "1" CSC, range "1" 300-Level (only bucket), course "1" CSC 300
    #   "" class name (default), "" semester year, "0" semester season,
    #   "" instructor, "" notes, "1" grading mode (raw_points)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "1", "1", "1", "1", "", "", "0", "", "", "1"]),
    )
    classes.add_class_flow(conn)
    row = conn.execute(
        "SELECT catalog_course_id, name, credits FROM classes"
    ).fetchone()
    assert row["catalog_course_id"] == course_id
    assert row["name"] == "Data Structures"
    assert row["credits"] == 3


def test_add_class_via_catalog_with_variable_credits_prompts(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the catalog course has variable credits (1-3), the flow prompts
    for the actual credit choice for this enrollment."""
    school_id = _seed_school(conn)
    subj_id = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CS')",
        (school_id,),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO course_catalog (school_id, subject_id, course_number, name,
                                    credits_min, credits_max)
        VALUES (?, ?, '395', 'Independent Study', 1, 3)
        """,
        (school_id, subj_id),
    )
    conn.commit()
    # Inputs (per ADR-036 status picker first):
    #   "1" status (Current), "1" school, "1" fork, "1" subject (CSC),
    #   "1" range 300-Level, "1" course CSC 395, "2" credits (within range),
    #   "" name, "" semester year, "0" semester season, "" instructor,
    #   "" notes, "1" grading.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "1", "1", "1", "1", "2", "", "", "0", "", "", "1"]),
    )
    classes.add_class_flow(conn)
    row = conn.execute("SELECT credits FROM classes").fetchone()
    assert row["credits"] == 2


# --- new statuses Planned + Registered (per ADR-036) ------------------------

def _seed_csc300_catalog(conn: sqlite3.Connection, school_id: int) -> int:
    """Helper: create a CSC 300 catalog row + return its id."""
    subj_id = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CS')",
        (school_id,),
    ).lastrowid
    return conn.execute(
        """
        INSERT INTO course_catalog (school_id, subject_id, course_number, name,
                                    credits_min, credits_max)
        VALUES (?, ?, '300', 'Data Structures', 3, 3)
        """,
        (school_id, subj_id),
    ).lastrowid


def test_add_class_planned_with_semester_succeeds(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status: Planned (4) + a real semester populates a planned row. No
    grading-mode prompt — it defaults to raw_points until the
    Planned→Registered→Current transition fires."""
    school_id = _seed_school(conn)
    _seed_csc300_catalog(conn, school_id)
    # Inputs: status "4" (Planned), school "1", fork "1", subject "1",
    # range "1" 300-Level, course "1" CSC 300, name "", year "2027",
    # season "1" (Spring), instructor "", notes "".
    # No grading-mode prompt for future statuses.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["4", "1", "1", "1", "1", "1", "", "2027", "1", "", ""]),
    )
    classes.add_class_flow(conn)
    row = conn.execute(
        "SELECT status, semester_year, semester_season, grading_mode FROM classes"
    ).fetchone()
    assert row["status"] == "planned"
    assert row["semester_year"] == 2027
    assert row["semester_season"] == "Spring"
    assert row["grading_mode"] == "raw_points"


def test_add_class_registered_with_semester_succeeds(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Status: Registered (3) + semester works the same as Planned."""
    school_id = _seed_school(conn)
    _seed_csc300_catalog(conn, school_id)
    # status "3" (Registered), school "1", fork "1", subject "1",
    # range "1" 300-Level, course "1" CSC 300, name "", year "2026",
    # season "3" (Fall), instructor "", notes "".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["3", "1", "1", "1", "1", "1", "", "2026", "3", "", ""]),
    )
    classes.add_class_flow(conn)
    row = conn.execute("SELECT status, semester_season FROM classes").fetchone()
    assert row["status"] == "registered"
    assert row["semester_season"] == "Fall"


def test_add_class_planned_without_semester_cancels(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Per ADR-036: Planned without a semester is refused at the flow level
    (the schema CHECK would also block it, but the flow gives a friendlier
    error and exits cleanly without attempting an INSERT)."""
    school_id = _seed_school(conn)
    _seed_csc300_catalog(conn, school_id)
    # status "4" Planned, school "1", fork "1", subject "1",
    # range "1" 300-Level, course "1" CSC 300, name "", year "" (skip),
    # season "0" (skip), instructor "", notes "".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["4", "1", "1", "1", "1", "1", "", "", "0", "", ""]),
    )
    classes.add_class_flow(conn)
    out = capsys.readouterr().out
    assert "need a semester" in out.lower()
    # No row was inserted.
    n = conn.execute("SELECT COUNT(*) FROM classes").fetchone()[0]
    assert n == 0


def test_add_class_past_completed_still_works(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the 'Past' status (option 2) still forks into the
    completed/withdrawn/dropped sub-picker and prompts for the final letter
    grade on Completed."""
    school_id = _seed_school(conn)
    _seed_csc300_catalog(conn, school_id)
    # status "2" Past, school "1", fork "1", subject "1",
    # range "1" 300-Level, course "1" CSC 300, name "", year "" (skip — past
    # classes can have NULL semester), season "0", instructor "", notes "",
    # outcome "1" (Completed), letter "A".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "1", "1", "1", "1", "1", "", "", "0", "", "", "1", "A"]),
    )
    classes.add_class_flow(conn)
    row = conn.execute(
        "SELECT status, final_grade FROM classes"
    ).fetchone()
    assert row["status"] == "completed"
    assert row["final_grade"] == "A"


# --- semester (year, season) prompts in add/edit (per ADR-035) --------------

def test_add_class_populates_semester_year_and_season(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Add Class with year + season inputs lands the structured pair on the
    new class row."""
    school_id = _seed_school(conn)
    # Pre-populate catalog to use Path 1 (simpler input).
    subj_id = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CS')",
        (school_id,),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO course_catalog (school_id, subject_id, course_number, name,
                                    credits_min, credits_max)
        VALUES (?, ?, '300', 'Data Structures', 3, 3)
        """,
        (school_id, subj_id),
    )
    conn.commit()
    # Inputs (per ADR-036 status picker first):
    #   "1" status (Current), "1" school, "1" fork, "1" subject,
    #   "1" range 300-Level (only bucket), "1" course CSC 300,
    #   "" name, "2024" year, "3" season (Fall), "" instructor, "" notes,
    #   "1" grading.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "1", "1", "1", "1", "", "2024", "3", "", "", "1"]),
    )
    classes.add_class_flow(conn)
    row = conn.execute(
        "SELECT semester_year, semester_season FROM classes"
    ).fetchone()
    assert row["semester_year"] == 2024
    assert row["semester_season"] == "Fall"


def test_edit_class_clears_semester_via_dash_year_and_zero_season(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A class that has a semester pair populated can have it cleared by
    answering '-' to the year prompt and '0' to the season picker."""
    school_id = _seed_school(conn)
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 101", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
        semester_year=2024, semester_season="Fall",
    )
    # Per 2026-04-29 polish round 3: prepend "1" + "1" (Fall 2024 bucket → only class).
    # Inputs: name "", credits "", year "-", season "0", instructor "",
    # notes "", "n" to grading mode.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "", "", "-", "0", "", "", "n"]),
    )
    classes.edit_class_flow(conn)
    row = conn.execute(
        "SELECT semester_year, semester_season FROM classes WHERE id = ?",
        (class_id,),
    ).fetchone()
    assert row["semester_year"] is None
    assert row["semester_season"] is None


def test_edit_class_keeps_existing_semester_when_blank(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Blank-on-blank for the year + season prompts preserves the existing
    structured pair."""
    school_id = _seed_school(conn)
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 101", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
        semester_year=2024, semester_season="Fall",
    )
    # Per 2026-04-29 polish round 3: prepend "1" + "1" (Fall 2024 bucket → only class).
    # Inputs: name "", credits "", year "" (keep), season "" (keep),
    # instructor "", notes "", "n".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "", "", "", "", "", "", "n"]),
    )
    classes.edit_class_flow(conn)
    row = conn.execute(
        "SELECT semester_year, semester_season FROM classes WHERE id = ?",
        (class_id,),
    ).fetchone()
    assert row["semester_year"] == 2024
    assert row["semester_season"] == "Fall"


def test_all_classes_browse_empty_state(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """No classes anywhere → friendly empty-state message, no picker."""
    _seed_school(conn)
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    assert "No classes in your records" in out


def test_all_classes_browse_picker_includes_all_status_cohorts(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The semester picker spans all 4 status cohorts: a semester appears
    in the picker if ANY class (any status) is in it."""
    school_id = _seed_school(conn)
    # One class per cohort, each in its own semester.
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Past",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="Current",
        credits=3, status="in_progress", grading_mode="raw_points",
        semester_year=2025, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 300", name="Registered",
        credits=3, status="registered", grading_mode="raw_points",
        semester_year=2026, semester_season="Spring",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 400", name="Planned",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Fall",
    )
    # Pick "(back)" to just inspect the picker output.
    monkeypatch.setattr("builtins.input", _scripted_input(["5"]))  # back is option 5
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    assert "Fall 2024" in out
    assert "Fall 2025" in out
    assert "Spring 2026" in out
    assert "Fall 2027" in out


def test_all_classes_browse_renders_grouped_by_status(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the user picks a semester, the resulting block groups classes
    by status (Planned / Registered / Current / Past in that order)."""
    school_id = _seed_school(conn)
    # Three classes all in the same semester, one in each of three statuses.
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="In Progress Class",
        credits=3, status="in_progress", grading_mode="raw_points",
        semester_year=2026, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="Registered Class",
        credits=3, status="registered", grading_mode="raw_points",
        semester_year=2026, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 300", name="Planned Class",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2026, semester_season="Fall",
    )
    # Single semester → option 1 (Fall 2026), then back is option 2.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    # Three section headers present.
    assert "--- Planned ---" in out
    assert "--- Registered ---" in out
    assert "--- Current ---" in out
    # Lifecycle order: Planned before Registered before Current.
    p_idx = out.find("--- Planned ---")
    r_idx = out.find("--- Registered ---")
    c_idx = out.find("--- Current ---")
    assert p_idx < r_idx < c_idx
    # Each class appears in its section.
    assert "Planned Class" in out
    assert "Registered Class" in out
    assert "In Progress Class" in out


def test_all_classes_browse_null_semester_bucket_appears_when_relevant(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A class with NULL semester (legacy past-class shape) shows up in a
    "(no semester)" bucket at the end of the picker."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Legacy",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A",
        # No semester args = NULL.
    )
    # Single semester option (the NULL bucket) → option 1, then back is 2.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    assert "(no semester)" in out
    assert "Legacy" in out


def test_all_classes_browse_semester_picker_lists_chronologically(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The semester picker presents distinct (year, season) pairs in
    chronological order — Fall 2024 should appear above Spring 2025 in the
    options list (per ADR-038)."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="Data",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2025, semester_season="Spring",
    )
    # Pick "0" sentinel (back) to inspect just the picker output without
    # rendering a semester block.
    monkeypatch.setattr("builtins.input", _scripted_input(["3"]))  # "(back)"
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    assert "Fall 2024" in out
    assert "Spring 2025" in out
    # Chronological order in the picker: Fall 2024 listed before Spring 2025.
    assert out.find("Fall 2024") < out.find("Spring 2025")


# --- Planned & Registered submenu (per ADR-037) -----------------------------

def _add_future_class(
    conn: sqlite3.Connection,
    school_id: int,
    code: str,
    *,
    status: str,
    year: int,
    season: str,
    name: str = "Future class",
) -> int:
    """Helper: insert a future-status class with the required semester pair."""
    return insert_class_with_catalog(
        conn,
        school_id=school_id,
        code=code,
        name=name,
        credits=3,
        status=status,
        grading_mode="raw_points",
        semester_year=year,
        semester_season=season,
    )


def test_view_planned_and_registered_empty_state(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """No planned/registered classes → friendly empty-state message."""
    _seed_school(conn)
    classes.view_planned_and_registered_classes(conn)
    out = capsys.readouterr().out
    assert "None yet" in out


def test_view_planned_and_registered_groups_by_status_and_semester(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Output groups by status (Registered first, Planned second), then by
    semester chronologically within each status."""
    school_id = _seed_school(conn)
    _add_future_class(conn, school_id, "CSC 310", status="registered",
                      year=2026, season="Fall", name="Web Programming")
    _add_future_class(conn, school_id, "CSC 410", status="planned",
                      year=2027, season="Spring", name="Compilers")
    _add_future_class(conn, school_id, "CSC 250", status="planned",
                      year=2026, season="Fall", name="Discrete")
    classes.view_planned_and_registered_classes(conn)
    out = capsys.readouterr().out
    # Both status headers present.
    assert "=== Registered ===" in out
    assert "=== Planned ===" in out
    # Registered header comes before Planned header.
    assert out.find("=== Registered ===") < out.find("=== Planned ===")
    # Within Planned: Fall 2026 comes before Spring 2027 chronologically.
    planned_section = out[out.find("=== Planned ==="):]
    assert planned_section.find("Fall 2026") < planned_section.find("Spring 2027")


def test_transition_planned_to_registered_flips_status(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Picking the only Planned class + confirming flips it to Registered."""
    school_id = _seed_school(conn)
    class_id = _add_future_class(
        conn, school_id, "CSC 310",
        status="planned", year=2027, season="Spring",
    )
    # Single class → picker auto-skips. "" defaults to yes on the confirm.
    monkeypatch.setattr("builtins.input", _scripted_input([""]))
    classes.transition_planned_to_registered_flow(conn)
    row = conn.execute(
        "SELECT status FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "registered"


def test_transition_planned_to_registered_cancel_keeps_status(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Answering 'n' to confirm leaves the class as Planned."""
    school_id = _seed_school(conn)
    class_id = _add_future_class(
        conn, school_id, "CSC 310",
        status="planned", year=2027, season="Spring",
    )
    monkeypatch.setattr("builtins.input", _scripted_input(["n"]))
    classes.transition_planned_to_registered_flow(conn)
    row = conn.execute(
        "SELECT status FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "planned"


def test_transition_planned_to_registered_empty_state(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No Planned classes → friendly message, no status changes."""
    school_id = _seed_school(conn)
    # A Registered class exists but no Planned — picker should find nothing.
    _add_future_class(conn, school_id, "CSC 310", status="registered",
                      year=2026, season="Fall")
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    classes.transition_planned_to_registered_flow(conn)
    out = capsys.readouterr().out
    assert "No planned classes" in out


def test_transition_registered_to_current_flips_status_and_sets_grading_mode(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Picks the Registered class, picks raw_points (option 1), → Current."""
    school_id = _seed_school(conn)
    class_id = _add_future_class(
        conn, school_id, "CSC 310",
        status="registered", year=2026, season="Fall",
    )
    # Single class → auto-skip picker; "1" grading mode (raw_points).
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    classes.transition_registered_to_current_flow(conn)
    row = conn.execute(
        "SELECT status, grading_mode FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "in_progress"
    assert row["grading_mode"] == "raw_points"


def test_transition_registered_to_current_weighted_triggers_inline_categories(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Choosing a weighted grading mode kicks the inline category-define
    flow (same UX as add_class_flow)."""
    school_id = _seed_school(conn)
    class_id = _add_future_class(
        conn, school_id, "CSC 310",
        status="registered", year=2026, season="Fall",
    )
    # "2" weighted_equal, then category "Quiz" weight "100" then blank to exit.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "Quiz", "100", ""]),
    )
    classes.transition_registered_to_current_flow(conn)
    row = conn.execute(
        "SELECT status, grading_mode FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["status"] == "in_progress"
    assert row["grading_mode"] == "weighted_equal"
    n_cats = conn.execute(
        "SELECT COUNT(*) FROM categories WHERE class_id = ?", (class_id,)
    ).fetchone()[0]
    assert n_cats == 1


def test_delete_future_class_flow_removes_row(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pick the Planned class, confirm, row is gone."""
    school_id = _seed_school(conn)
    class_id = _add_future_class(
        conn, school_id, "CSC 310",
        status="planned", year=2027, season="Spring",
    )
    monkeypatch.setattr("builtins.input", _scripted_input(["y"]))
    classes.delete_future_class_flow(conn)
    n = conn.execute(
        "SELECT COUNT(*) FROM classes WHERE id = ?", (class_id,)
    ).fetchone()[0]
    assert n == 0


def test_delete_future_class_flow_picker_excludes_current_and_past(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The future-class delete picker is scoped — Current/Past classes
    don't appear, even if they're the only classes in the DB."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="in_progress", grading_mode="raw_points",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="Data",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    classes.delete_future_class_flow(conn)
    out = capsys.readouterr().out
    assert "No planned or registered classes" in out


def test_edit_future_class_flow_refuses_to_clear_required_semester(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per ADR-037: Planned/Registered classes have a required semester.
    If the user tries to clear it via '-' / '0', the prompt re-asks rather
    than letting the UPDATE fail with a CHECK violation."""
    school_id = _seed_school(conn)
    class_id = _add_future_class(
        conn, school_id, "CSC 310",
        status="planned", year=2027, season="Spring",
    )
    # Inputs: name "", credits "", year "-" (try to clear), season "0"
    # (try to clear) — flow re-prompts, second time blank/blank to keep,
    # then instructor "", notes "", "n" to grading mode.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["", "", "-", "0", "", "", "", "", "n"]),
    )
    classes.edit_future_class_flow(conn)
    row = conn.execute(
        "SELECT semester_year, semester_season FROM classes WHERE id = ?",
        (class_id,),
    ).fetchone()
    # Semester preserved.
    assert row["semester_year"] == 2027
    assert row["semester_season"] == "Spring"


# --- reconcile_classes_flow -------------------------------------------------

def test_reconcile_classes_empty_state(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No unlinked classes → empty-state message, no input prompts."""
    school_id = _seed_school(conn)
    _add_class(conn, school_id, "CSC 101")  # already linked via helper
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    classes.reconcile_classes_flow(conn)
    out = capsys.readouterr().out
    assert "All classes are linked" in out


def test_reconcile_classes_links_to_existing_catalog(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pick an unlinked class, choose 'pick existing catalog course', link."""
    school_id = _seed_school(conn)
    # Pre-create catalog row.
    subj_id = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CS')",
        (school_id,),
    ).lastrowid
    course_id = conn.execute(
        """
        INSERT INTO course_catalog (school_id, subject_id, course_number, name,
                                    credits_min, credits_max)
        VALUES (?, ?, '300', 'Data Structures', 3, 3)
        """,
        (school_id, subj_id),
    ).lastrowid
    # Create an unlinked class (catalog_course_id NULL).
    class_id = conn.execute(
        "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
        "VALUES (?, 'Smashed', 3, 'in_progress', 'raw_points')",
        (school_id,),
    ).lastrowid
    conn.commit()
    # Inputs: pick "1" (only unlinked) → "1" (pick existing) → subject "1" CSC
    # → range "1" 300-Level (only bucket) → course "1" CSC 300 → "0"
    # (back from main loop after reconcile shows empty list).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "1", "1", "1", "0"]),
    )
    classes.reconcile_classes_flow(conn)
    row = conn.execute(
        "SELECT catalog_course_id FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["catalog_course_id"] == course_id


def test_reconcile_classes_skip_keeps_unlinked(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """User picks a class, chooses '0 skip', class stays unlinked."""
    school_id = _seed_school(conn)
    class_id = conn.execute(
        "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
        "VALUES (?, 'Smashed', 3, 'in_progress', 'raw_points')",
        (school_id,),
    ).lastrowid
    conn.commit()
    # Inputs: pick "1" → "0" skip → "0" back from main loop.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "0", "0"]),
    )
    classes.reconcile_classes_flow(conn)
    row = conn.execute(
        "SELECT catalog_course_id FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["catalog_course_id"] is None


# --- pick_class: Cancel option (post 2026-04-29 follow-up) -------------------

def test_pick_class_cancel_returns_none(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Picker with multiple options offers '(Cancel)' as the last option;
    selecting it returns None."""
    school_id = _seed_school(conn)
    _ = _add_class(conn, school_id, "CSC 101")
    _ = _add_class(conn, school_id, "MATH 120")
    conn.commit()
    # 2 classes + Cancel = 3 options. Pick option 3 → Cancel.
    monkeypatch.setattr("builtins.input", _scripted_input(["3"]))
    assert classes.pick_class(conn) is None


def test_pick_class_sorts_by_semester_chronologically(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Per 2026-04-29: pick_class orders classes by semester (oldest first),
    matching the All Classes browse direction. Year-only and NULL semesters
    sort to the end."""
    school_id = _seed_school(conn)
    # Insert deliberately out of chronological order in the DB.
    insert_class_with_catalog(
        conn, school_id=school_id, code="LAST 999", name="Latest",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2025, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="FIRST 100", name="Earliest",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2008, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="MID 500", name="Middle",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2018, semester_season="Spring",
    )
    conn.commit()
    # 3 classes + Cancel = 4 options. Pick "4" (Cancel) and capture the prompt.
    monkeypatch.setattr("builtins.input", _scripted_input(["4"]))
    classes.pick_class(conn, in_progress_only=False)
    out = capsys.readouterr().out
    idx_first = out.find("Earliest")
    idx_mid = out.find("Middle")
    idx_last = out.find("Latest")
    assert 0 < idx_first < idx_mid < idx_last


# --- All Classes browse: year-only bucket (post 2026-04-29 follow-up) -------

def test_all_classes_browse_year_only_bucket(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A class with year set but season NULL gets its own picker entry
    `Year (no season)` alongside that year's real semesters."""
    school_id = _seed_school(conn)
    # Year-only class (transfer credit-by-exam shape).
    insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 115", name="Credit by Exam",
        credits=4, status="completed", grading_mode="raw_points",
        final_grade="CR", semester_year=2008, semester_season=None,
    )
    # Real-semester class same year.
    insert_class_with_catalog(
        conn, school_id=school_id, code="ENGL 101", name="Composition",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2008, semester_season="Fall",
    )
    conn.commit()
    # Pick the year-only bucket: it should be option 2 (Fall 2008 first
    # chronologically, then 2008 (no season), then (back)).
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    assert "2008 (no season)" in out
    assert "Credit by Exam" in out


def test_all_classes_browse_year_only_sorts_after_real_seasons(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Year-only buckets sort AFTER that year's real seasons but BEFORE
    later years (sentinel season-order = 5, after Winter=4)."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="A 100", name="2008 Year-Only",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="CR", semester_year=2008, semester_season=None,
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="B 100", name="2008 Spring",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2008, semester_season="Spring",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="C 100", name="2009 Fall",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2009, semester_season="Fall",
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["4"]))  # back
    classes.list_all_classes_browse(conn)
    out = capsys.readouterr().out
    # Picker label order: Spring 2008, 2008 (no season), Fall 2009, (back)
    idx_spring = out.find("Spring 2008")
    idx_year_only = out.find("2008 (no season)")
    idx_2009 = out.find("Fall 2009")
    assert 0 < idx_spring < idx_year_only < idx_2009


def test_pick_class_year_only_sorts_with_year_not_at_end(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Per 2026-04-29 follow-up: a class with year set but season NULL
    sorts via sentinel season-order = 5 — placed AFTER that year's real
    seasons but BEFORE later years (matching All Classes browse). NOT
    pushed to the end like fully-NULL rows."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="OLD 999", name="Latest Real",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2025, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 115", name="Year Only 2008",
        credits=4, status="completed", grading_mode="raw_points",
        final_grade="CR", semester_year=2008, semester_season=None,
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="ENGL 101", name="Spring 2008",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2008, semester_season="Spring",
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["4"]))  # Cancel
    classes.pick_class(conn, in_progress_only=False)
    out = capsys.readouterr().out
    idx_spring = out.find("Spring 2008")
    idx_year_only = out.find("Year Only 2008")
    idx_latest = out.find("Latest Real")
    assert 0 < idx_spring < idx_year_only < idx_latest


def test_pick_class_has_assignments_filter(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per 2026-04-29: `has_assignments=True` restricts to classes with
    at least one assignment. Used by View Assignments to avoid offering
    empty classes."""
    school_id = _seed_school(conn)
    with_asn = _add_class(conn, school_id, "WITH 100")
    _ = _add_class(conn, school_id, "EMPTY 200")  # no assignments
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
        "VALUES (?, 'HW', 'Not Started', '2024-10-15T23:59:00', 10)",
        (with_asn,),
    )
    conn.commit()
    # Two classes total, but only one has assignments. With the filter,
    # picker sees only the WITH class → auto-skip → returns its id.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert classes.pick_class(conn, has_assignments=True) == with_asn


def test_pick_class_has_assignments_returns_none_when_no_match(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Has-assignments filter combined with status filters yields the
    expected empty-result behavior."""
    school_id = _seed_school(conn)
    _ = _add_class(conn, school_id, "EMPTY 200")
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert classes.pick_class(conn, has_assignments=True) is None


# --- two-step semester→class flow for Edit/Delete (polish round 3) ----------

def test_delete_class_two_step_picker(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per 2026-04-29 polish round 3: Delete Class is now a two-step
    picker — pick semester first, then pick a class within that semester.
    With multiple semesters the user has to pick the right one."""
    school_id = _seed_school(conn)
    fall = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Fall Class",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 100", name="Spring Class",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2025, semester_season="Spring",
    )
    conn.commit()
    # Picker order: 1=Fall 2024, 2=Spring 2025, 3=(back). Pick 1 (Fall),
    # then pick the only class (1), then confirm "y".
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "1", "y"]))
    classes.delete_class_flow(conn)
    # Only the Fall class was deleted; Spring survives.
    remaining = conn.execute("SELECT id FROM classes").fetchall()
    assert len(remaining) == 1
    assert remaining[0]["id"] != fall


def test_edit_delete_back_from_semester_picker(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking '(back)' on the semester step bails out cleanly without
    consuming any per-class prompts."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Untouched",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    conn.commit()
    # 1 semester + (back) = 2 options. Pick 2 → back → flow returns immediately.
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    classes.delete_class_flow(conn)
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    classes.edit_class_flow(conn)
    # Class still there, unchanged.
    row = conn.execute("SELECT name FROM classes").fetchone()
    assert row["name"] == "Untouched"


def test_edit_delete_cancel_from_class_picker(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking '(Cancel)' on the class step (after picking a semester)
    bails out cleanly."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Untouched",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    conn.commit()
    # Semester step pick "1" (Fall 2024); class step has 1 class +
    # (Cancel) = 2 options; pick "2" to cancel.
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "2"]))
    classes.delete_class_flow(conn)
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "2"]))
    classes.edit_class_flow(conn)
    row = conn.execute("SELECT name FROM classes").fetchone()
    assert row["name"] == "Untouched"


# --- list_current_classes notes rendering ----------------------------------

def test_list_current_classes_surfaces_notes_when_set(
    capsys: pytest.CaptureFixture, conn: sqlite3.Connection
) -> None:
    """When a current class has a non-empty `notes` column, the listing
    should render an indented `Notes: ...` line under the standard block."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="Algorithms",
        status="in_progress", notes="Tuesday/Thursday 2pm",
    )
    classes.list_current_classes(conn)
    out = capsys.readouterr().out
    assert "Notes:" in out
    assert "Tuesday/Thursday 2pm" in out


def test_list_current_classes_omits_notes_line_when_empty(
    capsys: pytest.CaptureFixture, conn: sqlite3.Connection
) -> None:
    """When notes is NULL/empty, the Notes: line should NOT render — keeps
    the common-case block tight."""
    school_id = _seed_school(conn)
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="Algorithms",
        status="in_progress",  # notes defaults to None
    )
    classes.list_current_classes(conn)
    out = capsys.readouterr().out
    assert "Notes:" not in out

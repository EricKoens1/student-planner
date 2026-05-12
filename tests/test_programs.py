"""Tests for the programs module: program CRUD, requirement groups, and options."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, programs


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int, dict[str, int]]]:
    """One school + a few catalog courses to use as option targets."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    cur = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU','DSU',?)",
        (scale_id,),
    )
    school_id = cur.lastrowid
    cur = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (school_id,),
    )
    engl_id = cur.lastrowid
    course_ids: dict[str, int] = {}
    for number, name in [
        ("101", "Composition I"),
        ("201", "Composition II"),
        ("283", "Intro to Lit"),
        ("284", "Creative Writing"),
    ]:
        cur = c.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, ?, 3, 3)
            """,
            (school_id, engl_id, number, name),
        )
        course_ids[f"ENGL {number}"] = cur.lastrowid
    c.commit()
    yield c, school_id, course_ids
    c.close()


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


# --- list_programs ----------------------------------------------------------

def test_list_programs_empty_state(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn, school_id, _ = ctx
    programs.list_programs(conn, school_id)
    out = capsys.readouterr().out
    assert "(No programs defined for this school yet.)" in out


def test_list_programs_renders_full_structure(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Built-via-SQL program prints its name, credits, groups, and options.

    Drives `_render_program_detail` directly — the renderer is the unit under
    test. The picker→render wiring is covered by `test_list_programs_picks_then_renders`.
    """
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name, total_credits) VALUES (?, 'Goal 1', 6)",
        (school_id,),
    )
    pid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) VALUES (?, 'Required', 'all')",
        (pid,),
    )
    g1 = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind, rule_n) VALUES (?, 'Choose one', 'choose_n_courses', 1)",
        (pid,),
    )
    g2 = cur.lastrowid
    conn.execute("INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)", (g1, ids["ENGL 101"]))
    for k in ("ENGL 201", "ENGL 283", "ENGL 284"):
        conn.execute("INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)", (g2, ids[k]))
    conn.commit()

    programs._render_program_detail(conn, pid)
    out = capsys.readouterr().out
    assert "Goal 1" in out
    assert "(6 credits)" in out
    assert "Required" in out
    assert "all required" in out
    assert "Choose one" in out
    assert "choose 1 course" in out
    assert "ENGL 101" in out
    assert "ENGL 201" in out
    assert "ENGL 283" in out
    assert "ENGL 284" in out
    # Per 2026-04-29: every option is annotated with its credit count so a
    # `choose 6 credits` group is decipherable. All test courses are 3-credit
    # fixed → "(3 cr)" appears alongside each.
    assert "(3 cr)" in out
    # Every option line carries the credit annotation (4 options total).
    assert out.count("(3 cr)") >= 4


def test_list_programs_renders_variable_credit_courses(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Variable-credit courses (credits_min < credits_max) render as
    `1–3 cr` rather than just `3 cr`. Per 2026-04-29 follow-up."""
    conn, school_id, _ = ctx
    # Insert a variable-credit course (Independent Study, 1-3 credits).
    engl_id = conn.execute(
        "SELECT id FROM subjects WHERE school_id = ? AND code = 'ENGL'",
        (school_id,),
    ).fetchone()["id"]
    cur = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '490', 'Independent Study', 1, 3)
        """,
        (school_id, engl_id),
    )
    iship_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO programs (school_id, name, total_credits) VALUES (?, 'Var', 3)",
        (school_id,),
    )
    pid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) VALUES (?, 'Free', 'all')",
        (pid,),
    )
    gid = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (gid, iship_id),
    )
    conn.commit()

    programs._render_program_detail(conn, pid)
    out = capsys.readouterr().out
    assert "Independent Study" in out
    assert "(1–3 cr)" in out


def test_list_programs_picks_then_renders(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`list_programs` picks a program first, then renders only that one.
    Two programs in the school: pick #1 → only that program's name appears
    in the output's render section."""
    conn, school_id, _ = ctx
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Alpha Program')",
        (school_id,),
    )
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Beta Program')",
        (school_id,),
    )
    conn.commit()
    # Pick "1" — alphabetical order means Alpha Program is first.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    programs.list_programs(conn, school_id)
    out = capsys.readouterr().out
    # The picker shows both names, then the render section shows the picked
    # program. Easier to assert: render-section header is present once.
    assert out.count("--- Program ---") == 1
    # Picked program rendered.
    assert "Alpha Program" in out


def test_list_programs_back_returns_without_rendering(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking `(back)` from the program picker returns to the caller
    without rendering anything."""
    conn, school_id, _ = ctx
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Solo Program')",
        (school_id,),
    )
    conn.commit()
    # Picker shows: 1. Solo Program, 2. (back). Pick "2".
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    programs.list_programs(conn, school_id)
    out = capsys.readouterr().out
    # No render-section header — we backed out.
    assert "--- Program ---" not in out


# --- add_program_flow -------------------------------------------------------

def test_add_program_creates_shell(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, school_id, _ = ctx
    # Inputs: name, description blank, total_credits "6", type=gen_ed (pos 3).
    # Per ADR-048: gen_ed has no follow-up prompt.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Goal 1: Written Communication", "", "6", "3"]),
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT name, description, total_credits, type, requires_specialization "
        "FROM programs WHERE school_id = ?",
        (school_id,),
    ).fetchone()
    assert row["name"] == "Goal 1: Written Communication"
    assert row["description"] is None
    assert row["total_credits"] == 6
    assert row["type"] == "gen_ed"
    assert row["requires_specialization"] == 0


def test_add_program_unset_credits_when_blank(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blank credits input → stored as NULL."""
    conn, school_id, _ = ctx
    # Inputs: name, description blank, credits blank, type=major (pos 1),
    # requires_specialization 'n'.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Major Requirements", "", "", "1", "n"]),
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT total_credits, type FROM programs WHERE name = 'Major Requirements'"
    ).fetchone()
    assert row["total_credits"] is None
    assert row["type"] == "major"


def test_add_program_duplicate_name_rejected(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, school_id, _ = ctx
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    conn.commit()
    # Inputs: name (collides), description blank, credits blank, type=major,
    # requires_specialization 'n' — collision happens at INSERT time, after
    # all prompts, so the script needs the full sequence.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Goal 1", "", "", "1", "n"]),
    )
    programs.add_program_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "already exists" in out
    assert conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0] == 1


# --- delete_program_flow ----------------------------------------------------

def test_delete_program_cascades_groups_and_options(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delete cascades to groups + options (per the schema FK behavior)."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    pid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'all')",
        (pid,),
    )
    gid = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (gid, ids["ENGL 101"]),
    )
    conn.commit()

    # Inputs: pick "1" (only program) → "y" confirm.
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "y"]))
    programs.delete_program_flow(conn, school_id)

    assert conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM requirement_groups").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM requirement_options").fetchone()[0] == 0


def test_delete_program_cancel_keeps(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, school_id, _ = ctx
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "n"]))
    programs.delete_program_flow(conn, school_id)
    assert conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0] == 1


def test_delete_program_no_programs(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, school_id, _ = ctx
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    programs.delete_program_flow(conn, school_id)


# --- edit_program_flow: full flow including group + option add -------------

def test_edit_program_add_required_group_with_option(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full happy-path: create empty program, edit it to add an 'all' group with one option."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    pid = cur.lastrowid
    conn.commit()

    # Inputs:
    #   pick program "1" → menu choose "2" (Add group)
    #   group name "Required" → rule_kind pick "1" (all)
    #   shareable prompt "n" (per ADR-048; major-type honors flag, default no)
    #   sub-loop: "1" (Add option) → subject "1" (ENGL) → range "1" 100-Level
    #     → course "1" (ENGL 101 only one in 100-Level) → notes blank
    #     → "0" (done with option sub-loop)
    #   back to edit menu: "0" (Back)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",          # pick program
            "2",          # Add group
            "Required",   # group name
            "1",          # rule_kind: all
            "n",          # shareable: no
            "1",          # sub-loop: Add option
            "1",          # subject: ENGL
            "1",          # range: 100-Level
            "1",          # course: ENGL 101 (only course in 100-Level)
            "",           # notes blank
            "0",          # done with option sub-loop
            "0",          # back from edit menu
        ]),
    )
    programs.edit_program_flow(conn, school_id)

    groups = conn.execute(
        "SELECT id, name, rule_kind, rule_n FROM requirement_groups WHERE program_id = ?",
        (pid,),
    ).fetchall()
    assert len(groups) == 1
    g = groups[0]
    assert g["name"] == "Required"
    assert g["rule_kind"] == "all"
    assert g["rule_n"] is None
    options = conn.execute(
        "SELECT course_id FROM requirement_options WHERE group_id = ?", (g["id"],)
    ).fetchall()
    assert len(options) == 1
    assert options[0]["course_id"] == ids["ENGL 101"]


def test_edit_program_add_choose_n_courses_group(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Build the 'Choose one of ENGL 201/283/284' group via the flow."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    pid = cur.lastrowid
    conn.commit()

    # Inputs:
    #   pick program "1" → "2" (Add group) → name "Choose one of"
    #   rule_kind "2" (choose_n_courses) → rule_n "1"
    #   sub-loop: pick ENGL 201 / 283 / 284 from the 200-Level bucket.
    #   ENGL has two range buckets — 100-Level (just 101) and 200-Level
    #   (201/283/284). Range pick "2" lands us in the 200-Level bucket; the
    #   already-picked filter removes selected courses from the course menu
    #   only, so the within-bucket index resets to "1" each iteration.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",                # pick program
            "2",                # Add group
            "Choose one of",    # group name
            "2",                # rule_kind: choose_n_courses
            "1",                # rule_n: 1
            "n",                # shareable: no (per ADR-048)
            # option 1 — ENGL 201
            "1",  # Add option
            "1",  # subject: ENGL
            "2",  # range: 200-Level
            "1",  # course: ENGL 201 (first in 200-Level: 201/283/284)
            "",   # notes blank
            # option 2 — ENGL 283 (201 now excluded, so 283 is first)
            "1",
            "1",
            "2",  # range: 200-Level
            "1",  # course: ENGL 283
            "",
            # option 3 — ENGL 284 (201/283 excluded, only 284 remains)
            "1",
            "1",
            "2",  # range: 200-Level
            "1",  # course: ENGL 284
            "",
            "0",  # done with option sub-loop
            "0",  # back from edit menu
        ]),
    )
    programs.edit_program_flow(conn, school_id)

    groups = conn.execute(
        "SELECT id, rule_kind, rule_n FROM requirement_groups WHERE program_id = ?",
        (pid,),
    ).fetchall()
    assert len(groups) == 1
    g = groups[0]
    assert g["rule_kind"] == "choose_n_courses"
    assert g["rule_n"] == 1
    course_ids_in_options = {
        r["course_id"]
        for r in conn.execute(
            "SELECT course_id FROM requirement_options WHERE group_id = ?", (g["id"],)
        ).fetchall()
    }
    assert course_ids_in_options == {ids["ENGL 201"], ids["ENGL 283"], ids["ENGL 284"]}


def test_edit_program_add_choose_n_credits_group(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """choose_n_credits group with rule_n = 9."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Major')",
        (school_id,),
    )
    pid = cur.lastrowid
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",         # pick program
            "2",         # Add group
            "Electives", # name
            "3",         # rule_kind: choose_n_credits
            "9",         # rule_n: 9
            "n",         # shareable: no (per ADR-048)
            "0",         # done with option sub-loop (no options yet)
            "0",         # back
        ]),
    )
    programs.edit_program_flow(conn, school_id)

    g = conn.execute(
        "SELECT rule_kind, rule_n, name FROM requirement_groups WHERE program_id = ?",
        (pid,),
    ).fetchone()
    assert g["rule_kind"] == "choose_n_credits"
    assert g["rule_n"] == 9
    assert g["name"] == "Electives"


def test_edit_program_change_program_fields(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edit name + description + credits."""
    conn, school_id, _ = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name, total_credits) VALUES (?, 'Goal 1', 6)",
        (school_id,),
    )
    pid = cur.lastrowid
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",   # pick program
            "1",   # Edit fields
            "Goal 1: Written Communication",  # new name
            "GenEd writing requirement",      # new description
            "",                                # keep credits
            "n",   # don't change type (per ADR-048)
            "n",   # don't change requires_specialization (current type=major default)
            "0",   # back
        ]),
    )
    programs.edit_program_flow(conn, school_id)

    row = conn.execute(
        "SELECT name, description, total_credits FROM programs WHERE id = ?",
        (pid,),
    ).fetchone()
    assert row["name"] == "Goal 1: Written Communication"
    assert row["description"] == "GenEd writing requirement"
    assert row["total_credits"] == 6  # unchanged


def test_edit_program_delete_group(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    pid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) VALUES (?, 'Required', 'all')",
        (pid,),
    )
    gid = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (gid, ids["ENGL 101"]),
    )
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",   # pick program
            "4",   # Delete group
            "1",   # pick group
            "y",   # confirm
            "0",   # back
        ]),
    )
    programs.edit_program_flow(conn, school_id)

    assert conn.execute("SELECT COUNT(*) FROM requirement_groups").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM requirement_options").fetchone()[0] == 0


def test_edit_program_delete_option_only(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting an option leaves the group + program intact."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    pid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'all')",
        (pid,),
    )
    gid = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (gid, ids["ENGL 101"]),
    )
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # pick program
            "3",  # Edit group
            "1",  # pick group
            "3",  # Delete option
            "1",  # pick option
            "y",  # confirm
            "0",  # back from group sub-loop
            "0",  # back from edit menu
        ]),
    )
    programs.edit_program_flow(conn, school_id)

    # Option gone; group + program survive.
    assert conn.execute("SELECT COUNT(*) FROM requirement_options").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM requirement_groups").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0] == 1


def test_edit_program_duplicate_option_rejected(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding the same course twice as an option is rejected by the picker
    (already-picked exclusion). The picker re-prompts on next add."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    pid = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'all')",
        (pid,),
    )
    gid = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (gid, ids["ENGL 101"]),
    )
    conn.commit()

    # Trying to add ENGL 101 again — the picker already excludes it from the
    # course list. ENGL 101 is in 100-Level (the only course there); after
    # exclusion that bucket is empty, so the user picks 200-Level instead and
    # gets 201/283/284. Test that we end up with 2 options total (101 + 201).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # pick program
            "3",  # Edit group
            "1",  # pick group
            "2",  # Add option
            "1",  # subject: ENGL
            "2",  # range: 200-Level (skip 100-Level since 101 is excluded)
            "1",  # course: ENGL 201 (first in 200-Level: 201/283/284)
            "",   # notes blank
            "0",  # back from group sub-loop
            "0",  # back from edit menu
        ]),
    )
    programs.edit_program_flow(conn, school_id)
    rows = conn.execute(
        "SELECT course_id FROM requirement_options WHERE group_id = ?", (gid,)
    ).fetchall()
    assert {r["course_id"] for r in rows} == {ids["ENGL 101"], ids["ENGL 201"]}


# --- copy_program_flow (ADR-033) -------------------------------------------

@pytest.fixture
def two_schools_ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int, int, dict[str, int]]]:
    """Two-school fixture for copy-program tests.

    DSU: full ENGL catalog (101, 201, 283, 284) + a "Goal 1" program that
    requires ENGL 101 (all) and one of {201, 283, 284} (choose_n_courses=1).

    SDSU: ENGL subject + ENGL 101 only — partial overlap. ENGL 201/283/284
    must be copied from DSU during the test.

    Yields (conn, dsu_id, sdsu_id, dsu_course_ids).
    """
    c = db.connect(tmp_path / "two.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]

    dsu_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU','DSU',?)",
        (scale_id,),
    ).lastrowid
    sdsu_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('SDSU','SDSU',?)",
        (scale_id,),
    ).lastrowid

    # DSU: ENGL subject + 4 courses.
    dsu_engl_id = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (dsu_id,),
    ).lastrowid
    dsu_course_ids: dict[str, int] = {}
    for number, name, desc in [
        ("101", "Composition I", "Intro to writing"),
        ("201", "Composition II", "Argumentative writing"),
        ("283", "Intro to Lit", "Survey of literature"),
        ("284", "Creative Writing", "Fiction and poetry"),
    ]:
        cur = c.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max, description)
            VALUES (?, ?, ?, ?, 3, 3, ?)
            """,
            (dsu_id, dsu_engl_id, number, name, desc),
        )
        dsu_course_ids[f"ENGL {number}"] = cur.lastrowid

    # Wire ENGL 201's prereq to ENGL 101 (DSU's id) so we can verify the
    # copied SDSU course has its prereqs blanked per ADR-033.
    import json as _json
    c.execute(
        "UPDATE course_catalog SET prereqs_json = ? WHERE id = ?",
        (_json.dumps(dsu_course_ids["ENGL 101"]), dsu_course_ids["ENGL 201"]),
    )

    # DSU's Goal 1 program.
    dsu_program_id = c.execute(
        "INSERT INTO programs (school_id, name, description, total_credits) "
        "VALUES (?, 'Goal 1: Written Communication', 'GenEd writing', 6)",
        (dsu_id,),
    ).lastrowid
    g1_id = c.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) "
        "VALUES (?, 'Required', 'all')",
        (dsu_program_id,),
    ).lastrowid
    g2_id = c.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind, rule_n) "
        "VALUES (?, 'Choose one of', 'choose_n_courses', 1)",
        (dsu_program_id,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g1_id, dsu_course_ids["ENGL 101"]),
    )
    for k in ("ENGL 201", "ENGL 283", "ENGL 284"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g2_id, dsu_course_ids[k]),
        )

    # SDSU: ENGL subject + ENGL 101 only.
    sdsu_engl_id = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (sdsu_id,),
    ).lastrowid
    c.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name,
             credits_min, credits_max, description)
        VALUES (?, ?, '101', 'Freshman Composition', 3, 3, 'SDSU writing intro')
        """,
        (sdsu_id, sdsu_engl_id),
    )
    c.commit()
    yield c, dsu_id, sdsu_id, dsu_course_ids
    c.close()


def test_copy_program_no_other_schools(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-school DB → flow exits with a clear message and no input prompts."""
    conn, school_id, _ = ctx
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    programs.copy_program_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "No other schools" in out


def test_copy_program_resolves_existing_and_copies_missing(
    two_schools_ctx: tuple[sqlite3.Connection, int, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copy DSU's Goal 1 → SDSU. ENGL 101 already exists at SDSU (reuse).
    ENGL 201/283/284 are missing → copied with prereqs/coreqs blanked."""
    conn, dsu_id, sdsu_id, dsu_course_ids = two_schools_ctx

    # Inputs (target=SDSU): pick source school "1" (DSU is the only other),
    # pick source program "1" (Goal 1 is the only program), confirm "y".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "y"]),
    )
    programs.copy_program_flow(conn, sdsu_id)

    out = capsys.readouterr().out
    # Dry-run summary appeared.
    assert "Copy 'Goal 1: Written Communication'" in out
    assert "[SDSU]" in out
    # Subject not created (already exists at SDSU).
    assert "new subject" not in out
    # 3 new courses queued.
    assert "3 new course(s) will be added" in out
    # Resolution: 1 reuse, 3 copy.
    assert "1 match" in out
    assert "3 will be copied" in out

    # New SDSU program exists with same name + credits + 2 groups + 4 options.
    sdsu_prog = conn.execute(
        "SELECT id, description, total_credits FROM programs WHERE school_id = ? AND name = 'Goal 1: Written Communication'",
        (sdsu_id,),
    ).fetchone()
    assert sdsu_prog is not None
    assert sdsu_prog["description"] == "GenEd writing"
    assert sdsu_prog["total_credits"] == 6

    sdsu_groups = conn.execute(
        "SELECT id, name, rule_kind, rule_n FROM requirement_groups WHERE program_id = ? ORDER BY display_order",
        (sdsu_prog["id"],),
    ).fetchall()
    assert len(sdsu_groups) == 2
    assert sdsu_groups[0]["name"] == "Required"
    assert sdsu_groups[0]["rule_kind"] == "all"
    assert sdsu_groups[1]["name"] == "Choose one of"
    assert sdsu_groups[1]["rule_kind"] == "choose_n_courses"
    assert sdsu_groups[1]["rule_n"] == 1

    # ENGL 201/283/284 now exist at SDSU with blanked prereqs.
    new_201 = conn.execute(
        """
        SELECT cc.id, cc.name, cc.credits_min, cc.credits_max, cc.description,
               cc.prereqs_json, cc.coreqs_json
        FROM course_catalog cc JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ? AND s.code = 'ENGL' AND cc.course_number = '201'
        """,
        (sdsu_id,),
    ).fetchone()
    assert new_201 is not None
    assert new_201["name"] == "Composition II"
    assert new_201["credits_min"] == 3
    assert new_201["description"] == "Argumentative writing"
    # ADR-033: prereqs/coreqs blanked on copy.
    assert new_201["prereqs_json"] is None
    assert new_201["coreqs_json"] is None

    # SDSU's existing ENGL 101 was reused (not duplicated).
    n_engl_101_at_sdsu = conn.execute(
        """
        SELECT COUNT(*) AS n FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ? AND s.code = 'ENGL' AND cc.course_number = '101'
        """,
        (sdsu_id,),
    ).fetchone()["n"]
    assert n_engl_101_at_sdsu == 1

    # The "Required" group's option points at SDSU's ENGL 101 (the reused one,
    # which still has its original SDSU name "Freshman Composition").
    required_options = conn.execute(
        """
        SELECT cc.name FROM requirement_options ro
        JOIN course_catalog cc ON ro.course_id = cc.id
        WHERE ro.group_id = ?
        """,
        (sdsu_groups[0]["id"],),
    ).fetchall()
    assert len(required_options) == 1
    assert required_options[0]["name"] == "Freshman Composition"


def test_copy_program_creates_missing_subject(
    two_schools_ctx: tuple[sqlite3.Connection, int, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the source program references a subject SDSU doesn't have at all
    (e.g., DSU has CSC; SDSU doesn't yet), the copy auto-creates the subject."""
    conn, dsu_id, sdsu_id, dsu_course_ids = two_schools_ctx
    # Add a CSC subject + course at DSU and a separate program referencing it.
    csc_id = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (dsu_id,),
    ).lastrowid
    csc_150 = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '150', 'CS I', 3, 3)
        """,
        (dsu_id, csc_id),
    ).lastrowid
    # New program at DSU using the CSC course.
    prog_id = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'CS Major Core')", (dsu_id,)
    ).lastrowid
    g_id = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'all')",
        (prog_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_id, csc_150),
    )
    conn.commit()

    # SDSU has no CSC subject yet.
    assert conn.execute(
        "SELECT COUNT(*) FROM subjects WHERE school_id = ? AND code = 'CSC'",
        (sdsu_id,),
    ).fetchone()[0] == 0

    # Copy: source DSU (option 1), pick "CS Major Core" (programs sorted
    # alphabetically: "CS Major Core" then "Goal 1..." — so option 1).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "y"]),
    )
    programs.copy_program_flow(conn, sdsu_id)

    out = capsys.readouterr().out
    assert "1 new subject(s) will be created" in out
    assert "CSC — Computer Science" in out

    # SDSU now has CSC subject + CSC 150 course + the program.
    sdsu_csc = conn.execute(
        "SELECT id, name FROM subjects WHERE school_id = ? AND code = 'CSC'",
        (sdsu_id,),
    ).fetchone()
    assert sdsu_csc is not None
    assert sdsu_csc["name"] == "Computer Science"
    assert conn.execute(
        """
        SELECT COUNT(*) AS n FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ? AND s.code = 'CSC' AND cc.course_number = '150'
        """,
        (sdsu_id,),
    ).fetchone()["n"] == 1


def test_copy_program_name_collision_blocked(
    two_schools_ctx: tuple[sqlite3.Connection, int, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the target school already has a program with the source's name,
    copy is refused with a clear message before any writes happen."""
    conn, dsu_id, sdsu_id, _ = two_schools_ctx
    # Pre-create a same-named program at SDSU.
    conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1: Written Communication')",
        (sdsu_id,),
    )
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1"]),  # picks source school + program; planning blocks before confirm
    )
    programs.copy_program_flow(conn, sdsu_id)
    out = capsys.readouterr().out
    assert "already exists in the target school" in out

    # No new courses got added.
    n_sdsu_engl = conn.execute(
        """
        SELECT COUNT(*) AS n FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ? AND s.code = 'ENGL'
        """,
        (sdsu_id,),
    ).fetchone()["n"]
    assert n_sdsu_engl == 1  # just the original ENGL 101


def test_copy_program_user_declines_keeps_target_clean(
    two_schools_ctx: tuple[sqlite3.Connection, int, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User says no at the confirm prompt → no DB writes happen."""
    conn, dsu_id, sdsu_id, _ = two_schools_ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "n"]),  # source school, source program, decline
    )
    programs.copy_program_flow(conn, sdsu_id)

    # Target unchanged.
    assert conn.execute(
        "SELECT COUNT(*) FROM programs WHERE school_id = ?", (sdsu_id,)
    ).fetchone()[0] == 0
    n_sdsu_engl = conn.execute(
        """
        SELECT COUNT(*) AS n FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ?
        """,
        (sdsu_id,),
    ).fetchone()["n"]
    assert n_sdsu_engl == 1  # the pre-existing ENGL 101


def test_copy_program_all_options_already_exist(
    two_schools_ctx: tuple[sqlite3.Connection, int, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If every option in the source program already has a matching course
    in the target school, the dry-run says 0 will be copied."""
    conn, dsu_id, sdsu_id, _ = two_schools_ctx
    # Pre-populate SDSU with all 4 ENGL courses so nothing needs copying.
    sdsu_engl_id = conn.execute(
        "SELECT id FROM subjects WHERE school_id = ? AND code = 'ENGL'", (sdsu_id,),
    ).fetchone()["id"]
    for num in ("201", "283", "284"):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, 'X', 3, 3)
            """,
            (sdsu_id, sdsu_engl_id, num),
        )
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "y"]),
    )
    programs.copy_program_flow(conn, sdsu_id)
    out = capsys.readouterr().out
    # Plan summary: all 4 reuse, 0 copy.
    assert "4 match" in out
    assert "0 will be copied" in out
    # Sanity: no new courses appeared at SDSU beyond the 4 already there.
    n = conn.execute(
        """
        SELECT COUNT(*) AS n FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ? AND s.code = 'ENGL'
        """,
        (sdsu_id,),
    ).fetchone()["n"]
    assert n == 4


# --- ADR-048 step 2: type-driven authoring flows ---------------------------


def test_add_program_minor_no_extra_prompts(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: minor-type programs take no extra prompts beyond
    name/desc/credits/type."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["History Minor", "", "18", "2"]),  # type=minor (pos 2)
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type, parent_program_id, requires_specialization "
        "FROM programs WHERE name = 'History Minor'"
    ).fetchone()
    assert row["type"] == "minor"
    assert row["parent_program_id"] is None
    assert row["requires_specialization"] == 0


def test_add_program_certification_no_extra_prompts(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same as minor — certification takes no extra prompts."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Cybersecurity Cert", "", "12", "4"]),  # type=cert (pos 4)
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type FROM programs WHERE name = 'Cybersecurity Cert'"
    ).fetchone()
    assert row["type"] == "certification"


def test_add_program_other_no_extra_prompts(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`other` honors the shareable flag but takes no other prompts at
    program-add time (shareable is per-group, not per-program)."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Misc Bundle", "", "", "6"]),  # type=other (pos 6)
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type FROM programs WHERE name = 'Misc Bundle'"
    ).fetchone()
    assert row["type"] == "other"


def test_add_program_major_with_requires_specialization(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: type=major triggers a requires_specialization yes/no
    prompt. 'y' stores 1; 'n' stores 0."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["CS BS", "", "120", "1", "y"]),  # type=major + requires=y
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type, requires_specialization FROM programs WHERE name = 'CS BS'"
    ).fetchone()
    assert row["type"] == "major"
    assert row["requires_specialization"] == 1


def test_add_program_specialization_no_eligible_parent_cancels(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: a specialization needs a parent. When no eligible
    parent exists at this school, the flow cancels with a clear message
    and no row is inserted."""
    conn, school_id, _ = ctx
    # No programs exist yet → picker has nothing to offer.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Software Eng Spec", "", "", "5"]),  # type=specialization
    )
    programs.add_program_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "needs a parent program" in out
    n = conn.execute(
        "SELECT COUNT(*) FROM programs WHERE school_id = ?", (school_id,)
    ).fetchone()[0]
    assert n == 0


def test_add_program_specialization_picks_parent(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Specialization happy-path: parent CS BS exists, user picks it."""
    conn, school_id, _ = ctx
    parent_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    conn.commit()
    # Inputs: name, desc blank, credits blank, type=specialization (5),
    # parent picker pick "1" (CS BS — only eligible parent).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["CS-SE Specialization", "", "", "5", "1"]),
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type, parent_program_id "
        "FROM programs WHERE name = 'CS-SE Specialization'"
    ).fetchone()
    assert row["type"] == "specialization"
    assert row["parent_program_id"] == parent_id


def test_add_program_specialization_filters_out_other_specs_from_parent_picker(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: specs of specs aren't supported. The parent picker
    excludes type='specialization' rows."""
    conn, school_id, _ = ctx
    cs_bs = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    # Existing specialization. Should NOT appear in the picker for the new spec.
    conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-AI Spec', 'specialization', ?)",
        (school_id, cs_bs),
    )
    conn.commit()
    # Pick "1" — should be CS BS (the only non-spec program at this school).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["CS-SE Specialization", "", "", "5", "1"]),
    )
    programs.add_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT parent_program_id FROM programs WHERE name = 'CS-SE Specialization'"
    ).fetchone()
    assert row["parent_program_id"] == cs_bs


def test_delete_program_refuses_when_specs_point_at_it(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: delete refuses with explicit message when one or more
    specializations point at this program. ON DELETE RESTRICT enforces
    this at the SQL layer too, but the UI catches it pre-flight for a
    clearer error."""
    conn, school_id, _ = ctx
    cs_bs = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE Spec', 'specialization', ?)",
        (school_id, cs_bs),
    )
    conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-AI Spec', 'specialization', ?)",
        (school_id, cs_bs),
    )
    conn.commit()
    # Pick "1" — CS BS, sorts first alphabetically. No confirmation prompt
    # should fire because we refuse before reaching it.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    programs.delete_program_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "Refused" in out
    assert "2 specialization" in out
    # CS BS still exists.
    assert conn.execute(
        "SELECT COUNT(*) FROM programs WHERE id = ?", (cs_bs,)
    ).fetchone()[0] == 1


def test_add_group_shareable_prompt_suppressed_for_gen_ed(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: gen_ed groups never share. The Add Group flow skips
    the shareable prompt; the stored value is 0."""
    conn, school_id, _ = ctx
    pid = conn.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'GenEd Goal 1', 'gen_ed')",
        (school_id,),
    ).lastrowid
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",         # pick program
            "2",         # Add group
            "Required",  # name
            "1",         # rule_kind: all
            # NO shareable prompt — type override
            "0",         # done with option sub-loop
            "0",         # back from edit menu
        ]),
    )
    programs.edit_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT shareable FROM requirement_groups WHERE program_id = ?", (pid,)
    ).fetchone()
    assert row["shareable"] == 0


def test_add_group_shareable_prompt_suppressed_for_minor(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Minor groups always share at audit time, prompt suppressed at authoring."""
    conn, school_id, _ = ctx
    pid = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'History Minor', 'minor')",
        (school_id,),
    ).lastrowid
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1", "2", "Required", "1",
            "0", "0",
        ]),
    )
    programs.edit_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT shareable FROM requirement_groups WHERE program_id = ?", (pid,)
    ).fetchone()
    # Stored value is 0 since the prompt was suppressed; runtime override
    # forces effective shareable=true for minors.
    assert row["shareable"] == 0


def test_add_group_shareable_prompt_fires_for_major(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: major-type honors the flag; the prompt fires.
    Test both 'y' and 'n' answers store correctly."""
    conn, school_id, _ = ctx
    pid = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'CS BS', 'major')",
        (school_id,),
    ).lastrowid
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1", "2", "Electives Group", "1",
            "y",  # shareable: yes
            "0", "0",
        ]),
    )
    programs.edit_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT shareable FROM requirement_groups WHERE program_id = ?", (pid,)
    ).fetchone()
    assert row["shareable"] == 1


def test_edit_program_change_type_major_to_specialization(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: changing type to specialization triggers a parent picker.
    Without an eligible parent, the type change cancels and old type is kept."""
    conn, school_id, _ = ctx
    parent_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'Parent Major', 'major', 1)",
        (school_id,),
    ).lastrowid
    target_id = conn.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'Target', 'major')",
        (school_id,),
    ).lastrowid
    conn.commit()
    # Pick the second program (Target sorts after Parent Major). Edit fields,
    # change type to specialization, parent picker offers Parent Major.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "2",  # pick "Target"
            "1",  # Edit fields
            "",   # keep name
            "",   # keep description
            "",   # keep credits
            "y",  # change type
            "5",  # type: specialization
            "1",  # parent picker → Parent Major (only eligible non-spec)
            "0",  # back
        ]),
    )
    programs.edit_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type, parent_program_id FROM programs WHERE id = ?", (target_id,)
    ).fetchone()
    assert row["type"] == "specialization"
    assert row["parent_program_id"] == parent_id


def test_edit_program_change_type_specialization_to_other_clears_parent(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching out of specialization clears parent_program_id (forced to NULL
    because the CHECK requires non-spec types to have NULL parent)."""
    conn, school_id, _ = ctx
    parent_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'Parent', 'major', 1)",
        (school_id,),
    ).lastrowid
    spec_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'Spec', 'specialization', ?)",
        (school_id, parent_id),
    ).lastrowid
    conn.commit()
    # Pick "Spec" (sorts second alphabetically: Parent, Spec).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "2",  # pick "Spec"
            "1",  # Edit fields
            "", "", "",  # keep name, desc, credits
            "y", "6",     # change type → other (pos 6)
            "0",  # back
        ]),
    )
    programs.edit_program_flow(conn, school_id)
    row = conn.execute(
        "SELECT type, parent_program_id FROM programs WHERE id = ?", (spec_id,)
    ).fetchone()
    assert row["type"] == "other"
    assert row["parent_program_id"] is None


def test_copy_program_refuses_specializations(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: copying a specialization across schools is refused.
    Specializations are tied to a same-school parent via FK."""
    conn, dsu_id, _ = ctx
    # Add a second school as the copy target.
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    sdsu_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('SDSU','SDSU',?)",
        (scale_id,),
    ).lastrowid
    parent_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'Parent', 'major', 1)",
        (dsu_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE Spec', 'specialization', ?)",
        (dsu_id, parent_id),
    )
    conn.commit()
    # Inputs: source school pick "1" (DSU is the only other school).
    # Source program picker: pick "1" — sorted: CS-SE Spec / Parent.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # source school: DSU
            "1",  # source program: first by name = "CS-SE Spec"
        ]),
    )
    programs.copy_program_flow(conn, sdsu_id)
    out = capsys.readouterr().out
    assert "Refused" in out
    assert "specialization" in out.lower()
    # SDSU has no programs.
    n = conn.execute(
        "SELECT COUNT(*) FROM programs WHERE school_id = ?", (sdsu_id,)
    ).fetchone()[0]
    assert n == 0


def test_copy_program_carries_through_type_and_shareable(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-048: copying a non-specialization program brings type,
    requires_specialization, and per-group shareable across."""
    conn, dsu_id, ids = ctx
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    sdsu_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('SDSU','SDSU',?)",
        (scale_id,),
    ).lastrowid
    # Mirror ENGL subject + course at SDSU so the option resolves.
    sdsu_engl = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (sdsu_id,),
    ).lastrowid
    sdsu_engl_101 = conn.execute(
        "INSERT INTO course_catalog "
        "(school_id, subject_id, course_number, name, credits_min, credits_max) "
        "VALUES (?, ?, '101', 'Composition I', 3, 3)",
        (sdsu_id, sdsu_engl),
    ).lastrowid
    src_pid = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (dsu_id,),
    ).lastrowid
    src_gid = conn.execute(
        "INSERT INTO requirement_groups "
        "(program_id, name, rule_kind, rule_n, shareable) "
        "VALUES (?, 'Electives', 'choose_n_courses', 1, 1)",
        (src_pid,),
    ).lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (src_gid, ids["ENGL 101"]),
    )
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # source school: DSU
            "1",  # source program: CS BS
            "y",  # confirm copy
        ]),
    )
    programs.copy_program_flow(conn, sdsu_id)
    row = conn.execute(
        "SELECT type, requires_specialization, parent_program_id "
        "FROM programs WHERE school_id = ? AND name = 'CS BS'",
        (sdsu_id,),
    ).fetchone()
    assert row["type"] == "major"
    assert row["requires_specialization"] == 1
    assert row["parent_program_id"] is None
    # Group shareable carried through.
    g_row = conn.execute(
        """
        SELECT rg.shareable FROM requirement_groups rg
        JOIN programs p ON rg.program_id = p.id
        WHERE p.school_id = ? AND p.name = 'CS BS'
        """,
        (sdsu_id,),
    ).fetchone()
    assert g_row["shareable"] == 1


def test_render_program_detail_shows_type_and_parent(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Per ADR-048: rendering surfaces type label, parent name (when spec),
    and the requires-specialization annotation (when major)."""
    conn, school_id, _ = ctx
    parent_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    spec_id = conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE Spec', 'specialization', ?)",
        (school_id, parent_id),
    ).lastrowid
    conn.commit()

    # Render the major.
    programs._render_program_detail(conn, parent_id)
    out = capsys.readouterr().out
    assert "[Major]" in out
    assert "Requires a specialization" in out

    # Render the specialization.
    programs._render_program_detail(conn, spec_id)
    out = capsys.readouterr().out
    assert "[Specialization]" in out
    assert "Specialization of: CS BS" in out


def test_render_group_header_shows_shareable_when_set(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """`_format_group_header` annotates shareable=1 with `[shareable]`.
    Authoring intent only — audit-time effective semantics is computed
    elsewhere (`_compute_effective_shareable`, step 3)."""
    conn, school_id, _ = ctx
    pid = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'P', 'major')",
        (school_id,),
    ).lastrowid
    gid = conn.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind, shareable) "
        "VALUES (?, 'G', 'all', 1)",
        (pid,),
    ).lastrowid
    conn.commit()
    g = conn.execute(
        "SELECT name, rule_kind, rule_n, shareable FROM requirement_groups WHERE id = ?",
        (gid,),
    ).fetchone()
    header = programs._format_group_header(g)
    assert "[shareable]" in header
    # Flip to 0 — annotation gone.
    conn.execute("UPDATE requirement_groups SET shareable = 0 WHERE id = ?", (gid,))
    conn.commit()
    g2 = conn.execute(
        "SELECT name, rule_kind, rule_n, shareable FROM requirement_groups WHERE id = ?",
        (gid,),
    ).fetchone()
    header2 = programs._format_group_header(g2)
    assert "[shareable]" not in header2

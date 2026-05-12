"""Tests for the program audit engine (per ADR-045).

Coverage of `audit.program.evaluate_program` and its helpers:
  - rule_kind dispatch: `all`, `choose_n_courses`, `choose_n_credits`.
  - `choose_n_credits` uses the satisfying class's actual credits, not
    the catalog's `credits_min` (the registrar's transcript number).
  - `_class_satisfies_option` cross-school equivalence per ADR-040
    (matching by `(subject_code, course_number)`, not catalog id).
  - Replaced classes (per ADR-007) are excluded from satisfying
    options; only the replacement counts.
  - Status markers for in-progress / planned / registered classes per
    user's #3 ruling (count with marker, so the user sees what's
    projected vs. earned).
  - Withdrawn / dropped never satisfy.
  - Passing-grade threshold semantics including non-GPA codes per
    ADR-043 (CR accepted under NULL passing_grade, rejected under a
    numeric one).
  - `_find_cross_program_overlap` filters to assigned programs only
    and excludes the program currently being audited.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db
from student_planner.audit import evaluate_assigned_programs, evaluate_program
from student_planner.audit.program import (
    _check_specialization_requirement,
    _class_satisfies_option,
    _compute_effective_shareable,
    _find_cross_program_overlap,
)
from tests.conftest import insert_class_with_catalog


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, dict[str, int]]]:
    """One school (DSU, passing C) with a small program:
        Group "Core" — rule `all` over CSC 100 + CSC 200.
        Group "Electives" — rule `choose_n_courses` n=2 over CSC 300 / CSC 310 / CSC 320.
        Group "Credit electives" — rule `choose_n_credits` n=6 over CSC 400 (1-3 cr) and CSC 410 (3 cr).
    Plus a second program "Networking" with a single group sharing CSC 100.
    """
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('DSU', 'DSU', ?, 'C')",
        (scale_id,),
    ).lastrowid
    # Single-row student.
    c.execute(
        """
        INSERT INTO student_info (id, name, email, student_id, current_school_id)
        VALUES (1, 'Eric', 'e@e.com', 'EE', ?)
        """,
        (school_id,),
    )
    subj_id = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    ).lastrowid

    courses: dict[str, int] = {}

    def add_course(num: str, name: str, cmin: int = 3, cmax: int = 3) -> int:
        cur = c.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (school_id, subj_id, num, name, cmin, cmax),
        )
        courses[f"CSC {num}"] = cur.lastrowid
        return cur.lastrowid

    add_course("100", "Intro CS")
    add_course("200", "CS II")
    add_course("300", "Algorithms")
    add_course("310", "OS")
    add_course("320", "Networking")
    add_course("400", "Independent Study", cmin=1, cmax=3)
    add_course("410", "Capstone")

    program_id = c.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'BS-CS')",
        (school_id,),
    ).lastrowid
    g_core = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'Core', 1, 'all')",
        (program_id,),
    ).lastrowid
    for code in ("CSC 100", "CSC 200"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_core, courses[code]),
        )
    g_elec = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Electives', 2, 'choose_n_courses', 2)",
        (program_id,),
    ).lastrowid
    for code in ("CSC 300", "CSC 310", "CSC 320"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_elec, courses[code]),
        )
    g_credit = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Credit electives', 3, 'choose_n_credits', 6)",
        (program_id,),
    ).lastrowid
    for code in ("CSC 400", "CSC 410"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_credit, courses[code]),
        )

    # Second program for cross-program overlap testing.
    net_program = c.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Networking Minor')",
        (school_id,),
    ).lastrowid
    g_net = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'Net Core', 1, 'all')",
        (net_program,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_net, courses["CSC 100"]),
    )

    c.commit()
    yield c, {
        "school_id": school_id,
        "program_id": program_id,
        "net_program": net_program,
        "courses": courses,
        "g_core": g_core,
        "g_elec": g_elec,
        "g_credit": g_credit,
    }
    c.close()


# --- evaluate_program: empty path -------------------------------------------


def test_evaluate_program_empty_no_classes(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Fresh program with nothing taken yet → every group unsatisfied,
    every option has match=None, summary not fully_satisfied."""
    c, ids = ctx
    result = evaluate_program(c, ids["program_id"])
    assert result["program"]["name"] == "BS-CS"
    assert result["summary"]["fully_satisfied"] is False
    assert result["summary"]["satisfied_groups"] == 0
    for group in result["groups"]:
        assert group["satisfied"] is False
        for option in group["options"]:
            assert option["match"] is None


# --- rule `all` -------------------------------------------------------------


def test_all_group_satisfied_with_completed_classes(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="B",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    assert core["satisfied"] is True
    assert core["satisfied_count"] == 2
    assert core["required_count"] == 2


def test_all_group_unsatisfied_when_one_below_threshold(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Passing grade is C; a D in CSC 200 should NOT satisfy."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="D",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    assert core["satisfied"] is False
    csc200 = next(o for o in core["options"] if o["course_number"] == "200")
    assert csc200["match"] is None


# --- rule `choose_n_courses` ------------------------------------------------


def test_choose_n_courses_partial(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 300", name="Algorithms",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    elec = next(g for g in result["groups"] if g["name"] == "Electives")
    assert elec["satisfied"] is False
    assert elec["satisfied_count"] == 1
    assert elec["required_count"] == 2


def test_choose_n_courses_exact(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    for num in ("300", "310"):
        insert_class_with_catalog(
            c, school_id=ids["school_id"], code=f"CSC {num}",
            name=f"CSC {num}", status="completed", final_grade="B",
            semester_year=2024, semester_season="Fall",
        )
    result = evaluate_program(c, ids["program_id"])
    elec = next(g for g in result["groups"] if g["name"] == "Electives")
    assert elec["satisfied"] is True


# --- rule `choose_n_credits` -----------------------------------------------


def test_choose_n_credits_uses_actual_class_credits(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """CSC 400 catalog is 1–3 cr (variable). User took it for 3 cr.
    Combined with CSC 410 (3 cr) the group's required 6 cr is met."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 400",
        name="Independent Study", credits=3,
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 410", name="Capstone",
        credits=3, status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    cr_grp = next(g for g in result["groups"] if g["name"] == "Credit electives")
    assert cr_grp["satisfied"] is True
    assert cr_grp["earned_credits"] == 6


def test_choose_n_credits_variable_credit_actual_below_threshold(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """CSC 400 taken for only 1 cr → group unsatisfied even though the
    catalog allows up to 3 cr (we use *actual* not catalog)."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 400",
        name="Independent Study", credits=1,
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 410", name="Capstone",
        credits=3, status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    cr_grp = next(g for g in result["groups"] if g["name"] == "Credit electives")
    assert cr_grp["earned_credits"] == 4
    assert cr_grp["satisfied"] is False


# --- status markers (in_progress / planned / registered) -------------------


def test_in_progress_class_satisfies_with_marker(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="in_progress",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"] is not None
    assert csc100["match"]["status"] == "in_progress"
    assert csc100["match"]["marker"] == "(in progress)"


def test_planned_class_satisfies_with_marker(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="planned",
        semester_year=2025, semester_season="Spring",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"] is not None
    assert csc100["match"]["marker"] == "(planned)"


def test_registered_class_satisfies_with_marker(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="registered",
        semester_year=2025, semester_season="Spring",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"]["marker"] == "(registered)"


def test_completed_beats_planned_for_best_match(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When both a completed and a planned class match, completed wins."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="planned",
        semester_year=2025, semester_season="Spring",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"]["status"] == "completed"
    assert csc100["match"]["marker"] is None


# --- withdrawn / dropped: never satisfy ------------------------------------


def test_withdrawn_class_does_not_satisfy(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="withdrawn",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"] is None


# --- replaced classes: excluded -------------------------------------------


def test_replaced_class_does_not_satisfy(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, ids = ctx
    orig = insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="F",
        semester_year=2023, semester_season="Fall",
    )
    repeat = insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    c.execute(
        "UPDATE classes SET replaced_by_class_id = ? WHERE id = ?",
        (repeat, orig),
    )
    c.commit()
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    # The replacement (A) should be the satisfying match, not the F.
    assert csc100["match"]["class_id"] == repeat


# --- cross-school equivalence (ADR-040) -----------------------------------


def test_cross_school_class_satisfies_program_option(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """STC ENGL 101 should satisfy a DSU program's ENGL 101 option."""
    c, ids = ctx
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    stc_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('STC', 'STC', ?, 'C')",
        (scale_id,),
    ).lastrowid
    # Add ENGL 101 to DSU catalog and as a program option.
    dsu_subj = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (ids["school_id"],),
    ).lastrowid
    dsu_engl101 = c.execute(
        "INSERT INTO course_catalog "
        "(school_id, subject_id, course_number, name, credits_min, credits_max) "
        "VALUES (?, ?, '101', 'Composition I', 3, 3)",
        (ids["school_id"], dsu_subj),
    ).lastrowid
    g = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'GenEd English', 99, 'all')",
        (ids["program_id"],),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g, dsu_engl101),
    )
    c.commit()
    # Add ENGL 101 at STC, taken with grade B.
    insert_class_with_catalog(
        c, school_id=stc_id, code="ENGL 101", name="Composition I",
        status="completed", final_grade="B",
        semester_year=2009, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    eng_grp = next(g for g in result["groups"] if g["name"] == "GenEd English")
    engl101 = next(o for o in eng_grp["options"] if o["course_number"] == "101")
    assert engl101["match"] is not None
    assert engl101["match"]["school_abbr"] == "STC"


# --- non-GPA codes (ADR-043) ------------------------------------------------


def test_non_gpa_code_accepted_when_passing_grade_null(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """A school with NULL passing_grade accepts non-GPA codes (CR, P)
    as satisfying a program option, since credit was earned."""
    c, ids = ctx
    # Re-set DSU's passing_grade to NULL.
    c.execute(
        "UPDATE schools SET passing_grade = NULL WHERE id = ?",
        (ids["school_id"],),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="P",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"] is not None


def test_non_gpa_code_rejected_when_passing_grade_numeric(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """DSU's passing_grade is C (numeric points). A CR can't be compared
    to that, so it doesn't satisfy."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="CR",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    csc100 = next(o for o in core["options"] if o["course_number"] == "100")
    assert csc100["match"] is None


# --- _find_cross_program_overlap -------------------------------------------


def test_cross_program_overlap_only_assigned_programs(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """If Networking is NOT assigned, CSC 100 has no overlap from BS-CS's
    perspective. After assigning Networking, the overlap appears.

    Reactivated in ADR-048 step 4: `_find_cross_program_overlap` doesn't
    actually need `sp.role` (only joins on `sp.program_id`); the role
    column wasn't load-bearing here. The skip was conservative coverage
    — these tests exercise the same INSERT shape that step 1's schema
    rebuild changed."""
    c, ids = ctx
    csc100 = ids["courses"]["CSC 100"]
    # Initially no programs assigned.
    overlap = _find_cross_program_overlap(c, csc100, exclude_program_id=ids["program_id"])
    assert overlap == []
    # Assign Networking → CSC 100 now overlaps from BS-CS's POV.
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["net_program"],),
    )
    c.commit()
    overlap = _find_cross_program_overlap(c, csc100, exclude_program_id=ids["program_id"])
    assert len(overlap) == 1
    assert overlap[0]["program_name"] == "Networking Minor"


def test_cross_program_overlap_excludes_self(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Self-overlap is suppressed: when auditing program X, an option
    that's also in program X (logically impossible if no self-loop) or
    in itself doesn't show as overlap.

    Reactivated in ADR-048 step 4 — see the companion test above for the
    rationale."""
    c, ids = ctx
    # Assign BS-CS itself, then ask for overlap excluding BS-CS.
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["program_id"],),
    )
    c.commit()
    csc100 = ids["courses"]["CSC 100"]
    overlap = _find_cross_program_overlap(c, csc100, exclude_program_id=ids["program_id"])
    # BS-CS should be excluded from its own audit's overlap list.
    assert overlap == []


# --- _class_satisfies_option direct unit -----------------------------------


def test_class_satisfies_option_returns_none_when_no_class(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, _ = ctx
    match = _class_satisfies_option(
        c, subject_code="CSC", course_number="999",
        target_passing_grade="C",
    )
    assert match is None


# --- per-class allocation across groups (ADR-046) --------------------------


@pytest.fixture
def alloc_ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, dict[str, int]]]:
    """Program with overlap between groups, mirroring the live-DB case
    Eric reported (POLS 100 in two `choose_n_courses` groups).

    Group A "Civic Engagement" — choose 1 of: POLS 100, POLS 210.
    Group B "Social Sciences" — choose 1 of: POLS 100, SOC 100, SOC 150.

    POLS 100 is the only candidate that satisfies Group A; Group B has
    multiple candidates. Scarcity-greedy should give POLS 100 to A.
    """
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('DSU', 'DSU', ?, 'C')",
        (scale_id,),
    ).lastrowid
    c.execute(
        """
        INSERT INTO student_info (id, name, email, student_id, current_school_id)
        VALUES (1, 'Eric', 'e@e.com', 'EE', ?)
        """,
        (school_id,),
    )
    pols = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'POLS', 'Political Science')",
        (school_id,),
    ).lastrowid
    soc = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'SOC', 'Sociology')",
        (school_id,),
    ).lastrowid
    courses: dict[str, int] = {}
    for subj_id, num, name in [
        (pols, "100", "American Government"),
        (pols, "210", "State and Local Government"),
        (soc, "100", "Intro to Sociology"),
        (soc, "150", "Social Problems"),
    ]:
        cur = c.execute(
            "INSERT INTO course_catalog "
            "(school_id, subject_id, course_number, name, credits_min, credits_max) "
            "VALUES (?, ?, ?, ?, 3, 3)",
            (school_id, subj_id, num, name),
        )
        if subj_id == pols:
            courses[f"POLS {num}"] = cur.lastrowid
        else:
            courses[f"SOC {num}"] = cur.lastrowid

    program_id = c.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 3')",
        (school_id,),
    ).lastrowid
    g_civic = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Civic Engagement', 1, 'choose_n_courses', 1)",
        (program_id,),
    ).lastrowid
    for code in ("POLS 100", "POLS 210"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_civic, courses[code]),
        )
    g_social = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Social Sciences', 2, 'choose_n_courses', 1)",
        (program_id,),
    ).lastrowid
    for code in ("POLS 100", "SOC 100", "SOC 150"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_social, courses[code]),
        )
    c.commit()
    yield c, {
        "school_id": school_id,
        "program_id": program_id,
        "g_civic": g_civic,
        "g_social": g_social,
        "courses": courses,
    }
    c.close()


def test_alloc_class_in_two_groups_assigned_to_scarcer_group(
    alloc_ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """POLS 100 is the only satisfier in the Civic Engagement group
    (scarcity = 1 candidate); Social Sciences has 3 candidates. With
    only POLS 100 taken, allocator should give it to Civic Engagement
    and leave Social Sciences unsatisfied (no other class taken yet)."""
    c, ids = alloc_ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="POLS 100",
        name="American Government", status="completed", final_grade="A",
        semester_year=2025, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    civic = next(g for g in result["groups"] if g["name"] == "Civic Engagement")
    social = next(g for g in result["groups"] if g["name"] == "Social Sciences")
    civic_pols = next(o for o in civic["options"] if o["course_number"] == "100")
    social_pols = next(o for o in social["options"] if o["course_number"] == "100")

    # POLS 100 went to the scarcer (civic) group.
    assert civic_pols["match"] is not None
    assert civic_pols["match_reassigned_to"] is None
    assert civic["satisfied"] is True

    # Social Sciences has POLS 100 reassigned, no other satisfier yet.
    assert social_pols["match"] is None
    assert social_pols["match_reassigned_to"] is not None
    assert social_pols["match_reassigned_to"]["group_name"] == "Civic Engagement"
    assert social["satisfied"] is False


def test_alloc_two_classes_satisfy_both_groups(
    alloc_ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When both POLS 100 and SOC 100 are taken: POLS 100 to Civic
    (scarcer), SOC 100 to Social Sciences. Both groups satisfied."""
    c, ids = alloc_ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="POLS 100",
        name="American Government", status="completed", final_grade="A",
        semester_year=2025, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="SOC 100",
        name="Intro to Sociology", status="completed", final_grade="B",
        semester_year=2025, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    civic = next(g for g in result["groups"] if g["name"] == "Civic Engagement")
    social = next(g for g in result["groups"] if g["name"] == "Social Sciences")
    assert civic["satisfied"] is True
    assert social["satisfied"] is True
    civic_pols = next(o for o in civic["options"] if o["course_number"] == "100")
    social_soc = next(o for o in social["options"] if o["course_number"] == "100"
                      and o["subject_code"] == "SOC")
    assert civic_pols["match"] is not None
    assert social_soc["match"] is not None


def test_alloc_satisfied_count_capped_at_rule_n(
    alloc_ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Eric's bug: 'Satisfied: 3 of 1 courses' is impossible with
    allocation. Even when multiple classes could satisfy a single-pick
    group, the displayed count caps at rule_n."""
    c, ids = alloc_ctx
    # Two classes that both satisfy the Social Sciences group (both
    # listed there). Allocation gives one to that group.
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="SOC 100",
        name="Intro to Sociology", status="completed", final_grade="A",
        semester_year=2025, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="SOC 150",
        name="Social Problems", status="completed", final_grade="B",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    social = next(g for g in result["groups"] if g["name"] == "Social Sciences")
    assert social["satisfied"] is True
    # Display caps at rule_n=1, never 2 or 3.
    assert social["satisfied_count"] == 1
    assert social["required_count"] == 1


def test_alloc_all_group_takes_priority_over_choose_n(tmp_path: Path) -> None:
    """A class required by an `all` group must be allocated there even
    if a `choose_n_courses` group has it as a one-of-many option, and
    the choose_n group should not double-count."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('DSU', 'DSU', ?, 'C')",
        (scale_id,),
    ).lastrowid
    c.execute(
        "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
        "VALUES (1, 'E', 'e@e.com', 'EE', ?)",
        (school_id,),
    )
    subj = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CS')",
        (school_id,),
    ).lastrowid
    csc100 = c.execute(
        "INSERT INTO course_catalog "
        "(school_id, subject_id, course_number, name, credits_min, credits_max) "
        "VALUES (?, ?, '100', 'Intro CS', 3, 3)",
        (school_id, subj),
    ).lastrowid
    csc200 = c.execute(
        "INSERT INTO course_catalog "
        "(school_id, subject_id, course_number, name, credits_min, credits_max) "
        "VALUES (?, ?, '200', 'CS II', 3, 3)",
        (school_id, subj),
    ).lastrowid
    program_id = c.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Mixed')",
        (school_id,),
    ).lastrowid
    g_required = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'Required', 1, 'all')",
        (program_id,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_required, csc100),
    )
    g_elective = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Pick One', 2, 'choose_n_courses', 1)",
        (program_id,),
    ).lastrowid
    for cid in (csc100, csc200):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_elective, cid),
        )
    c.commit()
    insert_class_with_catalog(
        c, school_id=school_id, code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    result = evaluate_program(c, program_id)
    required = next(g for g in result["groups"] if g["name"] == "Required")
    elective = next(g for g in result["groups"] if g["name"] == "Pick One")
    # Required `all` group got CSC 100.
    assert required["satisfied"] is True
    # Elective group has CSC 100 reassigned, CSC 200 not taken — unsatisfied.
    elec_csc100 = next(o for o in elective["options"] if o["course_number"] == "100")
    assert elec_csc100["match"] is None
    assert elec_csc100["match_reassigned_to"] is not None
    assert elec_csc100["match_reassigned_to"]["group_name"] == "Required"
    assert elective["satisfied"] is False
    c.close()


def test_alloc_tie_break_by_display_order(
    alloc_ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When two `choose_n_courses` groups have identical scarcity (both
    have only POLS 100 as a candidate), the lower display_order wins.

    Set up: a third group (display_order 3) where POLS 100 is also the
    only satisfier — Civic (display 1) and the new group (display 3)
    are tied. Civic should win.
    """
    c, ids = alloc_ctx
    g_extra = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Bonus Civic Group', 3, 'choose_n_courses', 1)",
        (ids["program_id"],),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_extra, ids["courses"]["POLS 100"]),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="POLS 100",
        name="American Government", status="completed", final_grade="A",
        semester_year=2025, semester_season="Fall",
    )
    result = evaluate_program(c, ids["program_id"])
    civic = next(g for g in result["groups"] if g["name"] == "Civic Engagement")
    extra = next(g for g in result["groups"] if g["name"] == "Bonus Civic Group")
    # Civic (display_order 1) wins the tie.
    assert civic["satisfied"] is True
    assert extra["satisfied"] is False
    extra_pols = next(o for o in extra["options"] if o["course_number"] == "100")
    assert extra_pols["match_reassigned_to"]["group_name"] == "Civic Engagement"


# --- ADR-048 step 3: _compute_effective_shareable truth table -------------


def test_compute_effective_shareable_gen_ed_always_false() -> None:
    """gen_ed groups never share, regardless of authored flag."""
    assert _compute_effective_shareable("gen_ed", 0) is False
    assert _compute_effective_shareable("gen_ed", 1) is False
    assert _compute_effective_shareable("gen_ed", True) is False


def test_compute_effective_shareable_minor_always_true() -> None:
    """minor groups always share."""
    assert _compute_effective_shareable("minor", 0) is True
    assert _compute_effective_shareable("minor", 1) is True


def test_compute_effective_shareable_certification_always_true() -> None:
    """certification groups always share — same logic as minor."""
    assert _compute_effective_shareable("certification", 0) is True
    assert _compute_effective_shareable("certification", 1) is True


def test_compute_effective_shareable_major_honors_flag() -> None:
    """major honors the authored shareable flag."""
    assert _compute_effective_shareable("major", 0) is False
    assert _compute_effective_shareable("major", 1) is True


def test_compute_effective_shareable_specialization_honors_flag() -> None:
    """specialization honors the authored shareable flag."""
    assert _compute_effective_shareable("specialization", 0) is False
    assert _compute_effective_shareable("specialization", 1) is True


def test_compute_effective_shareable_other_honors_flag() -> None:
    """other honors the authored shareable flag (default authoring intent)."""
    assert _compute_effective_shareable("other", 0) is False
    assert _compute_effective_shareable("other", 1) is True


# --- ADR-048 step 3: evaluate_program result-shape additions --------------


def test_evaluate_program_surfaces_type_and_spec_fields(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048: result['program'] now carries type / parent_program_id /
    requires_specialization."""
    c, ids = ctx
    # The fixture's BS-CS program defaults to type='major' (DEFAULT clause)
    # with parent_program_id=NULL and requires_specialization=0. Update one
    # to explicit values so we know the SELECT pulls them through.
    c.execute(
        "UPDATE programs SET type = 'major', requires_specialization = 1 "
        "WHERE id = ?",
        (ids["program_id"],),
    )
    c.commit()
    result = evaluate_program(c, ids["program_id"])
    assert result["program"]["type"] == "major"
    assert result["program"]["parent_program_id"] is None
    assert result["program"]["requires_specialization"] is True


def test_evaluate_program_surfaces_per_group_shareable(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048: each group has both `shareable` (authored) and
    `effective_shareable` (post-type-override)."""
    c, ids = ctx
    # Mark the Electives group as shareable=1 in the major program
    # (default type is major → flag honored).
    c.execute(
        "UPDATE requirement_groups SET shareable = 1 WHERE id = ?",
        (ids["g_elec"],),
    )
    c.commit()
    result = evaluate_program(c, ids["program_id"])
    elec = next(g for g in result["groups"] if g["name"] == "Electives")
    core = next(g for g in result["groups"] if g["name"] == "Core")
    assert elec["shareable"] is True
    assert elec["effective_shareable"] is True
    assert core["shareable"] is False
    assert core["effective_shareable"] is False


def test_evaluate_program_effective_shareable_overridden_for_gen_ed(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Authoring shareable=1 on a gen_ed program's group → effective is
    still False per the type override."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'gen_ed' WHERE id = ?", (ids["program_id"],)
    )
    c.execute(
        "UPDATE requirement_groups SET shareable = 1 WHERE id = ?",
        (ids["g_core"],),
    )
    c.commit()
    result = evaluate_program(c, ids["program_id"])
    core = next(g for g in result["groups"] if g["name"] == "Core")
    assert core["shareable"] is True
    assert core["effective_shareable"] is False


def test_evaluate_program_effective_shareable_overridden_for_minor(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Authoring shareable=0 on a minor program's group → effective is
    still True per the type override."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'minor' WHERE id = ?", (ids["program_id"],)
    )
    c.commit()
    result = evaluate_program(c, ids["program_id"])
    for group in result["groups"]:
        assert group["shareable"] is False  # authored intent
        assert group["effective_shareable"] is True  # type override


# --- ADR-048 step 3: consumed_class_ids parameter -------------------------


def test_evaluate_program_consumed_class_excluded(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When a class id is in `consumed_class_ids`, the option that would
    have matched it via _class_satisfies_option finds nothing instead."""
    c, ids = ctx
    csc100_class_id = insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    # Without consumption: Core is fully satisfied.
    result_unconsumed = evaluate_program(c, ids["program_id"])
    core = next(g for g in result_unconsumed["groups"] if g["name"] == "Core")
    assert core["satisfied"] is True
    # With CSC 100 consumed: Core has only CSC 200 matched → not satisfied.
    result_consumed = evaluate_program(
        c, ids["program_id"], consumed_class_ids={csc100_class_id}
    )
    core2 = next(g for g in result_consumed["groups"] if g["name"] == "Core")
    assert core2["satisfied"] is False
    csc100_opt = next(
        o for o in core2["options"] if o["course_number"] == "100"
    )
    assert csc100_opt["match"] is None


def test_evaluate_program_empty_consumed_set_unchanged(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """`consumed_class_ids=set()` (empty set) is equivalent to None
    behavior — nothing excluded."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
    )
    result_none = evaluate_program(c, ids["program_id"])
    result_empty = evaluate_program(c, ids["program_id"], consumed_class_ids=set())
    core_none = next(g for g in result_none["groups"] if g["name"] == "Core")
    core_empty = next(g for g in result_empty["groups"] if g["name"] == "Core")
    assert core_none["satisfied"] is core_empty["satisfied"] is True


def test_class_satisfies_option_consumed_excluded_directly(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """`_class_satisfies_option` with `consumed_class_ids` returns None
    when the only candidate is consumed — even if there'd otherwise be a
    valid match."""
    c, ids = ctx
    cls_id = insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    # Without consumption: matches.
    match = _class_satisfies_option(
        c, subject_code="CSC", course_number="100",
        target_passing_grade=None,
    )
    assert match is not None
    assert match["class_id"] == cls_id
    # With consumption: no match.
    match2 = _class_satisfies_option(
        c, subject_code="CSC", course_number="100",
        target_passing_grade=None,
        consumed_class_ids={cls_id},
    )
    assert match2 is None


# --- ADR-048 step 3: _check_specialization_requirement --------------------


def _add_school_with_student(
    c: sqlite3.Connection, name: str, abbr: str
) -> int:
    """Mini fixture builder: one school + the student row."""
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        (name, abbr, scale_id),
    ).lastrowid
    if c.execute("SELECT COUNT(*) FROM student_info").fetchone()[0] == 0:
        c.execute(
            "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
            "VALUES (1, 'E', 'e@e', 'EE', ?)",
            (school_id,),
        )
    c.commit()
    return school_id


def test_check_spec_requirement_not_required_for_non_major(tmp_path: Path) -> None:
    """type != major → required is False, status is 'not_required'."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    school_id = _add_school_with_student(c, "DSU", "DSU")
    pid = c.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'P', 'minor')",
        (school_id,),
    ).lastrowid
    c.commit()
    result = _check_specialization_requirement(c, pid)
    assert result["required"] is False
    assert result["status"] == "not_required"
    c.close()


def test_check_spec_requirement_not_required_for_major_without_flag(
    tmp_path: Path,
) -> None:
    """type=major but requires_specialization=0 → not required."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    school_id = _add_school_with_student(c, "DSU", "DSU")
    pid = c.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'P', 'major', 0)",
        (school_id,),
    ).lastrowid
    c.commit()
    result = _check_specialization_requirement(c, pid)
    assert result["required"] is False
    assert result["status"] == "not_required"
    c.close()


def test_check_spec_requirement_missing_when_no_spec_assigned(
    tmp_path: Path,
) -> None:
    """type=major, requires_specialization=1, no specialization assigned →
    status='missing'."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    school_id = _add_school_with_student(c, "DSU", "DSU")
    pid = c.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    # Even authoring a specialization at this school doesn't matter — what
    # counts is whether the student has it ASSIGNED via student_programs.
    c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE', 'specialization', ?)",
        (school_id, pid),
    )
    c.commit()
    result = _check_specialization_requirement(c, pid)
    assert result["required"] is True
    assert result["assigned_spec_id"] is None
    assert result["status"] == "missing"
    c.close()


def test_check_spec_requirement_assigned_unsatisfied_without_evaluations(
    tmp_path: Path,
) -> None:
    """When a spec is assigned but no `evaluations` map is supplied, the
    helper returns assigned_spec_satisfied=None and conservative status."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    school_id = _add_school_with_student(c, "DSU", "DSU")
    parent = c.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    spec = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE', 'specialization', ?)",
        (school_id, parent),
    ).lastrowid
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (spec,)
    )
    c.commit()
    result = _check_specialization_requirement(c, parent)
    assert result["required"] is True
    assert result["assigned_spec_id"] == spec
    assert result["assigned_spec_name"] == "CS-SE"
    assert result["assigned_spec_satisfied"] is None
    assert result["status"] == "assigned_unsatisfied"
    c.close()


def test_check_spec_requirement_assigned_satisfied_with_evaluations(
    tmp_path: Path,
) -> None:
    """With `evaluations` map showing fully_satisfied → status='satisfied'."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    school_id = _add_school_with_student(c, "DSU", "DSU")
    parent = c.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    spec = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE', 'specialization', ?)",
        (school_id, parent),
    ).lastrowid
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (spec,)
    )
    c.commit()
    evaluations = {
        spec: {"summary": {"fully_satisfied": True}},
    }
    result = _check_specialization_requirement(c, parent, evaluations=evaluations)
    assert result["assigned_spec_satisfied"] is True
    assert result["status"] == "satisfied"
    c.close()


def test_check_spec_requirement_assigned_unsatisfied_with_evaluations(
    tmp_path: Path,
) -> None:
    """With `evaluations` map showing fully_satisfied=False →
    status='assigned_unsatisfied'."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    school_id = _add_school_with_student(c, "DSU", "DSU")
    parent = c.execute(
        "INSERT INTO programs (school_id, name, type, requires_specialization) "
        "VALUES (?, 'CS BS', 'major', 1)",
        (school_id,),
    ).lastrowid
    spec = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE', 'specialization', ?)",
        (school_id, parent),
    ).lastrowid
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (spec,)
    )
    c.commit()
    evaluations = {
        spec: {"summary": {"fully_satisfied": False}},
    }
    result = _check_specialization_requirement(c, parent, evaluations=evaluations)
    assert result["assigned_spec_satisfied"] is False
    assert result["status"] == "assigned_unsatisfied"
    c.close()


def test_check_spec_requirement_unknown_program_id_defensive(
    tmp_path: Path,
) -> None:
    """Defensive: passing an unknown id returns not_required without raising."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    result = _check_specialization_requirement(c, 99999)
    assert result["required"] is False
    assert result["status"] == "not_required"
    c.close()


# --- ADR-048 step 4: evaluate_assigned_programs orchestrator -------------


def test_evaluate_assigned_programs_empty_when_nothing_assigned(
    tmp_path: Path,
) -> None:
    """No assigned programs → empty dict."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    result = evaluate_assigned_programs(c)
    assert result == {}
    c.close()


def test_evaluate_assigned_programs_single_major_no_consumption(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Single assigned major with no other programs → behaves identically
    to a per-program evaluate_program (no cross-program consumption to
    apply). composed_fully_satisfied equals own fully_satisfied."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 300", name="Algo",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 310", name="OS",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 400", name="Independent",
        status="completed", final_grade="A", credits=3,
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 410", name="Capstone",
        status="completed", final_grade="A", credits=3,
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],)
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    assert ids["program_id"] in result
    eval_ = result[ids["program_id"]]
    assert eval_["summary"]["fully_satisfied"] is True
    assert eval_["summary"]["composed_fully_satisfied"] is True
    # No spec requirement on this major.
    assert eval_["spec_requirement"]["required"] is False


def test_evaluate_assigned_programs_gen_ed_consumes_class_from_major_elective(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048 § Type-driven sharing rules in action: when a class
    satisfies a gen_ed group AND a major elective group, the gen_ed
    consumes it (gen_ed sorts first in the consumption tier). The major
    elective re-evaluates without that class."""
    c, ids = ctx
    # Make BS-CS's elective group `choose_n_courses=1` from {CSC 300}, AND
    # author a parallel gen_ed program with the SAME course as an option.
    # We have to clear the existing electives group's options first; or
    # simpler — re-target a NEW gen_ed program at CSC 300 too.
    gen_ed_pid = c.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'Gen-Ed Cap', 'gen_ed')",
        (ids["school_id"],),
    ).lastrowid
    gen_ed_g = c.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) "
        "VALUES (?, 'Cap', 'all')",
        (gen_ed_pid,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (gen_ed_g, ids["courses"]["CSC 300"]),
    )
    # Modify BS-CS's electives group to have only CSC 300 + CSC 310 (so
    # consuming CSC 300 leaves CSC 310 — which satisfies n=1, but n=2
    # required leaves it short).
    c.execute("DELETE FROM requirement_options WHERE group_id = ?", (ids["g_elec"],))
    for code in ("CSC 300", "CSC 310"):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (ids["g_elec"], ids["courses"][code]),
        )
    # Take both classes.
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 300", name="Algo",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 310", name="OS",
        status="completed", final_grade="A",
    )
    # Assign both programs.
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (gen_ed_pid,),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.commit()
    result = evaluate_assigned_programs(c)

    # Gen-Ed: satisfied, claimed CSC 300.
    gen_ed_eval = result[gen_ed_pid]
    assert gen_ed_eval["summary"]["fully_satisfied"] is True
    cap_group = gen_ed_eval["groups"][0]
    csc300_in_gen_ed = next(o for o in cap_group["options"] if o["course_number"] == "300")
    assert csc300_in_gen_ed["match"] is not None

    # BS-CS Electives: only CSC 310 should be claimed (CSC 300 was consumed
    # by gen_ed). With rule_n=2, need 2 courses → unsatisfied.
    bs_eval = result[ids["program_id"]]
    elec = next(g for g in bs_eval["groups"] if g["name"] == "Electives")
    assert elec["satisfied"] is False
    csc300_opt = next(o for o in elec["options"] if o["course_number"] == "300")
    assert csc300_opt["match"] is None
    csc310_opt = next(o for o in elec["options"] if o["course_number"] == "310")
    assert csc310_opt["match"] is not None


def test_evaluate_assigned_programs_minor_does_not_consume(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048: minor-type programs always share. Their groups never
    consume — the same class can satisfy a minor AND a non-shareable
    major elective."""
    c, ids = ctx
    # Make Networking a minor (the fixture creates it as default major).
    c.execute(
        "UPDATE programs SET type = 'minor' WHERE id = ?", (ids["net_program"],)
    )
    # Trim BS-CS's electives to {CSC 100} and rule_n=1 — BS-CS Core also
    # needs CSC 100 + CSC 200, but Core is the canonical "all" group. To
    # make this test minimal, give the minor a spotlight on CSC 100.
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],)
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["net_program"],)
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    # Minor (Networking) claims CSC 100.
    net_eval = result[ids["net_program"]]
    net_core = net_eval["groups"][0]
    assert net_core["satisfied"] is True
    # Major's Core group ALSO has CSC 100 matched — minor didn't consume.
    bs_eval = result[ids["program_id"]]
    bs_core = next(g for g in bs_eval["groups"] if g["name"] == "Core")
    csc100_in_bs = next(o for o in bs_core["options"] if o["course_number"] == "100")
    assert csc100_in_bs["match"] is not None
    assert csc100_in_bs["match"]["status"] == "completed"


def test_evaluate_assigned_programs_certification_does_not_consume(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Same logic as minor — certifications are pure add-ons."""
    c, ids = ctx
    # Networking → certification.
    c.execute(
        "UPDATE programs SET type = 'certification' WHERE id = ?",
        (ids["net_program"],),
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["net_program"],),
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    # Major's Core CSC 100 still matches.
    bs_eval = result[ids["program_id"]]
    bs_core = next(g for g in bs_eval["groups"] if g["name"] == "Core")
    csc100 = next(o for o in bs_core["options"] if o["course_number"] == "100")
    assert csc100["match"] is not None


def test_evaluate_assigned_programs_shareable_major_group_does_not_consume(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048: when a major's group has shareable=1 (authored intent),
    its allocated classes don't consume — other programs see them too."""
    c, ids = ctx
    # Make BS-CS's Core group shareable=1.
    c.execute(
        "UPDATE requirement_groups SET shareable = 1 WHERE id = ?", (ids["g_core"],)
    )
    # Drop Networking down to a single-CSC-100 group with rule 'all' too.
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["net_program"],),
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    # Networking (still major-type with non-shareable group by default in the
    # fixture's other group) should still see CSC 100.
    net_eval = result[ids["net_program"]]
    net_core = net_eval["groups"][0]
    csc100 = net_core["options"][0]
    assert csc100["match"] is not None


def test_evaluate_assigned_programs_major_requires_spec_unsatisfied_when_no_spec(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048: a major with requires_specialization=1 has
    composed_fully_satisfied=False when no specialization is assigned —
    even when its own groups are fully satisfied."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'major', requires_specialization = 1 "
        "WHERE id = ?",
        (ids["program_id"],),
    )
    # Take everything for the major's own groups.
    for code, credits in [
        ("CSC 100", 3), ("CSC 200", 3),
        ("CSC 300", 3), ("CSC 310", 3),  # rule_n=2 from electives
        ("CSC 400", 3), ("CSC 410", 3),  # 6 credits
    ]:
        insert_class_with_catalog(
            c, school_id=ids["school_id"], code=code, name=code,
            status="completed", final_grade="A", credits=credits,
        )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    eval_ = result[ids["program_id"]]
    assert eval_["summary"]["fully_satisfied"] is True  # own groups fine
    assert eval_["summary"]["composed_fully_satisfied"] is False  # spec missing
    assert eval_["spec_requirement"]["status"] == "missing"


def test_evaluate_assigned_programs_major_requires_spec_satisfied_when_spec_satisfied(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048: composed_fully_satisfied=True only when both the major's
    own groups AND the assigned specialization are fully satisfied."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'major', requires_specialization = 1 "
        "WHERE id = ?",
        (ids["program_id"],),
    )
    # Add a specialization with one trivial group (no options → vacuously
    # not-fully-satisfied). Then test the negative case before the positive.
    spec_pid = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE Spec', 'specialization', ?)",
        (ids["school_id"], ids["program_id"]),
    ).lastrowid
    spec_g = c.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) "
        "VALUES (?, 'Spec Core', 'all')",
        (spec_pid,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (spec_g, ids["courses"]["CSC 320"]),
    )
    # Take all major-required classes plus CSC 320 for the spec.
    for code, credits in [
        ("CSC 100", 3), ("CSC 200", 3),
        ("CSC 300", 3), ("CSC 310", 3),
        ("CSC 400", 3), ("CSC 410", 3),
        ("CSC 320", 3),  # spec
    ]:
        insert_class_with_catalog(
            c, school_id=ids["school_id"], code=code, name=code,
            status="completed", final_grade="A", credits=credits,
        )
    # Assign both major and spec.
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (spec_pid,),
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    major_eval = result[ids["program_id"]]
    spec_eval = result[spec_pid]
    assert spec_eval["summary"]["fully_satisfied"] is True
    assert major_eval["summary"]["fully_satisfied"] is True
    assert major_eval["summary"]["composed_fully_satisfied"] is True
    assert major_eval["spec_requirement"]["status"] == "satisfied"
    assert major_eval["spec_requirement"]["assigned_spec_id"] == spec_pid


def test_evaluate_assigned_programs_major_requires_spec_unsatisfied_when_spec_missing_classes(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048: even with a spec assigned, if the spec's own groups
    aren't fully satisfied, the major composes to False."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'major', requires_specialization = 1 "
        "WHERE id = ?",
        (ids["program_id"],),
    )
    spec_pid = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE Spec', 'specialization', ?)",
        (ids["school_id"], ids["program_id"]),
    ).lastrowid
    spec_g = c.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind) "
        "VALUES (?, 'Spec Core', 'all')",
        (spec_pid,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (spec_g, ids["courses"]["CSC 320"]),
    )
    # Take everything EXCEPT CSC 320 (the spec's only requirement).
    for code, credits in [
        ("CSC 100", 3), ("CSC 200", 3),
        ("CSC 300", 3), ("CSC 310", 3),
        ("CSC 400", 3), ("CSC 410", 3),
    ]:
        insert_class_with_catalog(
            c, school_id=ids["school_id"], code=code, name=code,
            status="completed", final_grade="A", credits=credits,
        )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (spec_pid,),
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    major_eval = result[ids["program_id"]]
    assert major_eval["summary"]["fully_satisfied"] is True  # own groups
    assert major_eval["summary"]["composed_fully_satisfied"] is False
    assert major_eval["spec_requirement"]["status"] == "assigned_unsatisfied"


def test_evaluate_assigned_programs_no_specialization_program_satisfies(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """ADR-048's 'No Specialization' is a real specialization-type program.
    Assigning it satisfies the major's requires_specialization just like
    any other spec — uniformity invariant."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'major', requires_specialization = 1 "
        "WHERE id = ?",
        (ids["program_id"],),
    )
    # "No Specialization" with no requirements at all is vacuously satisfied
    # only when it has at least one group AND that group is satisfied.
    # An empty program (no groups) returns fully_satisfied=False per
    # evaluate_program (see "summary" comment about len > 0). So author
    # one trivial 'all' group with no options:
    no_spec_pid = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'No Specialization', 'specialization', ?)",
        (ids["school_id"], ids["program_id"]),
    ).lastrowid
    # No-Spec needs at least one satisfied group. Give it one: a credit
    # bucket already covered by classes the major took.
    spec_g = c.execute(
        "INSERT INTO requirement_groups (program_id, name, rule_kind, rule_n, shareable) "
        "VALUES (?, 'No-Spec Electives', 'choose_n_courses', 1, 1)",
        (no_spec_pid,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (spec_g, ids["courses"]["CSC 320"]),
    )
    # Take everything plus CSC 320.
    for code, credits in [
        ("CSC 100", 3), ("CSC 200", 3),
        ("CSC 300", 3), ("CSC 310", 3),
        ("CSC 400", 3), ("CSC 410", 3),
        ("CSC 320", 3),
    ]:
        insert_class_with_catalog(
            c, school_id=ids["school_id"], code=code, name=code,
            status="completed", final_grade="A", credits=credits,
        )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (no_spec_pid,),
    )
    c.commit()
    result = evaluate_assigned_programs(c)
    major_eval = result[ids["program_id"]]
    assert major_eval["summary"]["composed_fully_satisfied"] is True
    assert major_eval["spec_requirement"]["assigned_spec_name"] == "No Specialization"


def test_evaluate_assigned_programs_deterministic_ordering(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Repeated invocations on the same DB produce the same result.
    Lower bar than full ordering coverage, but catches accidental
    nondeterminism in the consumption pass."""
    c, ids = ctx
    insert_class_with_catalog(
        c, school_id=ids["school_id"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["net_program"],),
    )
    c.commit()
    result_a = evaluate_assigned_programs(c)
    result_b = evaluate_assigned_programs(c)
    # Compare summary and per-group satisfied/satisfied_count for stability.
    for pid in result_a:
        sa = result_a[pid]["summary"]
        sb = result_b[pid]["summary"]
        assert sa["fully_satisfied"] == sb["fully_satisfied"]
        assert sa["composed_fully_satisfied"] == sb["composed_fully_satisfied"]
        for ga, gb in zip(result_a[pid]["groups"], result_b[pid]["groups"]):
            assert ga["satisfied"] == gb["satisfied"]
            assert ga["satisfied_count"] == gb["satisfied_count"]


def test_evaluate_assigned_programs_minor_doesnt_satisfy_major_spec_requirement(
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """A minor pointing at a major (which shouldn't be possible — minor
    can't have parent_program_id — but defensive) doesn't trigger the
    spec requirement. The query filters to type='specialization'."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET type = 'major', requires_specialization = 1 "
        "WHERE id = ?",
        (ids["program_id"],),
    )
    # Networking is type=major by fixture default. Try to assign it as
    # the BS-CS major's "spec" — it isn't one, so it shouldn't count.
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["program_id"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)", (ids["net_program"],),
    )
    c.commit()
    # Take the major's required classes.
    for code, credits in [
        ("CSC 100", 3), ("CSC 200", 3),
        ("CSC 300", 3), ("CSC 310", 3),
        ("CSC 400", 3), ("CSC 410", 3),
    ]:
        insert_class_with_catalog(
            c, school_id=ids["school_id"], code=code, name=code,
            status="completed", final_grade="A", credits=credits,
        )
    c.commit()
    result = evaluate_assigned_programs(c)
    major_eval = result[ids["program_id"]]
    assert major_eval["spec_requirement"]["status"] == "missing"
    assert major_eval["summary"]["composed_fully_satisfied"] is False

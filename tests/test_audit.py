"""Tests for the prereq audit (per ADR-039).

Coverage:
  - `_semester_before` / `_semester_same` ordering helpers.
  - `_grade_satisfies_threshold` letter-vs-threshold logic.
  - `_class_satisfies_prereq` rules across status / grade / replaced /
    semester / concurrent variants.
  - `evaluate_prereqs` whole-tree evaluation: bare-int leaf, AND/OR group,
    concurrent leaf, no-prereqs vacuous-true, skipped-because-no-catalog,
    skipped-because-no-semester, manual-text surfacing.
  - `audit_plan_view` produces the expected violation / manual-note /
    skipped sections + summary count.
  - `add_class_warn_if_prereqs_missing` behavior across statuses.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import audit, db
from tests.conftest import insert_class_with_catalog


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int, dict[str, int]]]:
    """One school + a few catalog courses with intentional prereq trees:
        CSC 100 — no prereqs
        CSC 200 — prereq CSC 100
        CSC 300 — prereq (CSC 100 AND CSC 200)
        CSC 310 — prereq CSC 300 (concurrent OK)
        CSC 320 — prereq (CSC 100 OR CSC 200)
        CSC 400 — prereq_text "Instructor consent" (no structured prereq)
    """
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute(
        "SELECT id FROM grade_scales LIMIT 1"
    ).fetchone()["id"]
    school_id = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('DSU', 'DSU', ?, 'C')",
        (scale_id,),
    ).lastrowid
    subj_id = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CS')",
        (school_id,),
    ).lastrowid

    course_ids: dict[str, int] = {}

    def add_course(num: str, prereqs_json: object | None = None,
                   prereqs_text: str | None = None) -> int:
        cur = c.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max, prereqs_json, prereqs_text)
            VALUES (?, ?, ?, ?, 3, 3, ?, ?)
            """,
            (school_id, subj_id, num, f"CSC {num}",
             json.dumps(prereqs_json) if prereqs_json is not None else None,
             prereqs_text),
        )
        cid = cur.lastrowid
        course_ids[f"CSC {num}"] = cid
        return cid

    add_course("100")
    add_course("200", prereqs_json=course_ids["CSC 100"])
    add_course("300", prereqs_json={"and": [course_ids["CSC 100"], course_ids["CSC 200"]]})
    add_course("310", prereqs_json={"course": course_ids["CSC 300"], "concurrent": True})
    add_course("320", prereqs_json={"or": [course_ids["CSC 100"], course_ids["CSC 200"]]})
    add_course("400", prereqs_text="Instructor consent required")
    c.commit()
    yield c, school_id, course_ids
    c.close()


# --- ordering helpers --------------------------------------------------------

def test_semester_before_basic_chronology() -> None:
    assert audit._semester_before(2024, "Fall", 2025, "Spring") is True
    assert audit._semester_before(2025, "Spring", 2024, "Fall") is False
    assert audit._semester_before(2024, "Spring", 2024, "Fall") is True
    assert audit._semester_before(2024, "Fall", 2024, "Fall") is False  # same → not strictly before


def test_semester_before_null_returns_false() -> None:
    assert audit._semester_before(None, None, 2025, "Spring") is False
    assert audit._semester_before(2024, "Fall", None, None) is False


def test_semester_same_only_when_both_match() -> None:
    assert audit._semester_same(2024, "Fall", 2024, "Fall") is True
    assert audit._semester_same(2024, "Fall", 2024, "Spring") is False
    assert audit._semester_same(None, None, 2024, "Fall") is False


# --- grade threshold ---------------------------------------------------------

def test_grade_satisfies_threshold_passes_when_at_or_above(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, _ = ctx
    # Default scale: A=4, B=3, C=2, D=1, F=0. Threshold C (2.0).
    assert audit._grade_satisfies_threshold(conn, school_id, "A", "C") is True
    assert audit._grade_satisfies_threshold(conn, school_id, "B", "C") is True
    assert audit._grade_satisfies_threshold(conn, school_id, "C", "C") is True
    assert audit._grade_satisfies_threshold(conn, school_id, "D", "C") is False
    assert audit._grade_satisfies_threshold(conn, school_id, "F", "C") is False


def test_grade_satisfies_threshold_null_threshold_passes_any_letter(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, _ = ctx
    # NULL threshold → any non-NULL letter passes.
    for letter in ("A", "B", "C", "D", "F"):
        assert audit._grade_satisfies_threshold(conn, school_id, letter, None) is True


def test_grade_satisfies_threshold_null_grade_fails(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, _ = ctx
    assert audit._grade_satisfies_threshold(conn, school_id, None, "C") is False


def test_grade_satisfies_threshold_unknown_letter_fails(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, _ = ctx
    assert audit._grade_satisfies_threshold(conn, school_id, "Z", "C") is False


# --- _class_satisfies_prereq -------------------------------------------------

def test_class_satisfies_prereq_completed_passing_in_earlier_semester(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, ids = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="B", semester_year=2024, semester_season="Fall",
    )
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Spring"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is True


def test_class_satisfies_prereq_completed_failing_does_not_satisfy(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, ids = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="D", semester_year=2024, semester_season="Fall",
    )
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Spring"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is False


def test_class_satisfies_prereq_withdrawn_does_not_satisfy(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, ids = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="withdrawn", grading_mode="raw_points",
        semester_year=2024, semester_season="Fall",
    )
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Spring"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is False


def test_class_satisfies_prereq_planned_in_earlier_semester_satisfies(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """Planning use case: a Planned CSC 100 in Fall 2026 satisfies the
    prereq for a Planned CSC 200 in Spring 2027 — that's the whole point."""
    conn, school_id, ids = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2026, semester_season="Fall",
    )
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2027, "Spring"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is True


def test_class_satisfies_prereq_same_semester_only_when_concurrent_ok(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, ids = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    # Same semester + concurrent_ok=False → not satisfied.
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2027, "Spring"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is False
    # Same semester + concurrent_ok=True → satisfied.
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=True,
        dep_semester=(2027, "Spring"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is True


def test_class_satisfies_prereq_replaced_class_excluded(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """Per Eric's call: a replaced original (failed first try) does NOT
    satisfy a prereq — only the replacement counts. So if CSC 100 was
    failed (F) and replaced by a B, the F doesn't satisfy CSC 200's
    prereq even though it's in the records."""
    conn, school_id, ids = ctx
    repl_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="B", semester_year=2025, semester_season="Spring",
    )
    orig_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="F", semester_year=2024, semester_season="Fall",
    )
    conn.execute(
        "UPDATE classes SET replaced_by_class_id = ? WHERE id = ?",
        (repl_id, orig_id),
    )
    conn.commit()
    # Looking back from Fall 2025: replacement (B in Spring 2025) satisfies.
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Fall"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is True
    # Now: the failed original is the only one. Should NOT satisfy.
    conn.execute("DELETE FROM classes WHERE id = ?", (repl_id,))
    conn.execute(
        "UPDATE classes SET replaced_by_class_id = NULL WHERE id = ?",
        (orig_id,),
    )
    # Mark the original as still flagged "replaced" — but with no replacement,
    # it's actually no longer in a replaced state. Safer: mark it replaced by
    # a phantom (use itself defensively isn't allowed). Re-insert a fresh
    # different "replacement" instead.
    new_repl_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro2",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2026, semester_season="Fall",
    )
    conn.execute(
        "UPDATE classes SET replaced_by_class_id = ? WHERE id = ?",
        (new_repl_id, orig_id),
    )
    conn.commit()
    # Now the F is replaced (excluded) and the new replacement is in
    # Fall 2026 — looking back from Fall 2025 it doesn't satisfy
    # (semester ordering).
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Fall"),
        dep_school_id=school_id,
        passing_grade="C",
    ) is False


# --- cross-school equivalence (ADR-040) --------------------------------------

def test_class_satisfies_prereq_cross_school_transfer_credit(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """Per ADR-040: a class taken at another school with the same
    `(subject_code, course_number)` should satisfy a prereq even though
    the prereq tree references the dependent school's catalog row by id.

    Real-world example: ENGL 101 taken at STC, transfer-credited to DSU,
    audit running on a planned DSU ENGL 201 should see the STC class as
    satisfying the prereq.
    """
    conn, dsu_id, ids = ctx
    # Add STC as a second school with its own catalog row for CSC 100.
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    stc_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('STC', 'STC', ?, 'C')",
        (scale_id,),
    ).lastrowid
    # Insert the STC-taken class — conftest helper auto-creates STC's
    # CSC subject + STC's CSC 100 catalog row (separate id from DSU's).
    insert_class_with_catalog(
        conn, school_id=stc_id, code="CSC 100", name="Intro at STC",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="B", semester_year=2024, semester_season="Fall",
    )
    # The audit is asking "does the user have CSC 100" against DSU's
    # catalog id (ids["CSC 100"]). Pre-fix this returned False because
    # the STC class points at STC's catalog id, not DSU's.
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Spring"),
        dep_school_id=dsu_id,
        passing_grade="C",
    ) is True


def test_class_satisfies_prereq_cross_school_different_subject_does_not_match(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """Equivalence is by (subject_code, course_number) — a different
    subject at another school does NOT satisfy. Sanity check that the
    cross-school lookup isn't matching too liberally."""
    conn, _, ids = ctx
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    stc_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('STC', 'STC', ?, 'C')",
        (scale_id,),
    ).lastrowid
    # MATH 100 at STC — different subject, same number. Should NOT match
    # CSC 100 prereq.
    insert_class_with_catalog(
        conn, school_id=stc_id, code="MATH 100", name="Algebra",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    assert audit._class_satisfies_prereq(
        conn,
        target_course_id=ids["CSC 100"],
        concurrent_ok=False,
        dep_semester=(2025, "Spring"),
        dep_school_id=ids.get("__dsu_id__", 1),
        passing_grade="C",
    ) is False


def test_evaluate_prereqs_cross_school_satisfies_full_tree(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """End-to-end: a Planned DSU class with a structured prereq is
    satisfied via a transfer-credit class at a different school. This is
    Eric's actual reported case (ENGL 101 at STC → DSU's ENGL 201)."""
    conn, dsu_id, ids = ctx
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    stc_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('STC', 'STC', ?, 'C')",
        (scale_id,),
    ).lastrowid
    insert_class_with_catalog(
        conn, school_id=stc_id, code="CSC 100", name="Intro at STC",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="B", semester_year=2024, semester_season="Fall",
    )
    csc_200 = insert_class_with_catalog(
        conn, school_id=dsu_id, code="CSC 200", name="DS",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2025, semester_season="Spring",
    )
    # CSC 200 at DSU was added via the helper, which auto-creates a DSU
    # CSC 200 catalog row WITHOUT prereqs_json. We need it to point at
    # the fixture's CSC 200 (which has the bare-int prereq). Repoint:
    conn.execute(
        "UPDATE classes SET catalog_course_id = ? WHERE id = ?",
        (ids["CSC 200"], csc_200),
    )
    conn.commit()
    result = audit.evaluate_prereqs(conn, csc_200)
    assert result["satisfied"] is True
    assert result["skipped_reason"] == ""


# --- evaluate_prereqs --------------------------------------------------------

def test_evaluate_prereqs_satisfied_bare_int_leaf(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    conn, school_id, _ = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="B", semester_year=2024, semester_season="Fall",
    )
    csc_200 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="DS",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2025, semester_season="Spring",
    )
    result = audit.evaluate_prereqs(conn, csc_200)
    assert result["satisfied"] is True
    assert result["missing_str"] == ""
    assert result["skipped_reason"] == ""


def test_evaluate_prereqs_violation_renders_missing_tree(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """When the tree isn't satisfied, missing_str renders the tree with
    the catalog course codes."""
    conn, school_id, _ = ctx
    csc_300 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 300", name="Algos",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2025, semester_season="Fall",
    )
    # CSC 300 needs (CSC 100 AND CSC 200) — neither is in transcript.
    result = audit.evaluate_prereqs(conn, csc_300)
    assert result["satisfied"] is False
    assert "CSC 100" in result["missing_str"]
    assert "CSC 200" in result["missing_str"]


def test_evaluate_prereqs_or_group_one_satisfied_passes(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """OR group: only one needs to be satisfied for the whole group to pass."""
    conn, school_id, _ = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="B", semester_year=2024, semester_season="Fall",
    )
    # No CSC 200 in transcript.
    csc_320 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 320", name="Or-prereq",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2025, semester_season="Spring",
    )
    # CSC 320 needs (CSC 100 OR CSC 200). CSC 100 satisfies → OR passes.
    assert audit.evaluate_prereqs(conn, csc_320)["satisfied"] is True


def test_evaluate_prereqs_concurrent_leaf_same_semester_passes(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """The catalog's CSC 310 has prereq CSC 300 with concurrent=true.
    So a Planned CSC 310 in Spring 2027 + a Planned CSC 300 in Spring 2027
    should pass the audit."""
    conn, school_id, _ = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 300", name="Algos",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    csc_310 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 310", name="Adv",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    assert audit.evaluate_prereqs(conn, csc_310)["satisfied"] is True


def test_evaluate_prereqs_no_prereqs_returns_satisfied(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """A class whose catalog course has no prereqs is vacuously satisfied."""
    conn, school_id, _ = ctx
    csc_100 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2024, semester_season="Fall",
    )
    result = audit.evaluate_prereqs(conn, csc_100)
    assert result["satisfied"] is True
    assert result["skipped_reason"] == ""


def test_evaluate_prereqs_skipped_when_no_catalog_link(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """A class with no catalog_course_id can't be audited (skipped reason)."""
    conn, school_id, _ = ctx
    cur = conn.execute(
        "INSERT INTO classes (school_id, name, semester_year, semester_season, "
        "credits, status, grading_mode) "
        "VALUES (?, 'Unlinked', 2025, 'Spring', 3, 'planned', 'raw_points')",
        (school_id,),
    )
    conn.commit()
    result = audit.evaluate_prereqs(conn, cur.lastrowid)
    assert result["satisfied"] is True
    assert "no catalog link" in result["skipped_reason"]


def test_evaluate_prereqs_manual_text_surfaced(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """A catalog course with prereqs_text but no prereqs_json: structured
    audit is vacuously satisfied; manual_text is surfaced to caller."""
    conn, school_id, _ = ctx
    csc_400 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 400", name="Capstone",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    result = audit.evaluate_prereqs(conn, csc_400)
    assert result["satisfied"] is True
    assert result["manual_text"] == "Instructor consent required"


# --- audit_plan_view ---------------------------------------------------------

def test_audit_plan_view_empty_state(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No Planned/Registered/Current → friendly message."""
    conn, _, _ = ctx
    audit.audit_plan_view(conn)
    out = capsys.readouterr().out
    assert "No planned, registered, or current classes" in out


def test_audit_plan_view_lists_violations_grouped_by_status(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Violations are grouped by status — Planned section before Registered."""
    conn, school_id, _ = ctx
    # Planned CSC 200 with no CSC 100 → violation.
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="DS",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    # Registered CSC 320 with no prereqs in transcript → violation.
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 320", name="OrCourse",
        credits=3, status="registered", grading_mode="raw_points",
        semester_year=2026, semester_season="Fall",
    )
    audit.audit_plan_view(conn)
    out = capsys.readouterr().out
    assert "Prereq violations (2)" in out
    assert "--- Planned ---" in out
    assert "--- Registered ---" in out
    assert out.find("--- Planned ---") < out.find("--- Registered ---")


def test_audit_plan_view_surfaces_manual_notes_section(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Classes with manual prereq text appear in a separate "Manual prereq
    notes" section even when the structured tree is satisfied/empty."""
    conn, school_id, _ = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 400", name="Capstone",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    audit.audit_plan_view(conn)
    out = capsys.readouterr().out
    assert "Manual prereq notes" in out
    assert "Instructor consent required" in out


def test_audit_plan_view_summary_counts_clean_classes(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Classes with no violations + no manual text count toward the
    'clean' total in the summary line."""
    conn, school_id, _ = ctx
    insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 100", name="Intro",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2024, semester_season="Fall",
    )
    audit.audit_plan_view(conn)
    out = capsys.readouterr().out
    assert "1 clean" in out


# --- add_class_warn_if_prereqs_missing ---------------------------------------

def test_add_class_warn_fires_for_planned_with_missing_prereq(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Planned class whose structured prereqs are unmet → warning printed."""
    conn, school_id, _ = ctx
    csc_200 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="DS",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    audit.add_class_warn_if_prereqs_missing(conn, csc_200)
    out = capsys.readouterr().out
    assert "Prereq audit warning" in out
    assert "CSC 100" in out


def test_add_class_warn_silent_for_past_status(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Past statuses (completed/withdrawn/dropped) are backfill — never
    warned (the user is recording history, not planning)."""
    conn, school_id, _ = ctx
    csc_200 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 200", name="DS",
        credits=3, status="completed", grading_mode="raw_points",
        final_grade="A", semester_year=2024, semester_season="Fall",
    )
    audit.add_class_warn_if_prereqs_missing(conn, csc_200)
    out = capsys.readouterr().out
    assert "Prereq audit warning" not in out


def test_add_class_warn_surfaces_manual_text_as_heads_up(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A class whose catalog row has prereqs_text gets a 'heads-up' info
    line at add time — even when the structured tree is satisfied / empty."""
    conn, school_id, _ = ctx
    csc_400 = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 400", name="Capstone",
        credits=3, status="planned", grading_mode="raw_points",
        semester_year=2027, semester_season="Spring",
    )
    audit.add_class_warn_if_prereqs_missing(conn, csc_400)
    out = capsys.readouterr().out
    assert "manual prereq note" in out
    assert "Instructor consent required" in out

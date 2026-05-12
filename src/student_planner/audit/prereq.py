"""Prereq audit (per ADR-039).

Walks the catalog's prereq trees against the user's transcript-of-record
(every class regardless of status, with semester-ordering and
passing-grade rules) to detect violations:

  - For each Planned/Registered/Current class, evaluate its catalog
    course's `prereqs_json` tree.
  - Each leaf check answers: "is there a class in the user's records that
    satisfies this prereq, in a semester strictly before (or same, if
    `concurrent=true`) the dependent class's semester, with a final grade
    that meets the school's passing-grade threshold?"
  - `or` groups: any one satisfied → satisfied.
  - `and` groups: all children satisfied → satisfied.
  - Replaced classes (per ADR-007 — `replaced_by_class_id IS NOT NULL`)
    are EXCLUDED from satisfying prereqs; only the replacement counts.

Prereq-text (free-text fallback, e.g., "instructor consent") is reported
as an info banner / audit note — not enforced, since the program can't
evaluate it.

Two entry points:
  - `evaluate_prereqs(conn, class_id)` — pure function returning a result
    dict. Used by both the Audit Plan view and the Add Class soft-warn.
  - `audit_plan_view(conn)` — interactive view that walks every
    Planned/Registered/Current class, prints violations + manual-prereq
    notes.

Plus helpers:
  - `_semester_before(...)` — chronological ordering across (year, season)
    pairs. Reuses the same Spring=0/Summer=1/Fall=2/Winter=3 ordering as
    classes._semester_sort_key (per ADR-035).
  - `add_class_warn_if_prereqs_missing(conn, class_id)` — soft-warn for
    Add Class. Calls `evaluate_prereqs`; if any violation, prints a
    warning + lists missing prereqs but doesn't block.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from color_logger import log

from student_planner.classes import format_class_code, format_semester
from student_planner.models import ClassStatus


# Same ordering as classes._SEASON_ORDER (kept private to that module).
_SEASON_ORDER = {"Spring": 0, "Summer": 1, "Fall": 2, "Winter": 3}


def _semester_before(
    a_year: int | None,
    a_season: str | None,
    b_year: int | None,
    b_season: str | None,
) -> bool:
    """True iff (a_year, a_season) is strictly chronologically before
    (b_year, b_season).

    Either side being NULL → False (no defined ordering with a row that
    has no semester). Per ADR-039 § Open assumptions: a NULL-semester
    completed class doesn't satisfy a prereq for a future-semester class
    via this function. (The semester-comparison-rule check happens here;
    NULL handling outside.)
    """
    if a_year is None or a_season is None:
        return False
    if b_year is None or b_season is None:
        return False
    a_key = (a_year, _SEASON_ORDER.get(a_season, 9))
    b_key = (b_year, _SEASON_ORDER.get(b_season, 9))
    return a_key < b_key


def _semester_same(
    a_year: int | None,
    a_season: str | None,
    b_year: int | None,
    b_season: str | None,
) -> bool:
    """True iff both pairs are non-NULL and identical. Used by the
    concurrent-prereq path."""
    if a_year is None or a_season is None:
        return False
    if b_year is None or b_season is None:
        return False
    return (a_year == b_year) and (a_season == b_season)


def _grade_satisfies_threshold(
    conn: sqlite3.Connection,
    school_id: int,
    final_grade: str | None,
    passing_grade: str | None,
) -> bool:
    """True iff the class's `final_grade` meets the school's
    `passing_grade` threshold via gpa_points lookup.

    Rules:
      - `passing_grade` is NULL → any letter that's IN the school's scale
        passes (per ADR-043 — including non-GPA codes like CR / P, since
        if the school doesn't care about a letter threshold, "credit was
        earned" is what matters).
      - `final_grade` is NULL (in-progress / planned / withdrawn / etc.)
        → caller should not call us; return False defensively.
      - Either letter not found in the school's scale → False (warn-worthy
        but defensive).
      - Per ADR-043: when `final_grade` is in the scale but with NULL
        `gpa_points` (a non-GPA code) AND `passing_grade` is set (numeric
        threshold), the threshold can't be evaluated — return False. The
        registrar uses the underlying transferred grade in that case, but
        we don't have it.
    """
    if final_grade is None:
        return False
    rows = conn.execute(
        """
        SELECT letter, gpa_points
        FROM grade_scale_entries gse
        JOIN schools s ON s.grade_scale_id = gse.scale_id
        WHERE s.id = ?
        """,
        (school_id,),
    ).fetchall()
    by_letter = {r["letter"]: r["gpa_points"] for r in rows}
    if final_grade not in by_letter:
        return False
    if passing_grade is None:
        # No threshold set; any letter in the scale passes (including
        # non-GPA codes per ADR-043).
        return True
    if passing_grade not in by_letter:
        return False
    final_points = by_letter[final_grade]
    passing_points = by_letter[passing_grade]
    if final_points is None or passing_points is None:
        # Either the final grade is a non-GPA code or the school's
        # passing-grade configuration points at one. Either way, no
        # numeric comparison possible — treat as not-satisfying.
        return False
    return float(final_points) >= float(passing_points)


def _class_satisfies_prereq(
    conn: sqlite3.Connection,
    *,
    target_course_id: int,
    concurrent_ok: bool,
    dep_semester: tuple[int, str],
    dep_school_id: int,
    passing_grade: str | None,
) -> bool:
    """Does any of the user's classes satisfy the prereq leaf
    `target_course_id` (with the given concurrent flag) for a dependent
    class in `dep_semester` at `dep_school_id`?

    Per ADR-039:
      - Replaced classes (`replaced_by_class_id IS NOT NULL`) are excluded.
      - For Planned/Registered/Current: counts if its semester is strictly
        before `dep_semester` (or same when `concurrent_ok=True`). No
        grade check — they haven't been graded yet, but enrollment intent
        counts for planning purposes.
      - For Past completed: counts if semester ordering is satisfied AND
        the final grade meets the school's passing-grade threshold.
        Cross-school transfer credit: the passing-grade threshold of the
        class's OWN school applies (not the dependent class's school) —
        a class taken at STC is judged by STC's threshold.
      - For Past withdrawn/dropped: never satisfies.

    Per ADR-040 (cross-school transfer-credit equivalence): the lookup
    matches by `(subject_code, course_number)` rather than by
    `catalog_course_id` directly, so a class taken at another school
    (e.g., ENGL 101 at STC) can satisfy a prereq pointing at the
    dependent school's catalog row (e.g., DSU's ENGL 101 catalog id) —
    matching how transfer credit actually works on a transcript.
    """
    rows = conn.execute(
        """
        SELECT c.id, c.status, c.semester_year, c.semester_season,
               c.final_grade, c.school_id, c.replaced_by_class_id
        FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects subj ON cc.subject_id = subj.id
        WHERE (subj.code, cc.course_number) = (
            SELECT subj2.code, cc2.course_number
            FROM course_catalog cc2
            JOIN subjects subj2 ON cc2.subject_id = subj2.id
            WHERE cc2.id = ?
        )
        """,
        (target_course_id,),
    ).fetchall()
    dep_year, dep_season = dep_semester
    for r in rows:
        if r["replaced_by_class_id"] is not None:
            continue
        a_year = r["semester_year"]
        a_season = r["semester_season"]
        # Semester ordering check.
        ordering_ok = _semester_before(a_year, a_season, dep_year, dep_season)
        if concurrent_ok and not ordering_ok:
            ordering_ok = _semester_same(a_year, a_season, dep_year, dep_season)
        if not ordering_ok:
            continue
        # Status-based qualification.
        status = r["status"]
        if status in ClassStatus.future_values() or status == ClassStatus.IN_PROGRESS.value:
            # Future / in-progress: enrollment intent satisfies for planning.
            return True
        if status == ClassStatus.COMPLETED.value:
            if _grade_satisfies_threshold(
                conn, r["school_id"], r["final_grade"], passing_grade
            ):
                return True
            continue
        # withdrawn / dropped: never satisfies.
    return False


def _evaluate_node(
    conn: sqlite3.Connection,
    node: Any,
    *,
    dep_semester: tuple[int, str],
    dep_school_id: int,
    passing_grade: str | None,
) -> bool:
    """Recursively evaluate a parsed prereq tree node. Returns True iff
    the dependent class's prereq subtree at this node is satisfied.

    Per ADR-038 leaf shapes:
      - bare int → concurrent=false
      - {"course": id, "concurrent": bool} → respects the flag
    Group nodes:
      - {"and": [...]} → all children must be satisfied
      - {"or": [...]} → at least one child must be satisfied
    """
    if isinstance(node, int):
        return _class_satisfies_prereq(
            conn,
            target_course_id=node,
            concurrent_ok=False,
            dep_semester=dep_semester,
            dep_school_id=dep_school_id,
            passing_grade=passing_grade,
        )
    if isinstance(node, dict):
        if "course" in node:
            return _class_satisfies_prereq(
                conn,
                target_course_id=int(node["course"]),
                concurrent_ok=bool(node.get("concurrent")),
                dep_semester=dep_semester,
                dep_school_id=dep_school_id,
                passing_grade=passing_grade,
            )
        if "and" in node:
            return all(
                _evaluate_node(
                    conn, child,
                    dep_semester=dep_semester,
                    dep_school_id=dep_school_id,
                    passing_grade=passing_grade,
                )
                for child in node["and"]
            )
        if "or" in node:
            return any(
                _evaluate_node(
                    conn, child,
                    dep_semester=dep_semester,
                    dep_school_id=dep_school_id,
                    passing_grade=passing_grade,
                )
                for child in node["or"]
            )
    # Unknown shape — defensive False.
    return False


def evaluate_prereqs(
    conn: sqlite3.Connection, class_id: int
) -> dict:
    """Evaluate the prereq tree for one class. Returns a result dict:

      {
        "satisfied": bool,    # False iff there's a structured-tree violation
        "missing_str": str,   # human-readable rendering of the missing tree
                              # (empty string when satisfied)
        "manual_text": str,   # the prereqs_text content (empty if none)
                              # — informational only, audit doesn't enforce
        "skipped_reason": str # set if the audit couldn't run
                              # (no catalog link, no semester, no prereqs)
      }

    Per ADR-039: prereqs_text is informational. It's surfaced so the user
    knows there's a manual requirement to track, but `satisfied` is True
    iff the structured prereqs_json tree (if any) is satisfied.
    """
    from student_planner.course_catalog import _format_requirement, _render_tree

    row = conn.execute(
        """
        SELECT c.school_id, c.semester_year, c.semester_season,
               c.catalog_course_id,
               s.passing_grade,
               cc.prereqs_json, cc.prereqs_text
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    if row is None:
        return {
            "satisfied": True, "missing_str": "", "manual_text": "",
            "skipped_reason": "class not found",
        }
    if row["catalog_course_id"] is None:
        return {
            "satisfied": True, "missing_str": "", "manual_text": "",
            "skipped_reason": "no catalog link (reconcile via My Classes > Reconcile)",
        }
    if row["semester_year"] is None or row["semester_season"] is None:
        return {
            "satisfied": True, "missing_str": "", "manual_text": "",
            "skipped_reason": "no semester set (audit needs a semester to compare against)",
        }
    manual_text = row["prereqs_text"] or ""
    if row["prereqs_json"] is None:
        # No structured prereqs — satisfied vacuously. Manual text still
        # surfaces if present.
        return {
            "satisfied": True, "missing_str": "", "manual_text": manual_text,
            "skipped_reason": "",
        }
    parsed = json.loads(row["prereqs_json"])
    dep_semester = (row["semester_year"], row["semester_season"])
    satisfied = _evaluate_node(
        conn, parsed,
        dep_semester=dep_semester,
        dep_school_id=row["school_id"],
        passing_grade=row["passing_grade"],
    )
    if satisfied:
        return {
            "satisfied": True, "missing_str": "", "manual_text": manual_text,
            "skipped_reason": "",
        }
    return {
        "satisfied": False,
        "missing_str": _render_tree(conn, parsed),
        "manual_text": manual_text,
        "skipped_reason": "",
    }


def audit_plan_view(conn: sqlite3.Connection) -> None:
    """Walk every Planned/Registered/Current class, evaluate its prereqs,
    print a per-violation report. Per ADR-039 — flat listing, no cascade.

    Output groups violations by status (Planned first → most actionable
    for course planning). Each line shows the class's code + name +
    semester + the missing prereq tree's human-readable rendering.

    Manual prereq notes (prereqs_text) appear as informational lines
    regardless of structured-tree pass/fail.
    """
    log("Entering audit_plan_view", "tracking")
    print()
    log("--- Audit Plan ---", "ui")

    rows = conn.execute(
        """
        SELECT c.id, c.name, c.status, c.semester_year, c.semester_season,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE c.status IN ('planned', 'registered', 'in_progress')
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """
    ).fetchall()
    if not rows:
        log("(No planned, registered, or current classes to audit.)", "info")
        return

    # Audit each class. Split into satisfied / violations / skipped buckets
    # to render in priority order.
    violations: list[tuple[sqlite3.Row, dict]] = []
    manual_notes: list[tuple[sqlite3.Row, dict]] = []
    skipped: list[tuple[sqlite3.Row, dict]] = []
    n_clean = 0
    for r in rows:
        result = evaluate_prereqs(conn, r["id"])
        if result["skipped_reason"]:
            skipped.append((r, result))
            continue
        if not result["satisfied"]:
            violations.append((r, result))
        elif result["manual_text"]:
            manual_notes.append((r, result))
        else:
            n_clean += 1

    if violations:
        print()
        log(f"=== Prereq violations ({len(violations)}) ===", "ui")
        # Group by status (Planned first, then Registered, then Current).
        for status_filter in (
            ClassStatus.PLANNED.value,
            ClassStatus.REGISTERED.value,
            ClassStatus.IN_PROGRESS.value,
        ):
            bucket = [(r, res) for r, res in violations if r["status"] == status_filter]
            if not bucket:
                continue
            print()
            label = (
                "Planned" if status_filter == ClassStatus.PLANNED.value
                else "Registered" if status_filter == ClassStatus.REGISTERED.value
                else "Current"
            )
            log(f"--- {label} ---", "ui")
            for r, res in bucket:
                _print_violation(r, res)

    if manual_notes:
        print()
        log(f"=== Manual prereq notes ({len(manual_notes)}) ===", "ui")
        log("(These have free-text prereqs you're tracking yourself.)", "info")
        for r, res in manual_notes:
            _print_manual_note(r, res)

    if skipped:
        print()
        log(f"=== Skipped ({len(skipped)}) ===", "ui")
        log("(Couldn't audit these — see reason next to each.)", "info")
        for r, res in skipped:
            code = format_class_code(r["subject_code"], r["course_number"])
            log(
                f"  [{r['abbreviation']}/{code}] {r['name']}  "
                f"— {res['skipped_reason']}",
                "ui",
            )

    print()
    log(
        f"Summary: {n_clean} clean, {len(violations)} violation(s), "
        f"{len(manual_notes)} manual note(s), {len(skipped)} skipped.",
        "info",
    )


def _print_violation(row: sqlite3.Row, result: dict) -> None:
    code = format_class_code(row["subject_code"], row["course_number"])
    sem = format_semester(row["semester_year"], row["semester_season"])
    log(
        f"  [{row['abbreviation']}/{code}] {row['name']}  ({sem})",
        "warning",
    )
    log(f"      Missing: {result['missing_str']}", "ui")
    if result["manual_text"]:
        log(f"      Manual:  {result['manual_text']}", "ui")


def _print_manual_note(row: sqlite3.Row, result: dict) -> None:
    code = format_class_code(row["subject_code"], row["course_number"])
    sem = format_semester(row["semester_year"], row["semester_season"])
    log(f"  [{row['abbreviation']}/{code}] {row['name']}  ({sem})", "ui")
    log(f"      Manual: {result['manual_text']}", "ui")


def add_class_warn_if_prereqs_missing(
    conn: sqlite3.Connection, class_id: int
) -> None:
    """Soft-warn after Add Class if prereqs aren't satisfied. Per ADR-039:
    NEVER blocks the add; just informs the user. Skipped silently for
    Past statuses (backfill rows aren't planning-relevant) or when the
    audit can't run (no semester, no catalog link).

    Called at the end of `add_class_flow` for the audit-relevant statuses.
    """
    row = conn.execute(
        "SELECT status FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    if row is None:
        return
    if row["status"] not in (
        ClassStatus.PLANNED.value,
        ClassStatus.REGISTERED.value,
        ClassStatus.IN_PROGRESS.value,
    ):
        return
    result = evaluate_prereqs(conn, class_id)
    if result["skipped_reason"]:
        return
    if result["manual_text"]:
        # Always surface manual prereq text as a heads-up, even when the
        # structured tree is satisfied (or empty).
        print()
        log(
            f"Heads-up: this catalog course has a manual prereq note: "
            f"{result['manual_text']}",
            "info",
        )
    if not result["satisfied"]:
        print()
        log(
            f"Prereq audit warning: missing {result['missing_str']}. "
            "(Saved anyway — see Tools > Audit Plan for the full audit.)",
            "warning",
        )

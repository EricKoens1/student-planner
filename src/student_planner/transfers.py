"""Mark a class as transferred to another school (per ADR-042).

A transferred class is ONE physical row in `classes` (owned by the original
school) that contributes to TWO GPA views: the original school's
institutional + career, AND the receiving school's *career* (NOT
institutional). Ownership doesn't move.

This module is the management surface — pick a class → pick destination
school (or "(unmark)") → set/clear `transferred_to_school_id`.

Math integration is in `grades.school_career_gpa`; report rendering in
`reports.gpa_summary_view`.
"""
from __future__ import annotations

import sqlite3

from color_logger import log

from student_planner._prompt import prompt_pick
from student_planner.classes import _CLASS_DISPLAY_JOIN, format_class_code, format_semester


def mark_class_transferred_flow(conn: sqlite3.Connection) -> None:
    """Pick a completed class → pick a destination school (or unmark).

    Refusal cases:
      - No completed classes: friendly message and return.
      - Only one school in the system: a class can only transfer TO another
        school, so transfer requires at least 2 schools.
      - Destination = origin: refused (a class can't transfer to itself).

    Per ADR-042 only `status='completed'` classes can be marked — transfer
    credit is conferred at completion. Replaced classes are also excluded
    from the picker (the replacement row is what the user would mark, not
    the original).
    """
    log("Entering mark_class_transferred_flow", "tracking")
    print()
    log("--- Mark Class as Transferred ---", "ui")

    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools ORDER BY abbreviation"
    ).fetchall()
    if len(schools) < 2:
        log(
            "(Need at least 2 schools to mark a transfer. "
            "Add another school under My Info → My Schools first.)",
            "info",
        )
        return

    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.school_id, c.semester_year, c.semester_season,
               c.transferred_to_school_id,
               s.abbreviation, subj.code AS subject_code, cc.course_number,
               t.abbreviation AS t_abbr
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        LEFT JOIN schools t ON c.transferred_to_school_id = t.id
        WHERE c.status = 'completed'
          AND c.replaced_by_class_id IS NULL
        ORDER BY c.semester_year, c.semester_season, s.abbreviation,
                 subj.code, cc.course_number, c.name
        """,
    ).fetchall()
    if not rows:
        log("(No completed classes to mark.)", "info")
        return

    options: list[tuple[object, str]] = []
    for r in rows:
        code = format_class_code(r["subject_code"], r["course_number"])
        sem = format_semester(r["semester_year"], r["semester_season"]) or "(no semester)"
        marker = (
            f"  [→ {r['t_abbr']}]" if r["transferred_to_school_id"] is not None else ""
        )
        options.append(
            (r["id"], f"[{r['abbreviation']}/{code}] {r['name']}  ({sem}){marker}")
        )
    options.append((None, "Cancel"))
    class_id = prompt_pick("Pick class", options)
    if class_id is None:
        return

    cls = next(r for r in rows if r["id"] == class_id)
    code = format_class_code(cls["subject_code"], cls["course_number"])
    print()
    log(f"Selected: [{cls['abbreviation']}/{code}] {cls['name']}", "ui")
    if cls["transferred_to_school_id"] is not None:
        log(f"  Currently marked as transferred to: {cls['t_abbr']}", "ui")

    # Build destination options: every other school + "(unmark)" + "Cancel".
    dest_options: list[tuple[object, str]] = [
        (s["id"], f"[{s['abbreviation']}] {s['name']}")
        for s in schools
        if s["id"] != cls["school_id"]
    ]
    if cls["transferred_to_school_id"] is not None:
        dest_options.append(("_UNMARK_", "(unmark — no longer transferred)"))
    dest_options.append((None, "Cancel"))
    dest = prompt_pick("Pick destination school", dest_options)
    if dest is None:
        return

    new_value: int | None
    if dest == "_UNMARK_":
        new_value = None
    else:
        new_value = int(dest)  # type: ignore[arg-type]

    with conn:
        conn.execute(
            "UPDATE classes SET transferred_to_school_id = ? WHERE id = ?",
            (new_value, class_id),
        )
    log(
        f"UPDATE classes id={class_id}: transferred_to_school_id={new_value}",
        "debug",
    )
    if new_value is None:
        log(f"  Unmarked. [{cls['abbreviation']}/{code}] no longer transferred.", "success")
    else:
        dest_abbr = next(s["abbreviation"] for s in schools if s["id"] == new_value)
        log(
            f"  Marked. [{cls['abbreviation']}/{code}] now contributes to "
            f"[{dest_abbr}]'s career GPA.",
            "success",
        )

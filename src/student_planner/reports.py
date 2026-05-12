"""Reports: aggregate views over the entire dataset.

Currently just GPA summary; future additions will live alongside
(running grades overview, transcript export, etc.).
"""
from __future__ import annotations

import sqlite3

from color_logger import log

from student_planner.grades import (
    count_transfers_into,
    cumulative_gpa,
    school_career_gpa,
    school_gpa,
    semester_gpas,
)


def gpa_summary_view(conn: sqlite3.Connection) -> None:
    """Per-school institutional + career GPA, per-semester GPA, cumulative GPA.

    Per ADR-042 the per-school view splits into TWO lines per school:
      - Institutional (classes earned at this school)
      - Career (institutional + accepted transfers in — matches what the
        school's portal shows)

    Schools with no transfers in show identical institutional + career
    numbers; the career line is rendered anyway for parity (so all schools
    look the same shape).
    """
    log("Entering gpa_summary_view", "tracking")
    print()
    log("--- GPA Summary ---", "ui")

    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log("(No schools yet.)", "info")
        return

    log("Institutional GPAs (classes taken at this school):", "ui")
    for s in schools:
        result = school_gpa(conn, s["id"])
        if result is None:
            log(
                f"  [{s['abbreviation']}] {s['name']}:  —  (no completed classes)",
                "ui",
            )
        else:
            gpa, n_classes, credits = result
            log(
                f"  [{s['abbreviation']}] {s['name']}:  {gpa:.3f}  "
                f"({n_classes} class(es), {credits} credit(s))",
                "ui",
            )

    print()
    log("Career GPAs (school's portal view, including transfers in):", "ui")
    for s in schools:
        result = school_career_gpa(conn, s["id"])
        n_in = count_transfers_into(conn, s["id"])
        if n_in == 0:
            transfer_note = "  [no transfers in]"
        else:
            # Best-effort label: identify the source schools the transfers
            # came from. Most users will have one source, but join in case
            # they have multiple.
            origins = conn.execute(
                """
                SELECT DISTINCT s.abbreviation
                FROM classes c
                JOIN schools s ON c.school_id = s.id
                WHERE c.status = 'completed'
                  AND c.replaced_by_class_id IS NULL
                  AND c.transferred_to_school_id = ?
                ORDER BY s.abbreviation
                """,
                (s["id"],),
            ).fetchall()
            origin_str = ", ".join(r["abbreviation"] for r in origins)
            transfer_note = f"  [+{n_in} transfer{'s' if n_in != 1 else ''} from {origin_str}]"
        if result is None:
            log(
                f"  [{s['abbreviation']}] {s['name']}:  —  (no completed classes){transfer_note}",
                "ui",
            )
        else:
            gpa, n_classes, credits = result
            log(
                f"  [{s['abbreviation']}] {s['name']}:  {gpa:.3f}  "
                f"({n_classes} class(es), {credits} credit(s)){transfer_note}",
                "ui",
            )

    sem_gpas = semester_gpas(conn)
    if sem_gpas:
        print()
        log("By Semester (chronological):", "ui")
        for semester, gpa, n_classes, credits in sem_gpas:
            log(
                f"  {semester}:  {gpa:.3f}  "
                f"({n_classes} class(es), {credits} credit(s))",
                "ui",
            )

    print()
    cumulative = cumulative_gpa(conn)
    if cumulative is None:
        log("Cumulative GPA across all schools:  —  (no completed classes)", "info")
    else:
        gpa, n_classes, credits = cumulative
        log(
            f"Cumulative GPA across all schools:  {gpa:.3f}  "
            f"({n_classes} class(es), {credits} credit(s))",
            "ui",
        )

"""What-If grade calculator (per ADR-050).

Per-assignment, non-destructive projection of overall class grade. Pick an
ungraded assignment, get a Worst / Middle / Best table showing what the
overall class grade would be if that assignment scored:

    Worst  = 0 points        (0%)
    Middle = 80% of possible
    Best   = full points     (100%)

The overall class grade comes from `grades.class_what_if(...)`, which
delegates to the same math `class_running_grade` uses. Replace-lowest
rules (ADR-041) re-evaluate against the hypothetical scores correctly.

This module is the UI surface; the math lives in `grades.py`.
"""
from __future__ import annotations

import sqlite3

from color_logger import log

from student_planner._prompt import prompt_float, prompt_pick
from student_planner.classes import pick_class
from student_planner.grades import (
    class_running_grade,
    class_what_if,
    format_grade_pct,
)


def what_if_grades_flow(conn: sqlite3.Connection) -> None:
    """Top-level flow: pick a current class, then loop on assignment what-ifs.

    Refusal cases:
      - No current classes (handled by `pick_class`).
      - Picked class has no ungraded assignments (nothing to project).
    """
    log("Entering what_if_grades_flow", "tracking")
    print()
    log("--- What-If Grades ---", "ui")

    class_id = pick_class(conn, label="Class", in_progress_only=True)
    if class_id is None:
        return

    while True:
        ungraded = _fetch_ungraded_assignments(conn, class_id)
        if not ungraded:
            log(
                "(No ungraded assignments in this class — nothing to project.)",
                "info",
            )
            return
        assignment_id = _pick_ungraded_assignment(ungraded)
        if assignment_id is None:
            return
        keep_going = _render_what_if_table(
            conn, class_id, assignment_id, ungraded
        )
        if not keep_going:
            return


def _fetch_ungraded_assignments(
    conn: sqlite3.Connection, class_id: int
) -> list[sqlite3.Row]:
    """Return ungraded, non-bonus assignments for the class.

    Bonus rows are excluded — a what-if on a bonus is conceptually weird
    (its possible doesn't enter the denominator) and bonus_type behavior
    in weighted_equal is deferred per ADR-029. Keep this surface clean.
    """
    return conn.execute(
        """
        SELECT a.id, a.name, a.points_possible, a.category_id,
               c.name AS category_name
        FROM assignments a
        LEFT JOIN categories c ON a.category_id = c.id
        WHERE a.class_id = ?
          AND a.points_earned IS NULL
          AND a.is_bonus = 0
        ORDER BY a.category_id, a.id
        """,
        (class_id,),
    ).fetchall()


def _pick_ungraded_assignment(rows: list[sqlite3.Row]) -> int | None:
    options: list[tuple[object, str]] = []
    for r in rows:
        cat = f" [{r['category_name']}]" if r["category_name"] else ""
        options.append(
            (r["id"], f"{r['name']}{cat}  (out of {_fmt_points(r['points_possible'])})")
        )
    options.append((None, "Back"))
    return prompt_pick("Pick assignment", options)  # type: ignore[return-value]


def _render_what_if_table(
    conn: sqlite3.Connection,
    class_id: int,
    assignment_id: int,
    ungraded_rows: list[sqlite3.Row],
) -> bool:
    """Render the Worst / Middle / Best 3-row table for one assignment.

    Also runs the custom-score follow-up loop. Returns True if the user
    chose "try another assignment" (caller should loop back to pick
    another); False if the user chose "back" (caller should exit the
    flow).
    """
    asn = next(r for r in ungraded_rows if r["id"] == assignment_id)
    possible = float(asn["points_possible"])

    print()
    log(f"What if \"{asn['name']}\" (out of {_fmt_points(possible)}) scored:", "ui")

    baseline = class_running_grade(conn, class_id)
    scenarios = [
        ("Worst",  0.0,             "0%"),
        ("Middle", 0.80 * possible, "80%"),
        ("Best",   possible,        "100%"),
    ]
    for label, earned, pct_label in scenarios:
        result = class_what_if(conn, class_id, overrides={assignment_id: earned})
        _log_scenario_row(label, earned, possible, pct_label, result)

    print()
    if baseline is None:
        log(
            "Current class grade (with this assignment ungraded): "
            "(nothing else graded yet)",
            "info",
        )
    else:
        log(
            "Current class grade (with this assignment ungraded): "
            f"{format_grade_pct(baseline)}",
            "info",
        )

    return _custom_or_back_loop(conn, class_id, assignment_id, possible)


def _log_scenario_row(
    label: str,
    earned: float,
    possible: float,
    pct_label: str,
    result: float | None,
) -> None:
    earned_str = _fmt_points(earned)
    possible_str = _fmt_points(possible)
    grade_str = (
        format_grade_pct(result) if result is not None else "(no grade yet)"
    )
    log(
        f"  {label:6s} ({earned_str} / {possible_str} pts, {pct_label:>4s}) "
        f"→ Class grade: {grade_str}",
        "ui",
    )


def _custom_or_back_loop(
    conn: sqlite3.Connection,
    class_id: int,
    assignment_id: int,
    possible: float,
) -> bool:
    """Run the custom/another/back follow-up loop.

    Returns True if the user picks "another" (caller should go back to
    the pick-assignment step); False if the user picks "back" (caller
    should exit the flow). "custom" loops in place.
    """
    while True:
        print()
        choice = prompt_pick(
            "Now what?",
            [
                ("custom", "Try a custom score on this same assignment"),
                ("another", "Try another assignment"),
                ("back", "Back"),
            ],
        )
        if choice == "back":
            return False
        if choice == "another":
            return True
        # custom
        earned = prompt_float(
            f"Hypothetical points earned (out of {_fmt_points(possible)})",
            minimum=0.0,
        )
        result = class_what_if(
            conn, class_id, overrides={assignment_id: earned}
        )
        pct_label = (
            f"{(earned / possible) * 100:.1f}%" if possible > 0 else "—"
        )
        _log_scenario_row("Custom", earned, possible, pct_label, result)


def _fmt_points(value: float) -> str:
    """Render a points value without a trailing `.0` (5.0 → "5", 12.5 → "12.5")."""
    if value == int(value):
        return str(int(value))
    return f"{value:g}"

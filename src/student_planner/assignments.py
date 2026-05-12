"""Assignment-related flows: add / list / mark-status / edit / delete / view."""
from __future__ import annotations

import sqlite3
from datetime import datetime

from color_logger import log, log_input

from student_planner import grades
from student_planner._dates import fmt as _fmt, now_iso, overdue_marker
from student_planner._prompt import (
    prompt_float,
    prompt_optional,
    prompt_optional_float,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)
from student_planner.categories import pick_category
from student_planner.classes import format_class_code, pick_class
from student_planner.models import AssignmentStatus, GradingMode


def add_assignment_flow(conn: sqlite3.Connection) -> None:
    log("Entering add_assignment_flow", "tracking")
    print()
    log("--- Add Assignment ---", "ui")

    class_id = pick_class(conn, in_progress_only=True)
    if class_id is None:
        log("No current classes yet — add one from 'My Classes > Add New Class' first.", "warning")
        return
    picked = conn.execute(
        "SELECT grading_mode FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    grading_mode = picked["grading_mode"]

    name = prompt_required("Assignment name")
    due_date = _prompt_due_datetime()
    points_possible = prompt_float("Points possible", minimum=0.0)
    bonus_result = _prompt_is_bonus(grading_mode)
    if bonus_result is None:  # weighted_equal warning declined
        log("Cancelled.", "info")
        return
    is_bonus, bonus_type, bonus_weight_override = bonus_result
    points_earned = prompt_optional_float("Points earned (leave blank if ungraded)", minimum=0.0)
    status = prompt_pick(
        "Status",
        [(s.value, s.value) for s in AssignmentStatus],
    )

    category_id = None
    if grading_mode in GradingMode.weighted_values():
        category_id = pick_category(conn, class_id)

    notes = prompt_optional("Notes")

    with conn:
        cur = conn.execute(
            """
            INSERT INTO assignments
                (class_id, category_id, name, status, due_date,
                 points_earned, points_possible, notes, is_bonus, bonus_type,
                 bonus_weight_override)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                class_id,
                category_id,
                name,
                status,
                due_date.isoformat(timespec="seconds"),
                points_earned,
                points_possible,
                notes,
                int(is_bonus),
                bonus_type,
                bonus_weight_override,
            ),
        )
    log(
        f"INSERT assignments id={cur.lastrowid}: class_id={class_id}, "
        f"status={status}, due={due_date.isoformat(timespec='seconds')}, "
        f"points={points_earned}/{points_possible}, is_bonus={int(is_bonus)}, "
        f"bonus_type={bonus_type!r}, bonus_weight_override={bonus_weight_override!r}",
        "debug",
    )
    print()
    if is_bonus:
        label = f"bonus assignment ({bonus_type})"
    else:
        label = "assignment"
    log(f"Added {label} '{name}' (id={cur.lastrowid}).", "success")


def _prompt_is_bonus(
    grading_mode: str,
) -> tuple[bool, str | None, float | None] | None:
    """Bonus yes/no prompt + type pick + warning gate for weighted_equal classes.

    Returns:
      (False, None, None)        → not a bonus (default).
      (True, "refill", override) → bonus, refill semantics. ADR-049 default.
      (True, "overflow", override)→ bonus, overflow semantics.
      None                       → user said yes to bonus in a weighted_equal
                                   class but declined the deferral warning.
                                   Caller aborts the whole add/edit flow.

    The third element is the optional manual weight-override per ADR-051;
    None means "use the standard refill/overflow algorithm." Only offered
    for weighted_points classes — the override is meaningless in raw_points
    (which has no category weights) and goes unused in weighted_equal
    where bonuses are excluded entirely per the ADR-029 deferral.

    Per ADR-029 + ADR-049, bonus handling for weighted_equal is deferred —
    the flag and bonus_type are still stored (so the row carries the user's
    intent and the [bonus: …] marker shows in views), but the running grade
    silently excludes the bonus until the deferral resolves. The warning
    makes that explicit so the user isn't surprised when their bonus doesn't
    show up in the percentage.
    """
    is_bonus = prompt_yes_no("Is this a bonus / extra-credit assignment?", default=False)
    if not is_bonus:
        return (False, None, None)
    bonus_type = _prompt_bonus_type()
    if grading_mode == GradingMode.WEIGHTED_EQUAL.value:
        log(
            "Note: bonus handling in weighted_equal classes is not yet "
            "implemented (per ADR-029 — awaiting LMS reference to anchor "
            "the math). This applies to both refill and overflow types. "
            "The flag and type will be stored, and the [bonus: "
            f"{bonus_type}] marker will appear in views, but the bonus's "
            "points_earned will NOT be reflected in the running grade "
            "until the deferral is resolved. If your LMS shows extra "
            "credit lifting your category percentage, the app's display "
            "will be lower than the LMS until then.",
            "warning",
        )
        if not prompt_yes_no("Continue with this assignment marked as bonus?", default=False):
            return None
    # ADR-051: the manual override only matters for weighted_points
    # (raw_points has no per-row weight slot to override; weighted_equal
    # excludes bonuses from math entirely per ADR-029 deferral).
    override: float | None = None
    if grading_mode == GradingMode.WEIGHTED_POINTS.value and prompt_yes_no(
        "Manually override this bonus's earned weight to match your LMS?",
        default=False,
    ):
        override = _prompt_bonus_weight_override()
    return (True, bonus_type, override)


def _prompt_bonus_weight_override(current: float | None = None) -> float | None:
    """Optional manual weight-override prompt for bonus rows. ADR-051.

    Returns the user's chosen override (in percentage points of the overall
    grade) or None to leave the bonus row to the standard refill/overflow
    algorithm. When `current` is set, blank-Enter keeps it and `-` clears.

    The escape hatch exists for LMS-discrepancy cases where the platform
    (typically D2L with a non-standard category Max-Points config) computes
    a different earned weight for the bonus than our refill/overflow math
    produces, and the user can't see the instructor-side config to figure
    out why. The override REPLACES the algorithm for this row only; other
    bonus rows in the same category still run through the standard math.

    Callers are responsible for the upstream "do you want to set/edit an
    override?" yes/no — this helper just collects the value (or keeps /
    clears the existing one in edit mode).
    """
    if current is not None:
        log(f"  Current bonus weight override: {current:g} percentage points", "ui")
        raw = log_input(
            "New override (blank = keep, '-' = clear, or enter a number): "
        ).strip()
        if raw == "":
            return current
        if raw == "-":
            return None
        try:
            return float(raw)
        except ValueError:
            log("(Not a number — keeping current value.)", "warning")
            return current

    log(
        "Enter the bonus's contribution in percentage points of the overall "
        "grade (e.g. 0.72 if your LMS shows 'Weight Achieved: 0.72'). This "
        "replaces the refill/overflow math for this row only.",
        "info",
    )
    return prompt_float("Override (percentage points)", minimum=0.0)


def _prompt_bonus_type() -> str:
    """Pick refill vs overflow for a bonus assignment. ADR-049.

    Refill is recommended (option 1) — the conservative choice. A wrong
    pick of refill on an actually-overflow bonus understates the running
    grade (the user notices and toggles); a wrong pick of overflow on an
    actually-refill bonus overstates (the user might not catch it until
    they cross-check with the LMS, by which point they've already made
    study decisions on a bad number).
    """
    return prompt_pick(
        "Bonus type",
        [
            (
                "refill",
                "Refill (recommended)",
                "Caps the category (or class total in raw_points) at 100% — "
                "the bonus fills the gap to a perfect score but does not "
                "overshoot. Matches D2L's 'Can Exceed Category Weight = No' "
                "instructor setting.",
            ),
            (
                "overflow",
                "Overflow",
                "Can push the category (or class total) above 100% — the "
                "bonus adds freely on top of the regular total. Matches "
                "Canvas defaults and D2L's 'Can Exceed Category Weight = "
                "Yes' setting.",
            ),
        ],
    )


def upcoming_assignments_view(conn: sqlite3.Connection) -> None:
    """All in-flight assignments ordered by due date, with overdue flagged.

    Per ADR-026, `Submitted` is excluded — once you've handed something in
    it's out of your hands. Use `view_submitted_assignments` to triage the
    awaiting-grade pile.
    """
    log("Entering upcoming_assignments_view", "tracking")
    now = now_iso()
    rows = conn.execute(
        """
        SELECT a.name, a.due_date, a.status, a.points_earned, a.points_possible,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.status NOT IN ('Done', 'Submitted')
        ORDER BY a.due_date ASC
        """
    ).fetchall()
    log(f"Fetched {len(rows)} upcoming assignment(s)", "debug")
    print()
    log("--- Upcoming Assignments ---", "ui")
    if not rows:
        log("(Nothing outstanding.)", "info")
        return
    for r in rows:
        marker = overdue_marker(r["due_date"], now)
        pe, pp = r["points_earned"], r["points_possible"]
        pts = f"{pe}/{pp}" if pe is not None else f"?/{pp}"
        code = format_class_code(r["subject_code"], r["course_number"])
        log(
            f"  [{r['abbreviation']}/{code}] {r['name']}  "
            f"due {_fmt(r['due_date'])}  ({r['status']}, {pts}){marker}",
            "ui",
        )


def view_submitted_assignments(conn: sqlite3.Connection) -> None:
    """Triage flow for the awaiting-grade pile.

    Per ADR-026, Submitted items are hidden from upcoming/overdue/due-soon
    views because they're out of your hands. This is the dedicated spot to
    review and resolve them as grades come back from the instructor. Per
    the 2026-04-27 follow-up, this is interactive: pick an assignment,
    then mark it Done (records the grade) or Rejected (back to In Progress
    if the instructor bounced it). The list re-fetches between actions so
    a row drops out as soon as it leaves the Submitted state, letting the
    user plow through batched grade arrivals in one sitting.

    Sorted by due_date ASC: longest-waiting first.
    """
    log("Entering view_submitted_assignments", "tracking")
    while True:
        rows = conn.execute(
            """
            SELECT a.id, a.name, a.due_date, a.points_earned, a.points_possible,
                   a.is_bonus, a.bonus_type, s.abbreviation,
                   subj.code AS subject_code, cc.course_number
            FROM assignments a
            JOIN classes c ON a.class_id = c.id
            JOIN schools s ON c.school_id = s.id
            LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
            LEFT JOIN subjects subj ON cc.subject_id = subj.id
            WHERE a.status = 'Submitted'
            ORDER BY a.due_date ASC
            """
        ).fetchall()
        log(f"Fetched {len(rows)} submitted assignment(s)", "debug")
        print()
        log("--- Submitted (awaiting grade) ---", "ui")
        if not rows:
            log("(Nothing submitted and waiting.)", "info")
            return
        for i, r in enumerate(rows, start=1):
            pe, pp = r["points_earned"], r["points_possible"]
            pts = f"{pe}/{pp}" if pe is not None else f"?/{pp}"
            bonus_suffix = _format_bonus_marker(r)
            code = format_class_code(r["subject_code"], r["course_number"])
            log(
                f"  {i}. [{r['abbreviation']}/{code}] {r['name']}  "
                f"due {_fmt(r['due_date'])}  ({pts}){bonus_suffix}",
                "menu",
            )
        log("  0. Back", "menu")
        choice = log_input("Choose an assignment to triage: ").strip()
        if choice == "0":
            return
        try:
            idx = int(choice)
        except ValueError:
            log("  (enter a number)", "warning")
            continue
        if not (1 <= idx <= len(rows)):
            log("  (out of range)", "warning")
            continue
        _triage_submitted(conn, rows[idx - 1])


def _triage_submitted(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """Per-assignment action menu for a single Submitted row.

    Mark Done first (the common case — instructor graded it). Mark Rejected
    flips back to In Progress so the user picks it up again. Back / no
    change leaves the row alone and returns to the Submitted list.
    """
    print()
    log(
        f"[{row['abbreviation']}/{format_class_code(row['subject_code'], row['course_number'])}] {row['name']}  "
        f"due {_fmt(row['due_date'])}  (out of {row['points_possible']:g})",
        "ui",
    )
    log("  1. Mark Done (record grade)", "menu")
    log("  2. Mark Rejected (back to In Progress)", "menu")
    log("  0. Back / No change", "menu")
    while True:
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                _mark_done_with_grade(conn, row)
                return
            case "2":
                _mark_rejected(conn, row)
                return
            case "0":
                log("(No change.)", "info")
                return
            case _:
                log("Unknown choice — try again.", "warning")


def _mark_done_with_grade(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    points_earned = prompt_float("Points earned", minimum=0.0)
    with conn:
        conn.execute(
            "UPDATE assignments SET status = 'Done', points_earned = ? WHERE id = ?",
            (points_earned, row["id"]),
        )
    log(
        f"UPDATE assignments id={row['id']}: status=Done, points_earned={points_earned}",
        "debug",
    )
    pp = row["points_possible"]
    pct = (points_earned / pp * 100) if pp else 0.0
    log(f"Recorded {points_earned}/{pp} = {pct:.1f}%. Status updated to Done.", "success")


def _mark_rejected(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    with conn:
        conn.execute(
            "UPDATE assignments SET status = 'In Progress' WHERE id = ?",
            (row["id"],),
        )
    log(f"UPDATE assignments id={row['id']}: status=In Progress (rejected)", "debug")
    log(f"Marked '{row['name']}' as rejected — status is now In Progress.", "success")


def view_assignments_flow(conn: sqlite3.Connection) -> None:
    """Per-class detailed assignment view. Designed for cross-checking against
    the LMS.

    For raw_points classes: flat list of every assignment with points + status,
    plus a total at the end.

    For weighted classes: grouped by category with per-category totals
    showing both the raw point sum AND the category average per the mode's
    formula (mean-of-percentages for weighted_equal, sum-of-points for
    weighted_points). Orphan assignments — ones with no category — get their
    own clearly-flagged section since they're the most common silent cause
    of running-grade discrepancies.
    """
    log("Entering view_assignments_flow", "tracking")
    print()
    log("--- View Assignments ---", "ui")
    # Per 2026-04-29 polish: scope to current classes that actually have
    # assignments. Past classes don't get assignments edited; empty
    # classes have nothing to view.
    n_eligible = conn.execute(
        "SELECT COUNT(*) FROM classes c WHERE c.status = 'in_progress' "
        "AND EXISTS (SELECT 1 FROM assignments a WHERE a.class_id = c.id)"
    ).fetchone()[0]
    if n_eligible == 0:
        log("(No current classes with assignments.)", "info")
        return
    class_id = pick_class(conn, in_progress_only=True, has_assignments=True)
    if class_id is None:
        # User picked Cancel.
        return
    class_info = conn.execute(
        """
        SELECT c.name, c.grading_mode,
               subj.code AS subject_code, cc.course_number
        FROM classes c
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    code = format_class_code(class_info["subject_code"], class_info["course_number"])
    print()
    log(f"[{code}] {class_info['name']}  ({class_info['grading_mode']})", "ui")
    print()

    if class_info["grading_mode"] == GradingMode.RAW_POINTS.value:
        _view_raw(conn, class_id)
    else:
        _view_weighted(conn, class_id, class_info["grading_mode"])


def _view_raw(conn: sqlite3.Connection, class_id: int) -> None:
    rows = conn.execute(
        """
        SELECT name, status, due_date, points_earned, points_possible, is_bonus, bonus_type, notes
        FROM assignments WHERE class_id = ?
        ORDER BY due_date ASC
        """,
        (class_id,),
    ).fetchall()
    if not rows:
        log("(No assignments yet.)", "info")
        return
    for r in rows:
        _log_assignment_row(r)
    print()
    points = grades.class_graded_points(conn, class_id)
    grade = grades.class_running_grade(conn, class_id)
    if points and grade is not None:
        log(
            f"Total graded: {points[0]:g}/{points[1]:g} pts  ({grades.format_grade_pct(grade)})",
            "ui",
        )
    else:
        log("(Nothing graded yet.)", "info")


def _view_weighted(
    conn: sqlite3.Connection, class_id: int, grading_mode: str
) -> None:
    cats = conn.execute(
        """
        SELECT id, name, weight_percent
        FROM categories WHERE class_id = ?
        ORDER BY name
        """,
        (class_id,),
    ).fetchall()
    if not cats:
        log("(No categories defined for this weighted class — every assignment is an orphan.)", "warning")
        log("Set up categories via My Classes > Manage Categories.", "info")
        print()
        # Show the orphan list so the user can still see what's there.
        _show_orphans(conn, class_id, header="All assignments (orphan):")
        return

    equal_share = grading_mode == GradingMode.WEIGHTED_EQUAL.value
    swap = grades._lookup_replace_lowest_swap(conn, class_id)
    for cat in cats:
        log(f"Category: {cat['name']} ({cat['weight_percent']:g}%)", "ui")
        rows = conn.execute(
            """
            SELECT id, name, status, due_date, points_earned, points_possible,
                   is_bonus, bonus_type, bonus_weight_override, notes
            FROM assignments WHERE category_id = ?
            ORDER BY due_date ASC
            """,
            (cat["id"],),
        ).fetchall()
        if not rows:
            log("  (no assignments yet)", "info")
            print()
            continue
        contributions = _per_row_contributions(
            rows, cat_weight=float(cat["weight_percent"]),
            equal_share=equal_share, swap=swap,
        )
        for r in rows:
            c = contributions.get(r["id"])
            if c is None:
                _log_assignment_row(r, indent="  ")
            else:
                earned, possible, tag = c
                _log_assignment_row(
                    r, indent="  ",
                    contribution=(earned, possible),
                    contribution_tag=tag,
                )
        graded = [r for r in rows if r["points_earned"] is not None]
        if graded:
            # Bonus partition mirrors `_weighted_points_sum` in grades.py
            # per ADR-029 + ADR-049: weighted_points splits bonus rows into
            # refill (capped at category weight) and overflow (uncapped);
            # weighted_equal excludes bonuses from cat_avg entirely (the
            # ADR-029 deferral). Keeping this display in lockstep with the
            # math function is critical so the LMS-cross-check stays accurate.
            regular = [r for r in graded if not r["is_bonus"]]
            refill_bonuses = [
                r for r in graded if r["is_bonus"] and r["bonus_type"] == "refill"
            ]
            overflow_bonuses = [
                r for r in graded if r["is_bonus"] and r["bonus_type"] != "refill"
            ]
            refill_earned = sum(r["points_earned"] for r in refill_bonuses)
            overflow_earned = sum(r["points_earned"] for r in overflow_bonuses)
            regular_earned = sum(r["points_earned"] for r in regular)
            regular_possible = sum(r["points_possible"] for r in regular)

            cat_avg: float | None
            if not regular:
                # Only bonus rows graded → no defined cat_avg yet.
                cat_avg = None
            elif equal_share:
                cat_avg = sum(
                    r["points_earned"] / r["points_possible"] for r in regular
                ) / len(regular)
            else:
                refill_contrib = min(
                    refill_earned, max(0.0, regular_possible - regular_earned)
                )
                cat_avg = (
                    (regular_earned + refill_contrib + overflow_earned)
                    / regular_possible
                    if regular_possible
                    else None
                )

            if cat_avg is None:
                log("  (no regular graded items yet — bonus alone has no defined cat_avg)", "info")
            else:
                weighted = cat["weight_percent"] * cat_avg
                bonus_note = _format_bonus_note(
                    refill_bonuses, overflow_bonuses,
                    refill_earned, overflow_earned, equal_share,
                )
                # Display "raw" numerator: in weighted_equal we show regular
                # only (bonuses excluded); in weighted_points we show the
                # effective numerator that fed cat_avg.
                if equal_share:
                    sum_e_display = regular_earned
                else:
                    refill_contrib = min(
                        refill_earned, max(0.0, regular_possible - regular_earned)
                    )
                    sum_e_display = regular_earned + refill_contrib + overflow_earned
                log(
                    f"  Raw: {sum_e_display:g}/{regular_possible:g}   "
                    f"Cat avg: {cat_avg * 100:.2f}%   "
                    f"→ Weighted: {weighted:.2f}/{cat['weight_percent']:g}"
                    f"{bonus_note}",
                    "ui",
                )
        else:
            log("  (no graded assignments yet)", "info")
        print()

    _show_orphans(conn, class_id)

    points = grades.class_graded_points(conn, class_id)
    grade = grades.class_running_grade(conn, class_id)
    if points and grade is not None:
        log(
            f"Weighted total: {points[0]:g}/{points[1]:g}  "
            f"→ Running grade: {grades.format_grade_pct(grade)}",
            "ui",
        )
    else:
        log("(Nothing graded yet.)", "info")


def _show_orphans(
    conn: sqlite3.Connection,
    class_id: int,
    header: str = "Orphan assignments (no category — excluded from grade):",
) -> None:
    """Render a clearly-flagged section listing assignments with category_id=NULL.

    The most common silent cause of grade-vs-LMS discrepancies for weighted
    classes: an assignment where the user skipped the category picker.
    Surfaces them here so the user can spot and fix.
    """
    orphans = conn.execute(
        """
        SELECT name, status, due_date, points_earned, points_possible, is_bonus, bonus_type, notes
        FROM assignments
        WHERE class_id = ? AND category_id IS NULL
        ORDER BY due_date ASC
        """,
        (class_id,),
    ).fetchall()
    if not orphans:
        return
    log(header, "warning")
    for r in orphans:
        _log_assignment_row(r, indent="  ")
    print()


def _format_bonus_marker(r: sqlite3.Row) -> str:
    """Build the trailing `  [bonus: refill]` / `  [bonus: overflow]` marker.

    Returns "" for non-bonus rows or when `is_bonus` isn't in the SELECT
    (the keys() check matches the opportunistic-column convention used in
    `_log_assignment_row`). For bonus rows missing `bonus_type` (legacy
    SELECTs that don't fetch the column), falls back to the bare `[bonus]`
    marker so older view code doesn't crash post-migration.
    """
    if "is_bonus" not in r.keys() or not r["is_bonus"]:
        return ""
    if "bonus_type" in r.keys() and r["bonus_type"]:
        return f"  [bonus: {r['bonus_type']}]"
    return "  [bonus]"


def _format_bonus_note(
    refill_bonuses: list,
    overflow_bonuses: list,
    refill_earned: float,
    overflow_earned: float,
    equal_share: bool,
) -> str:
    """Trailing annotation on a category's weighted line. ADR-049.

    weighted_equal: any bonuses → "(bonus excluded — ADR-029 deferred)".
    weighted_points: breaks out refill vs overflow when both are present;
    simplifies to just one bucket when only one type contributes.
    """
    if not refill_bonuses and not overflow_bonuses:
        return ""
    if equal_share:
        return "  (bonus excluded — ADR-029 deferred)"
    parts = []
    if refill_bonuses:
        parts.append(f"{refill_earned:g} refill")
    if overflow_bonuses:
        parts.append(f"{overflow_earned:g} overflow")
    return f"  (incl. {' + '.join(parts)} bonus pts)"


def _log_assignment_row(
    r: sqlite3.Row,
    indent: str = "",
    contribution: tuple[float, float] | None = None,
    contribution_tag: str = "",
) -> None:
    pe = r["points_earned"]
    pp = r["points_possible"]
    if pe is None:
        marker = "[ungraded]"
        pts = f"?/{pp:g}"
    else:
        marker = "[graded]  "
        pct = (pe / pp * 100) if pp else 0.0
        pts = f"{pe:g}/{pp:g} ({pct:.1f}%)"
    # `is_bonus` is included opportunistically — older callers' SELECTs that
    # don't fetch the column will fall back to non-bonus display. Keeping it
    # optional here lets us extend the marker without rewriting every caller
    # at once. (Today every caller is updated; the keys() check is the
    # belt-and-suspenders safety.)
    bonus_suffix = _format_bonus_marker(r)
    # Per-row contribution to the overall class % — only passed in from
    # _view_weighted, and only for rows that have a defined share under the
    # current running-grade math (graded regulars, applied refill/overflow
    # bonuses in weighted_points). For LMS cross-check the e/p split is
    # what you want to sum across rows.
    if contribution is not None:
        earned_share, possible_share = contribution
        # ADR-051: manually-overridden bonuses are displayed as just the
        # earned value (no /denominator), matching how D2L renders bonus
        # weight-achieved as a standalone number. The trailing tag (e.g.
        # "(manual)") makes the source of the value obvious so the user
        # can tell at a glance which rows were typed in vs computed.
        if contribution_tag == "manual":
            bonus_suffix = f"{bonus_suffix}  → {earned_share:.2f} (manual)"
        else:
            bonus_suffix = f"{bonus_suffix}  → {earned_share:.2f}/{possible_share:.2f}"
    log(
        f"{indent}{marker} {r['name']}  {pts}  "
        f"due {_fmt(r['due_date'])}  ({r['status']}){bonus_suffix}",
        "ui",
    )
    # Surface the assignment's notes column when set, indented under the
    # main row. `notes` is opportunistic — same pattern as `is_bonus` —
    # so older callers whose SELECT doesn't include the column still work.
    if "notes" in r.keys() and r["notes"]:
        log(f"{indent}             Notes: {r['notes']}", "ui")


def _per_row_contributions(
    rows: list[sqlite3.Row],
    *,
    cat_weight: float,
    equal_share: bool,
    swap: dict | None,
) -> dict[int, tuple[float, float, str]]:
    """Compute each row's contribution (earned_share, possible_share) to the
    overall class %, mirroring the math in `grades._weighted_points_sum`.

    weighted_equal: each regular graded row shares `cat_weight / n_regular`.
    weighted_points: each regular row's slice is `cat_weight * pp / total_pp`.

    Bonus handling per ADR-029 + ADR-049:
      - weighted_equal bonus rows → no contribution (deferred).
      - weighted_points refill bonus → contributes up to the remaining gap,
        applied row-by-row in DB order so the per-row sum matches the
        aggregate `min(refill_total, gap)` cap in `_weighted_points_sum`.
      - weighted_points overflow bonus → contributes uncapped at
        `pe * cat_weight / regular_possible`.

    Replace-lowest swap (ADR-041): if a row is the swap target, the
    earned-share numerator uses the substituted value, matching the grade
    function. The possible-share stays the same.

    Ungraded rows, orphan rows, and rows in a category with no graded
    regulars get no entry in the returned dict — `_log_assignment_row`
    interprets that as "no column to render."
    """
    regulars_graded = [
        r for r in rows
        if not r["is_bonus"] and r["points_earned"] is not None and r["points_possible"]
    ]
    if not regulars_graded:
        return {}
    out: dict[int, tuple[float, float, str]] = {}

    if equal_share:
        n = len(regulars_graded)
        slice_w = cat_weight / n
        for r in regulars_graded:
            pe = r["points_earned"]
            pp = r["points_possible"]
            if swap and r["id"] == swap["target_assignment_id"]:
                pe = swap["new_earned"]
            out[r["id"]] = ((pe / pp) * slice_w, slice_w, "")
        # ADR-029 deferred: bonus rows in weighted_equal contribute nothing.
        return out

    # weighted_points
    regular_earned = sum(r["points_earned"] for r in regulars_graded)
    regular_possible = sum(r["points_possible"] for r in regulars_graded)
    if not regular_possible:
        return {}
    # Apply replace-lowest to the swap-target row only; the aggregate
    # numerator change doesn't otherwise touch per-row shares.
    for r in regulars_graded:
        pe = r["points_earned"]
        pp = r["points_possible"]
        if swap and r["id"] == swap["target_assignment_id"]:
            pe = swap["new_earned"]
        out[r["id"]] = (
            pe * cat_weight / regular_possible,
            pp * cat_weight / regular_possible,
            "",
        )
    # Bonus rows — walk in DB order so refill row-by-row totals to the
    # aggregate min(refill_total, gap) used in _weighted_points_sum.
    gap = max(0.0, regular_possible - regular_earned)
    for r in rows:
        if not r["is_bonus"] or r["points_earned"] is None or not r["points_possible"]:
            continue
        # ADR-051: per-row manual override — use the literal value, skip
        # the refill/overflow algorithm for this row. Matches what
        # `_weighted_points_sum` does. Refill `gap` is unaffected because
        # the manual override bypasses refill semantics entirely.
        if "bonus_weight_override" in r.keys() and r["bonus_weight_override"] is not None:
            out[r["id"]] = (float(r["bonus_weight_override"]), 0.0, "manual")
            continue
        pe = r["points_earned"]
        if r["bonus_type"] == "refill":
            applied = min(pe, gap)
            gap -= applied
            if applied > 0:
                out[r["id"]] = (applied * cat_weight / regular_possible, 0.0, "")
        else:
            # overflow (or NULL/legacy → overflow semantics, matching grades.py)
            out[r["id"]] = (pe * cat_weight / regular_possible, 0.0, "")
    return out


def mark_status_flow(conn: sqlite3.Connection) -> None:
    """Daily-use shortcut: pick a non-Done assignment, set its status."""
    log("Entering mark_status_flow", "tracking")
    print()
    log("--- Mark Assignment Status ---", "ui")
    class_id = pick_class(conn, in_progress_only=True)
    if class_id is None:
        log("(No current classes.)", "info")
        return
    rows = conn.execute(
        """
        SELECT a.id, a.name, a.status, a.due_date, s.abbreviation,
               subj.code AS subject_code, cc.course_number
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.class_id = ? AND a.status != 'Done'
        ORDER BY a.due_date ASC
        """,
        (class_id,),
    ).fetchall()
    log(f"Fetched {len(rows)} non-Done assignment(s) for class_id={class_id}", "debug")
    if not rows:
        log("(No outstanding assignments in that class.)", "info")
        return

    assignment_id = prompt_pick(
        "Assignment",
        [
            (
                r["id"],
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}  "
                f"due {_fmt(r['due_date'])}  ({r['status']})",
            )
            for r in rows
        ],
    )
    new_status = prompt_pick(
        "New status",
        [(s.value, s.value) for s in AssignmentStatus],
    )
    with conn:
        conn.execute(
            "UPDATE assignments SET status = ? WHERE id = ?",
            (new_status, assignment_id),
        )
    log(f"UPDATE assignments id={assignment_id}: status={new_status}", "debug")
    log(f"Status updated to '{new_status}'.", "success")


def add_grade_flow(conn: sqlite3.Connection) -> None:
    """Record a grade for a Done-but-ungraded assignment.

    Narrower than edit_assignment_flow: only one prompt (points_earned),
    and the picker is filtered to the "awaiting grade" worklist.
    """
    log("Entering add_grade_flow", "tracking")
    print()
    log("--- Add Grade ---", "ui")
    class_id = pick_class(conn, in_progress_only=True)
    if class_id is None:
        log("(No current classes.)", "info")
        return
    rows = conn.execute(
        """
        SELECT a.id, a.name, a.points_possible, s.abbreviation,
               subj.code AS subject_code, cc.course_number
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.class_id = ? AND a.status = 'Done' AND a.points_earned IS NULL
        ORDER BY a.due_date ASC
        """,
        (class_id,),
    ).fetchall()
    log(f"Fetched {len(rows)} ungraded Done assignment(s) for class_id={class_id}", "debug")
    if not rows:
        log("(No done assignments awaiting a grade in that class.)", "info")
        return

    assignment_id = prompt_pick(
        "Assignment",
        [
            (
                r["id"],
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}  (out of {r['points_possible']})",
            )
            for r in rows
        ],
    )
    picked = next(r for r in rows if r["id"] == assignment_id)
    points_earned = prompt_float("Points earned", minimum=0.0)

    with conn:
        conn.execute(
            "UPDATE assignments SET points_earned = ? WHERE id = ?",
            (points_earned, assignment_id),
        )
    log(f"UPDATE assignments id={assignment_id}: points_earned={points_earned}", "debug")

    pp = picked["points_possible"]
    pct = (points_earned / pp * 100) if pp else 0.0
    log(f"Recorded {points_earned}/{pp} = {pct:.1f}%", "success")


def edit_assignment_flow(conn: sqlite3.Connection) -> None:
    """Edit any field of an existing assignment.

    Each prompt shows the current value; pressing Enter keeps it.
    Headline use case: updating points_earned to record a grade.
    """
    log("Entering edit_assignment_flow", "tracking")
    print()
    log("--- Edit Assignment ---", "ui")
    class_id = pick_class(conn, in_progress_only=True)
    if class_id is None:
        log("(No current classes.)", "info")
        return
    rows = conn.execute(
        """
        SELECT a.id, a.name, a.status, a.due_date,
               a.points_earned, a.points_possible, a.notes,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.class_id = ?
        ORDER BY a.due_date ASC
        """,
        (class_id,),
    ).fetchall()
    log(f"Fetched {len(rows)} assignment(s) for edit picker (class_id={class_id})", "debug")
    if not rows:
        log("(No assignments in that class.)", "info")
        return

    assignment_id = prompt_pick(
        "Assignment",
        [
            (
                r["id"],
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}  "
                f"due {_fmt(r['due_date'])}  ({r['status']})",
            )
            for r in rows
        ],
    )
    current = conn.execute(
        """
        SELECT a.name, a.status, a.due_date, a.points_earned, a.points_possible,
               a.notes, a.is_bonus, a.bonus_type, a.bonus_weight_override,
               c.grading_mode
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        WHERE a.id = ?
        """,
        (assignment_id,),
    ).fetchone()

    print()
    log("Press Enter to keep the current value for any field.", "info")
    log(f"  Current name:           {current['name']}", "ui")
    new_name = log_input("New name: ").strip() or current["name"]

    log(f"  Current due date:       {_fmt(current['due_date'])}", "ui")
    new_due_iso = _prompt_due_datetime_optional(current["due_date"])

    log(f"  Current points possible: {current['points_possible']}", "ui")
    new_pp = _prompt_float_keep("New points possible", current["points_possible"], minimum=0.0)

    pe_display = current["points_earned"] if current["points_earned"] is not None else "(ungraded)"
    log(f"  Current points earned:   {pe_display}", "ui")
    new_pe = _prompt_points_earned_keep(current["points_earned"])

    log(f"  Current status:          {current['status']}", "ui")
    if prompt_yes_no("Change status?", default=False):
        new_status = prompt_pick(
            "New status",
            [(s.value, s.value) for s in AssignmentStatus],
        )
    else:
        new_status = current["status"]

    if current["is_bonus"]:
        bonus_display = f"yes ({current['bonus_type']})"
    else:
        bonus_display = "no"
    log(f"  Current bonus flag:      {bonus_display}", "ui")
    if prompt_yes_no("Change bonus flag?", default=False):
        bonus_result = _prompt_is_bonus(current["grading_mode"])
        if bonus_result is None:
            log("Cancelled.", "info")
            return
        new_is_bonus, new_bonus_type, new_bonus_override = bonus_result
    else:
        new_is_bonus = bool(current["is_bonus"])
        new_bonus_type = current["bonus_type"]
        # ADR-051: keep the existing override unless the user wants to
        # edit just the override (without flipping the bonus flag itself).
        # Only meaningful in weighted_points — raw_points has no per-row
        # weight and weighted_equal excludes bonuses from math.
        new_bonus_override = current["bonus_weight_override"]
        if (
            new_is_bonus
            and current["grading_mode"] == GradingMode.WEIGHTED_POINTS.value
        ):
            if new_bonus_override is not None or prompt_yes_no(
                "Set a manual weight override on this bonus?", default=False
            ):
                new_bonus_override = _prompt_bonus_weight_override(
                    current=new_bonus_override
                )

    notes_display = current["notes"] if current["notes"] else "(none)"
    log(f"  Current notes:           {notes_display}", "ui")
    notes_input = log_input("New notes (blank = keep, '-' = clear): ").strip()
    if notes_input == "":
        new_notes = current["notes"]
    elif notes_input == "-":
        new_notes = None
    else:
        new_notes = notes_input

    # Per ADR-049's second CHECK: bonus_type must be NULL when is_bonus = 0.
    # Per ADR-051: bonus_weight_override likewise must be NULL when
    # is_bonus = 0 (enforced at app layer per the ADR's CHECK omission).
    if not new_is_bonus:
        new_bonus_type = None
        new_bonus_override = None
    with conn:
        conn.execute(
            """
            UPDATE assignments
            SET name = ?, due_date = ?, points_possible = ?, points_earned = ?,
                status = ?, notes = ?, is_bonus = ?, bonus_type = ?,
                bonus_weight_override = ?
            WHERE id = ?
            """,
            (new_name, new_due_iso, new_pp, new_pe, new_status, new_notes,
             int(new_is_bonus), new_bonus_type, new_bonus_override, assignment_id),
        )
    log(
        f"UPDATE assignments id={assignment_id}: name={new_name!r}, due={new_due_iso}, "
        f"points={new_pe}/{new_pp}, status={new_status}, is_bonus={int(new_is_bonus)}, "
        f"bonus_type={new_bonus_type!r}, bonus_weight_override={new_bonus_override!r}",
        "debug",
    )
    print()
    log("Assignment updated.", "success")


def delete_assignment_flow(conn: sqlite3.Connection) -> None:
    """Pick an assignment (within a chosen class), confirm, and DELETE."""
    log("Entering delete_assignment_flow", "tracking")
    print()
    log("--- Delete Assignment ---", "ui")
    class_id = pick_class(conn, in_progress_only=False)
    if class_id is None:
        log("(No classes yet.)", "info")
        return
    rows = conn.execute(
        """
        SELECT a.id, a.name, a.status, a.due_date,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.class_id = ?
        ORDER BY a.due_date ASC
        """,
        (class_id,),
    ).fetchall()
    log(f"Fetched {len(rows)} assignment(s) for delete picker (class_id={class_id})", "debug")
    if not rows:
        log("(No assignments in that class.)", "info")
        return

    assignment_id = prompt_pick(
        "Assignment to delete",
        [
            (
                r["id"],
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}  "
                f"due {_fmt(r['due_date'])}  ({r['status']})",
            )
            for r in rows
        ],
    )
    picked = next(r for r in rows if r["id"] == assignment_id)
    log(
        f"Selected: [{picked['abbreviation']}/{format_class_code(picked['subject_code'], picked['course_number'])}] {picked['name']}  "
        f"due {_fmt(picked['due_date'])}",
        "ui",
    )
    if not prompt_yes_no("Permanently delete this assignment?", default=False):
        log("Cancelled.", "info")
        return

    with conn:
        conn.execute("DELETE FROM assignments WHERE id = ?", (assignment_id,))
    log(f"DELETE assignments id={assignment_id}", "debug")
    log(f"Deleted '{picked['name']}'.", "success")


def _prompt_due_datetime_optional(current_iso: str) -> str:
    """Like _prompt_due_datetime but blank input keeps current_iso."""
    while True:
        s = log_input(
            "New due date and time (YYYY-MM-DD HH:MM 24h; or YYYY-MM-DD for 23:59; blank = keep): "
        ).strip()
        if not s:
            return current_iso
        try:
            if " " in s:
                dt = datetime.strptime(s, "%Y-%m-%d %H:%M")
            else:
                dt = datetime.strptime(s + " 23:59", "%Y-%m-%d %H:%M")
            return dt.isoformat(timespec="seconds")
        except ValueError:
            log("  (invalid format — example: 2024-10-15 23:59)", "warning")


def _prompt_float_keep(label: str, current: float, minimum: float | None = None) -> float:
    """Float prompt where blank input returns the current value."""
    while True:
        s = log_input(f"{label} (blank = keep): ").strip()
        if not s:
            return current
        try:
            n = float(s)
        except ValueError:
            log("  (must be a number, or blank)", "warning")
            continue
        if minimum is not None and n < minimum:
            log(f"  (must be >= {minimum})", "warning")
            continue
        return n


def _prompt_points_earned_keep(current: float | None) -> float | None:
    """Points-earned prompt: blank keeps current, '-' clears (sets ungraded)."""
    while True:
        s = log_input("New points earned (blank = keep, '-' = clear/ungraded): ").strip()
        if not s:
            return current
        if s == "-":
            return None
        try:
            n = float(s)
        except ValueError:
            log("  (must be a number, blank, or '-')", "warning")
            continue
        if n < 0:
            log("  (must be >= 0)", "warning")
            continue
        return n


def _prompt_due_datetime() -> datetime:
    """Accept 'YYYY-MM-DD HH:MM' (24h) or 'YYYY-MM-DD' (defaults to 23:59)."""
    while True:
        s = log_input(
            "Due date and time (YYYY-MM-DD HH:MM 24h; or YYYY-MM-DD for 23:59 end-of-day): "
        ).strip()
        if not s:
            log("  (required)", "warning")
            continue
        try:
            if " " in s:
                return datetime.strptime(s, "%Y-%m-%d %H:%M")
            return datetime.strptime(s + " 23:59", "%Y-%m-%d %H:%M")
        except ValueError:
            log("  (invalid format — example: 2024-10-15 23:59)", "warning")



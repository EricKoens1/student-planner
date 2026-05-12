"""Replace-lowest rule management (per ADR-041).

Optional "drop in" overlay on top of the existing grading modes. A class can
have a single rule that says: "the score from assignment X replaces the
lowest score in [target Y]." The rule is conditional — it only fires when
the source actually beats the target — so it can never hurt a grade.

For weighted modes, the target is a category (rule finds the lowest
graded, non-bonus assignment in that category). For raw_points, the target
is a specific assignment.

The math integration lives in `grades._lookup_replace_lowest_swap`. This
module is the management surface: prompts to set / clear the rule, plus
the validation guards that refuse invalid setups.
"""
from __future__ import annotations

import sqlite3

from color_logger import log, log_input

from student_planner._prompt import prompt_pick, prompt_yes_no
from student_planner.classes import _CLASS_DISPLAY_JOIN, format_class_code
from student_planner.models import GradingMode


def manage_replace_lowest_flow(conn: sqlite3.Connection) -> None:
    """Top-level flow: pick a class, then set or clear its rule.

    Per ADR-041 the rule is "drop in" — relevant when the user is mid- or
    late-semester and an instructor hands out a special grading exception.
    Refusal cases enforced here:
      - Class must have at least one assignment (to be the source).
      - Source must not be a bonus row.
      - For weighted modes: source's category must not equal the target
        category (would create a recursive replacement).
      - For raw_points: source must not equal the target assignment.
    """
    log("Entering manage_replace_lowest_flow", "tracking")
    print()
    log("--- Manage Replace-Lowest Rule ---", "ui")

    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.grading_mode, c.status,
               s.abbreviation,
               subj.code AS subject_code, cc.course_number,
               c.replace_lowest_source_assignment_id AS src,
               c.replace_lowest_target_category_id AS tgt_cat,
               c.replace_lowest_target_assignment_id AS tgt_asn
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.status = 'in_progress'
        ORDER BY s.abbreviation, subj.code, cc.course_number, c.name
        """,
    ).fetchall()
    if not rows:
        log("(No current classes.)", "info")
        return

    options: list[tuple[object, str]] = []
    for r in rows:
        code = format_class_code(r["subject_code"], r["course_number"])
        marker = "  [rule set]" if r["src"] is not None else ""
        options.append(
            (r["id"], f"[{r['abbreviation']}/{code}] {r['name']}{marker}")
        )
    options.append((None, "Cancel"))
    class_id = prompt_pick("Pick class", options)
    if class_id is None:
        return

    cls = next(r for r in rows if r["id"] == class_id)
    if cls["src"] is None:
        _set_rule_flow(conn, class_id, cls["grading_mode"])
    else:
        _existing_rule_flow(conn, class_id, cls)


def _existing_rule_flow(
    conn: sqlite3.Connection, class_id: int, cls: sqlite3.Row
) -> None:
    """The class already has a rule. Show it, offer to clear or replace."""
    print()
    log("This class already has a replace-lowest rule:", "info")
    log(f"  {describe_rule(conn, class_id)}", "ui")
    print()
    choice = prompt_pick(
        "What would you like to do?",
        [
            ("clear", "Clear the rule"),
            ("replace", "Replace the rule (clear + set new)"),
            ("cancel", "Cancel"),
        ],
    )
    if choice == "cancel":
        return
    if choice == "clear":
        _clear_rule(conn, class_id)
        log("Replace-lowest rule cleared.", "info")
        return
    # replace
    _clear_rule(conn, class_id)
    _set_rule_flow(conn, class_id, cls["grading_mode"])


def _set_rule_flow(
    conn: sqlite3.Connection, class_id: int, grading_mode: str
) -> None:
    """Prompt the user through setting a new rule on the class.

    Source first (any non-bonus assignment on the class), then target
    based on mode. Validation refusals all surface here with friendly
    messages — schema CHECK is the safety net, not the UX.
    """
    # Pick source assignment.
    candidates = conn.execute(
        """
        SELECT id, name, category_id, is_bonus
        FROM assignments
        WHERE class_id = ?
        ORDER BY id
        """,
        (class_id,),
    ).fetchall()
    if not candidates:
        log(
            "(This class has no assignments yet — add the source assignment "
            "first, then come back to set the rule.)",
            "warning",
        )
        return
    non_bonus = [a for a in candidates if not a["is_bonus"]]
    if not non_bonus:
        log(
            "(This class has assignments but they're all bonuses — a bonus "
            "row can't be the source of a replace-lowest rule.)",
            "warning",
        )
        return
    options: list[tuple[object, str]] = [
        (a["id"], a["name"]) for a in non_bonus
    ]
    options.append((None, "Cancel"))
    src_id = prompt_pick("Pick the SOURCE assignment (the one that replaces)", options)
    if src_id is None:
        return
    src_row = next(a for a in non_bonus if a["id"] == src_id)

    # Pick target shape based on mode.
    if grading_mode == GradingMode.RAW_POINTS.value:
        tgt_cat_id, tgt_asn_id = _pick_raw_points_target(conn, class_id, src_id)
    else:
        tgt_cat_id, tgt_asn_id = _pick_weighted_target(conn, class_id, src_row)
    if tgt_cat_id is None and tgt_asn_id is None:
        return  # user cancelled

    with conn:
        conn.execute(
            """
            UPDATE classes
            SET replace_lowest_source_assignment_id = ?,
                replace_lowest_target_category_id = ?,
                replace_lowest_target_assignment_id = ?
            WHERE id = ?
            """,
            (src_id, tgt_cat_id, tgt_asn_id, class_id),
        )
    print()
    log("Replace-lowest rule saved.", "info")
    log(f"  {describe_rule(conn, class_id)}", "ui")


def _pick_raw_points_target(
    conn: sqlite3.Connection, class_id: int, src_id: int
) -> tuple[int | None, int | None]:
    """For raw_points: pick the specific target assignment. Source can't
    equal target. Returns `(None, asn_id)` on success, `(None, None)` on
    cancel."""
    candidates = conn.execute(
        """
        SELECT id, name, is_bonus
        FROM assignments
        WHERE class_id = ? AND id != ? AND is_bonus = 0
        ORDER BY id
        """,
        (class_id, src_id),
    ).fetchall()
    if not candidates:
        log(
            "(No eligible target assignments — need at least one other "
            "non-bonus assignment to replace.)",
            "warning",
        )
        return (None, None)
    options: list[tuple[object, str]] = [
        (a["id"], a["name"]) for a in candidates
    ]
    options.append((None, "Cancel"))
    asn_id = prompt_pick(
        "Pick the TARGET assignment (the one whose lowest will be replaced)",
        options,
    )
    if asn_id is None:
        return (None, None)
    return (None, asn_id)


def _pick_weighted_target(
    conn: sqlite3.Connection, class_id: int, src_row: sqlite3.Row
) -> tuple[int | None, int | None]:
    """For weighted modes: pick the target category. Source must not be a
    member of the target category (would replace itself or create a
    recursive situation). Returns `(cat_id, None)` on success, `(None,
    None)` on cancel."""
    cats = conn.execute(
        """
        SELECT id, name FROM categories
        WHERE class_id = ?
        ORDER BY id
        """,
        (class_id,),
    ).fetchall()
    if not cats:
        log(
            "(This class has no categories yet — define categories first "
            "via My Classes > Manage Categories.)",
            "warning",
        )
        return (None, None)
    eligible = [c for c in cats if c["id"] != src_row["category_id"]]
    if not eligible:
        log(
            "(No eligible target categories — the source assignment is in "
            "the only category, and a category can't target itself.)",
            "warning",
        )
        return (None, None)
    options: list[tuple[object, str]] = [
        (c["id"], c["name"]) for c in eligible
    ]
    options.append((None, "Cancel"))
    cat_id = prompt_pick(
        "Pick the TARGET category (lowest non-bonus assignment in this category will be replaced)",
        options,
    )
    if cat_id is None:
        return (None, None)
    return (cat_id, None)


def _clear_rule(conn: sqlite3.Connection, class_id: int) -> None:
    with conn:
        conn.execute(
            """
            UPDATE classes
            SET replace_lowest_source_assignment_id = NULL,
                replace_lowest_target_category_id = NULL,
                replace_lowest_target_assignment_id = NULL
            WHERE id = ?
            """,
            (class_id,),
        )


def describe_rule(conn: sqlite3.Connection, class_id: int) -> str:
    """Render a human-readable description of the class's rule, or empty
    string if no rule is set. Used by the management flow and by display
    surfaces (running grade annotations, class detail view)."""
    row = conn.execute(
        """
        SELECT replace_lowest_source_assignment_id AS src,
               replace_lowest_target_category_id AS tgt_cat,
               replace_lowest_target_assignment_id AS tgt_asn
        FROM classes
        WHERE id = ?
        """,
        (class_id,),
    ).fetchone()
    if row is None or row["src"] is None:
        return ""
    src_name = conn.execute(
        "SELECT name FROM assignments WHERE id = ?", (row["src"],)
    ).fetchone()
    src_label = src_name["name"] if src_name else "(deleted)"
    if row["tgt_cat"] is not None:
        tgt = conn.execute(
            "SELECT name FROM categories WHERE id = ?", (row["tgt_cat"],)
        ).fetchone()
        tgt_label = f"lowest in category {tgt['name']!r}" if tgt else "(deleted category)"
    else:
        tgt = conn.execute(
            "SELECT name FROM assignments WHERE id = ?", (row["tgt_asn"],)
        ).fetchone()
        tgt_label = f"assignment {tgt['name']!r}" if tgt else "(deleted assignment)"
    return f"Replace-lowest: {src_label!r} replaces {tgt_label} (when source > target)"


def render_running_grade_annotation(
    conn: sqlite3.Connection, class_id: int
) -> str:
    """Suffix to append to running-grade displays. Returns empty string when
    no rule is set, "(replace-lowest set, not yet applied)" when set but
    inert, or "(replace-lowest applied: SRC → TGT)" when active."""
    from student_planner.grades import _lookup_replace_lowest_swap

    desc = describe_rule(conn, class_id)
    if not desc:
        return ""
    swap = _lookup_replace_lowest_swap(conn, class_id)
    if swap is None:
        return "  (replace-lowest set, not yet applied)"
    src_row = conn.execute(
        """
        SELECT a.name FROM assignments a
        JOIN classes c ON c.replace_lowest_source_assignment_id = a.id
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    tgt_row = conn.execute(
        "SELECT name FROM assignments WHERE id = ?",
        (swap["target_assignment_id"],),
    ).fetchone()
    src_label = src_row["name"] if src_row else "?"
    tgt_label = tgt_row["name"] if tgt_row else "?"
    return f"  (replace-lowest applied: {tgt_label} ← {src_label})"

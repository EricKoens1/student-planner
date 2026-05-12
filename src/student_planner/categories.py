"""Per-class category CRUD.

Categories are only meaningful for classes whose `grading_mode` is one of the
weighted variants. Each category has a name and a `weight_percent` indicating
its share of the class grade. Total weights ideally sum to 100, but we soft-
warn rather than enforce — some syllabi include extra credit categories that
push the total slightly over.
"""
from __future__ import annotations

import sqlite3

from color_logger import log

from student_planner._prompt import (
    prompt_float,
    prompt_optional,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)


def manage_categories_flow(conn: sqlite3.Connection, class_id: int) -> None:
    """List/add/edit/delete loop for one class's categories."""
    log("Entering manage_categories_flow", "tracking")
    while True:
        print()
        log("--- Manage Categories ---", "ui")
        _show_categories(conn, class_id)
        log("  1. Add category", "menu")
        log("  2. Edit category", "menu")
        log("  3. Delete category", "menu")
        log("  0. Back", "menu")
        choice = input("Choose: ").strip()
        match choice:
            case "1":
                _add_category(conn, class_id)
            case "2":
                _edit_category(conn, class_id)
            case "3":
                _delete_category(conn, class_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def define_categories_inline(conn: sqlite3.Connection, class_id: int) -> None:
    """Loop right after class creation to seed categories. Blank name = done.

    Used by `add_class_flow` when the user picks a weighted grading mode so
    they don't have to round-trip through the menu just to set up the category
    structure they likely already have on their syllabus.
    """
    log("Entering define_categories_inline", "tracking")
    print()
    log("Define categories for this class.", "info")
    log("Each needs a name and a weight (% of class grade).", "info")
    log("Press Enter on the name prompt when done — you can add more later.", "info")
    while True:
        print()
        name = prompt_optional("Category name (blank when done)")
        if name is None:
            break
        weight = prompt_float("Weight (%)", minimum=0.0)
        if not _try_insert_category(conn, class_id, name, weight):
            continue
        log(f"Added '{name}' ({weight}%)", "success")
    _report_total(conn, class_id)


def pick_category(conn: sqlite3.Connection, class_id: int) -> int | None:
    """Prompt user to pick a category for an assignment in a weighted class.

    Returns the category id, or None if the class has no categories defined
    yet (caller is expected to warn the user and proceed with category_id=NULL).
    """
    rows = conn.execute(
        """
        SELECT id, name, weight_percent
        FROM categories WHERE class_id = ?
        ORDER BY name
        """,
        (class_id,),
    ).fetchall()
    if not rows:
        log(
            "(This class has no categories defined yet — add them via "
            "My Classes > Manage Categories. Continuing without a category; "
            "this assignment won't count toward the weighted grade until you "
            "edit it to assign one.)",
            "warning",
        )
        return None
    return prompt_pick(  # type: ignore[return-value]
        "Category",
        [(r["id"], f"{r['name']} ({r['weight_percent']}%)") for r in rows],
    )


# --- internals ---------------------------------------------------------------

def _show_categories(conn: sqlite3.Connection, class_id: int) -> None:
    rows = conn.execute(
        """
        SELECT name, weight_percent
        FROM categories WHERE class_id = ?
        ORDER BY name
        """,
        (class_id,),
    ).fetchall()
    if not rows:
        log("(No categories defined yet.)", "info")
        return
    for r in rows:
        log(f"  - {r['name']}: {r['weight_percent']}%", "ui")
    total = sum(r["weight_percent"] for r in rows)
    suffix = "" if total == 100 else "  (warning: doesn't sum to 100)"
    log(f"  Total: {total}%{suffix}", "ui" if total == 100 else "warning")


def _add_category(conn: sqlite3.Connection, class_id: int) -> None:
    name = prompt_required("Name")
    weight = prompt_float("Weight (%)", minimum=0.0)
    if _try_insert_category(conn, class_id, name, weight):
        log(f"Added '{name}' ({weight}%)", "success")


def _edit_category(conn: sqlite3.Connection, class_id: int) -> None:
    rows = _fetch_categories(conn, class_id)
    if not rows:
        log("(No categories to edit.)", "info")
        return
    cat_id = prompt_pick(
        "Category to edit",
        [(r["id"], f"{r['name']} ({r['weight_percent']}%)") for r in rows],
    )
    current = next(r for r in rows if r["id"] == cat_id)
    log(f"  Current name:   {current['name']}", "ui")
    new_name = input("New name (blank = keep): ").strip() or current["name"]
    log(f"  Current weight: {current['weight_percent']}%", "ui")
    weight_input = input("New weight % (blank = keep): ").strip()
    new_weight = float(weight_input) if weight_input else current["weight_percent"]
    try:
        with conn:
            conn.execute(
                "UPDATE categories SET name = ?, weight_percent = ? WHERE id = ?",
                (new_name, new_weight, cat_id),
            )
    except sqlite3.IntegrityError:
        log(f"A category named '{new_name}' already exists for this class.", "warning")
        return
    log(f"UPDATE categories id={cat_id}: name={new_name!r}, weight={new_weight}", "debug")
    log(f"Updated.", "success")


def _delete_category(conn: sqlite3.Connection, class_id: int) -> None:
    rows = _fetch_categories(conn, class_id)
    if not rows:
        log("(No categories to delete.)", "info")
        return
    cat_id = prompt_pick(
        "Category to delete",
        [(r["id"], f"{r['name']} ({r['weight_percent']}%)") for r in rows],
    )
    picked = next(r for r in rows if r["id"] == cat_id)
    n_assignments = conn.execute(
        "SELECT COUNT(*) FROM assignments WHERE category_id = ?", (cat_id,)
    ).fetchone()[0]
    if n_assignments:
        log(
            f"Note: {n_assignments} assignment(s) currently reference this "
            "category. Their `category_id` will be set to NULL on delete; "
            "the assignments themselves stay.",
            "warning",
        )
    if not prompt_yes_no(f"Delete '{picked['name']}'?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
    log(f"DELETE categories id={cat_id}", "debug")
    log(f"Deleted '{picked['name']}'.", "success")


def _try_insert_category(
    conn: sqlite3.Connection, class_id: int, name: str, weight: float
) -> bool:
    """INSERT a category. Returns True on success, False if a duplicate name."""
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, ?, ?)",
                (class_id, name, weight),
            )
        log(
            f"INSERT categories id={cur.lastrowid}: class_id={class_id}, "
            f"name={name!r}, weight={weight}",
            "debug",
        )
        return True
    except sqlite3.IntegrityError:
        log(f"A category named '{name}' already exists for this class.", "warning")
        return False


def _fetch_categories(conn: sqlite3.Connection, class_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, name, weight_percent
        FROM categories WHERE class_id = ?
        ORDER BY name
        """,
        (class_id,),
    ).fetchall()


def _report_total(conn: sqlite3.Connection, class_id: int) -> None:
    total = conn.execute(
        "SELECT COALESCE(SUM(weight_percent), 0) AS t FROM categories WHERE class_id = ?",
        (class_id,),
    ).fetchone()["t"]
    print()
    if total == 100:
        log(f"Done. Total weight: 100%", "success")
    elif total == 0:
        log("Done. No categories defined — you can add them later.", "info")
    else:
        log(f"Done. Total weight: {total}% (doesn't sum to 100)", "warning")

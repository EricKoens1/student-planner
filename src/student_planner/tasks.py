"""Tasks: ungraded items with due dates that don't count toward any grade.

Per ADR-023, tasks live in their own table with a nullable `class_id` — they
can be tied to a class (e.g., "watch lecture 3 video") OR standalone (e.g.,
"submit FAFSA").

Per ADR-028 (supersedes the enum-sharing piece of ADR-023), tasks use their
own narrower 3-state lifecycle (`Not Started | In Progress | Done`) — the
assignment-vocabulary states `Drafted` and `Submitted` don't fit a todo's
shape. `TaskStatus` lives in `models.py` alongside `AssignmentStatus`.

Same datetime parsing behavior as assignments (`YYYY-MM-DD HH:MM` 24h, or
bare `YYYY-MM-DD` defaulting to 23:59 end-of-day).
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from color_logger import log, log_input

from student_planner._dates import fmt as _fmt, now_iso, overdue_marker
from student_planner._prompt import (
    prompt_optional,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)
from student_planner.classes import format_class_code, pick_class
from student_planner.models import TaskStatus

GENERAL_LABEL = "(general — no class)"


# --- public flows ------------------------------------------------------------

def add_task_flow(conn: sqlite3.Connection) -> None:
    log("Entering add_task_flow", "tracking")
    print()
    log("--- Add Task ---", "ui")

    class_id = _pick_class_or_general(conn)
    name = prompt_required("Task name")
    due_date = _prompt_due_datetime()
    status = prompt_pick(
        "Status",
        [(s.value, s.value) for s in TaskStatus],
    )
    notes = prompt_optional("Notes")

    with conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (class_id, name, status, due_date, notes)
            VALUES (?, ?, ?, ?, ?)
            """,
            (class_id, name, status, due_date.isoformat(timespec="seconds"), notes),
        )
    log(
        f"INSERT tasks id={cur.lastrowid}: class_id={class_id}, "
        f"status={status}, due={due_date.isoformat(timespec='seconds')}",
        "debug",
    )
    print()
    log(f"Added task '{name}' (id={cur.lastrowid}).", "success")


def upcoming_tasks_view(conn: sqlite3.Connection) -> None:
    """All in-flight tasks ordered by due date, with overdue flagged.

    Per ADR-026, `Submitted` is excluded for symmetry with the assignment
    side — even though tasks rarely get marked Submitted in practice, the
    semantics are the same: out of your hands → not nagging you here.
    """
    log("Entering upcoming_tasks_view", "tracking")
    now = now_iso()
    rows = conn.execute(
        """
        SELECT t.name, t.due_date, t.status, t.class_id,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM tasks t
        LEFT JOIN classes c ON t.class_id = c.id
        LEFT JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE t.status NOT IN ('Done', 'Submitted')
        ORDER BY t.due_date ASC
        """
    ).fetchall()
    log(f"Fetched {len(rows)} upcoming task(s)", "debug")
    print()
    log("--- Upcoming Tasks ---", "ui")
    if not rows:
        log("(Nothing outstanding.)", "info")
        return
    for r in rows:
        marker = overdue_marker(r["due_date"], now)
        ctx = (
            f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}]"
            if r["class_id"] is not None
            else "[general]"
        )
        log(
            f"  {ctx} {r['name']}  due {_fmt(r['due_date'])}  "
            f"({r['status']}){marker}",
            "ui",
        )


def view_all_tasks(conn: sqlite3.Connection) -> None:
    """Every task ever, grouped by status, ordered by due date within each group.

    Counterpart to upcoming_tasks_view (which hides Done). Useful for "what
    FAFSA-related stuff have I done?" or auditing the full backlog.
    """
    log("Entering view_all_tasks", "tracking")
    now = now_iso()
    rows = conn.execute(
        """
        SELECT t.name, t.due_date, t.status, t.class_id, t.notes,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM tasks t
        LEFT JOIN classes c ON t.class_id = c.id
        LEFT JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        ORDER BY t.due_date ASC
        """
    ).fetchall()
    log(f"Fetched {len(rows)} total task(s)", "debug")
    print()
    log("--- All Tasks ---", "ui")
    if not rows:
        log("(No tasks yet.)", "info")
        return

    # Group by status, in canonical order. Per ADR-028 the task enum is 3 states.
    order = ["Not Started", "In Progress", "Done"]
    by_status: dict[str, list[sqlite3.Row]] = {s: [] for s in order}
    for r in rows:
        by_status.setdefault(r["status"], []).append(r)

    for status in order:
        items = by_status.get(status, [])
        if not items:
            continue
        print()
        log(f"  {status} ({len(items)}):", "ui")
        for r in items:
            # Done tasks never get the overdue marker even when their
            # due_date is in the past — completion supersedes nag.
            marker = (
                overdue_marker(r["due_date"], now) if r["status"] != "Done" else ""
            )
            ctx = (
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}]"
                if r["class_id"] is not None
                else "[general]"
            )
            log(
                f"    {ctx} {r['name']}  due {_fmt(r['due_date'])}{marker}",
                "ui",
            )
            if r["notes"]:
                log(f"        Notes: {r['notes']}", "ui")


def mark_task_status_flow(conn: sqlite3.Connection) -> None:
    log("Entering mark_task_status_flow", "tracking")
    print()
    log("--- Mark Task Status ---", "ui")
    rows = _fetch_open_tasks(conn)
    if not rows:
        log("(No outstanding tasks.)", "info")
        return
    task_id = _pick_task(rows, label="Task")
    new_status = prompt_pick(
        "New status",
        [(s.value, s.value) for s in TaskStatus],
    )
    with conn:
        conn.execute(
            "UPDATE tasks SET status = ? WHERE id = ?", (new_status, task_id)
        )
    log(f"UPDATE tasks id={task_id}: status={new_status}", "debug")
    log(f"Status updated to '{new_status}'.", "success")


def edit_task_flow(conn: sqlite3.Connection) -> None:
    """Edit any field of an existing task. Blank = keep, '-' = clear (notes only)."""
    log("Entering edit_task_flow", "tracking")
    print()
    log("--- Edit Task ---", "ui")
    rows = _fetch_all_tasks(conn)
    if not rows:
        log("(No tasks yet.)", "info")
        return
    task_id = _pick_task(rows, label="Task")
    current = conn.execute(
        "SELECT class_id, name, status, due_date, notes FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()

    print()
    log("Press Enter to keep the current value for any field.", "info")

    log(f"  Current name:    {current['name']}", "ui")
    new_name = log_input("New name: ").strip() or current["name"]

    log(f"  Current due date: {_fmt(current['due_date'])}", "ui")
    new_due_iso = _prompt_due_datetime_optional(current["due_date"])

    cur_class = (
        f"class_id={current['class_id']}"
        if current["class_id"] is not None
        else "(general)"
    )
    log(f"  Current class:   {cur_class}", "ui")
    if prompt_yes_no("Reassign class?", default=False):
        new_class_id = _pick_class_or_general(conn)
    else:
        new_class_id = current["class_id"]

    log(f"  Current status:  {current['status']}", "ui")
    if prompt_yes_no("Change status?", default=False):
        new_status = prompt_pick(
            "New status",
            [(s.value, s.value) for s in TaskStatus],
        )
    else:
        new_status = current["status"]

    notes_display = current["notes"] if current["notes"] else "(none)"
    log(f"  Current notes:   {notes_display}", "ui")
    notes_input = log_input("New notes (blank = keep, '-' = clear): ").strip()
    if notes_input == "":
        new_notes = current["notes"]
    elif notes_input == "-":
        new_notes = None
    else:
        new_notes = notes_input

    with conn:
        conn.execute(
            """
            UPDATE tasks
            SET name = ?, due_date = ?, class_id = ?, status = ?, notes = ?
            WHERE id = ?
            """,
            (new_name, new_due_iso, new_class_id, new_status, new_notes, task_id),
        )
    log(
        f"UPDATE tasks id={task_id}: name={new_name!r}, due={new_due_iso}, "
        f"class_id={new_class_id}, status={new_status}",
        "debug",
    )
    print()
    log("Task updated.", "success")


def delete_task_flow(conn: sqlite3.Connection) -> None:
    log("Entering delete_task_flow", "tracking")
    print()
    log("--- Delete Task ---", "ui")
    rows = _fetch_all_tasks(conn)
    if not rows:
        log("(No tasks yet.)", "info")
        return
    task_id = _pick_task(rows, label="Task to delete")
    picked = next(r for r in rows if r["id"] == task_id)
    log(f"Selected: {picked['name']}", "ui")
    if not prompt_yes_no("Permanently delete this task?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
    log(f"DELETE tasks id={task_id}", "debug")
    log(f"Deleted '{picked['name']}'.", "success")


# --- internals ---------------------------------------------------------------

def _pick_class_or_general(conn: sqlite3.Connection) -> int | None:
    """Prompt for a class with an extra '(general)' option that returns None."""
    rows = conn.execute(
        """
        SELECT c.id, c.name, s.abbreviation,
               subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE c.status = 'in_progress'
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """
    ).fetchall()
    options: list[tuple[object, str]] = [
        (r["id"], f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}")
        for r in rows
    ]
    options.append((None, GENERAL_LABEL))
    return prompt_pick("Class", options)  # type: ignore[return-value]


def _fetch_open_tasks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT t.id, t.name, t.status, t.due_date, t.class_id,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM tasks t
        LEFT JOIN classes c ON t.class_id = c.id
        LEFT JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE t.status != 'Done'
        ORDER BY t.due_date ASC
        """
    ).fetchall()


def _fetch_all_tasks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT t.id, t.name, t.status, t.due_date, t.class_id,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM tasks t
        LEFT JOIN classes c ON t.class_id = c.id
        LEFT JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        ORDER BY t.due_date ASC
        """
    ).fetchall()


def _pick_task(rows: list[sqlite3.Row], label: str) -> int:
    return prompt_pick(  # type: ignore[return-value]
        label,
        [
            (
                r["id"],
                f"{_class_ctx(r)} {r['name']}  due {_fmt(r['due_date'])}  ({r['status']})",
            )
            for r in rows
        ],
    )


def _class_ctx(row: sqlite3.Row) -> str:
    if row["class_id"] is None:
        return "[general]"
    return f"[{row['abbreviation']}/{format_class_code(row['subject_code'], row['course_number'])}]"


def _prompt_due_datetime() -> datetime:
    """Same parsing as assignments._prompt_due_datetime."""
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


def _prompt_due_datetime_optional(current_iso: str) -> str:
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



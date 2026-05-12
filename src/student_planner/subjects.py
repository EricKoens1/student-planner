"""Per-school subject (department-prefix) CRUD.

Subjects are the prefix portion of a course code: "CSC" in "CSC 260", "MATH"
in "MATH 120". Each subject belongs to a single school and has a code (the
short form like "CSC") and a human-readable name (like "Computer Science").

Per ADR-030: subjects live in their own table rather than as free-text
columns on `course_catalog` so we get (a) typo-prevention via the school+code
unique constraint, (b) the human-readable subject name available for views,
and (c) clean "list every CSC course" queries via JOIN.

Data flow: subjects must exist before a course in that subject can be added.
The catalog's add-course flow auto-prompts for inline subject creation when
it sees an unknown code, so the user rarely has to think about subjects as a
separate concept.
"""
from __future__ import annotations

import sqlite3

from color_logger import log, log_input

from student_planner._prompt import (
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)


def manage_subjects_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """List/add/edit/delete loop for one school's subjects."""
    log("Entering manage_subjects_flow", "tracking")
    while True:
        print()
        log("--- Manage Subjects ---", "ui")
        _show_subjects(conn, school_id)
        log("  1. Add subject", "menu")
        log("  2. Edit subject", "menu")
        log("  3. Delete subject", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                _add_subject(conn, school_id)
            case "2":
                _edit_subject(conn, school_id)
            case "3":
                _delete_subject(conn, school_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def get_or_create_subject(
    conn: sqlite3.Connection, school_id: int, code: str
) -> int | None:
    """Return the subject_id for `code` at `school_id`, creating it inline if absent.

    Used by the catalog's add-course flow: when the user types a subject code
    that doesn't exist yet, we ask for the human-readable name and create the
    subject right there. Returns None only if the user declines to create the
    missing subject (caller should treat as "abort").
    """
    row = conn.execute(
        "SELECT id FROM subjects WHERE school_id = ? AND code = ?",
        (school_id, code),
    ).fetchone()
    if row is not None:
        return row["id"]
    log(f"'{code}' isn't a known subject for this school yet.", "info")
    if not prompt_yes_no(f"Add '{code}' as a new subject?", default=True):
        return None
    name = prompt_required(f"Full name for '{code}' (e.g., 'Computer Science')")
    return _insert_subject(conn, school_id, code, name)


def pick_subject(conn: sqlite3.Connection, school_id: int) -> int | None:
    """Prompt the user to pick a subject for this school. Returns subject_id
    or None if there are no subjects yet (caller should bail)."""
    rows = _fetch_subjects(conn, school_id)
    if not rows:
        log("(No subjects defined for this school yet.)", "info")
        return None
    return prompt_pick(  # type: ignore[return-value]
        "Subject",
        [(r["id"], f"{r['code']} — {r['name']}") for r in rows],
    )


# --- internals ---------------------------------------------------------------

def _show_subjects(conn: sqlite3.Connection, school_id: int) -> None:
    rows = _fetch_subjects(conn, school_id)
    if not rows:
        log("(No subjects defined yet.)", "info")
        return
    for r in rows:
        n_courses = conn.execute(
            "SELECT COUNT(*) AS n FROM course_catalog WHERE subject_id = ?",
            (r["id"],),
        ).fetchone()["n"]
        log(f"  - {r['code']} — {r['name']} ({n_courses} courses)", "ui")


def _add_subject(conn: sqlite3.Connection, school_id: int) -> None:
    code = prompt_required("Subject code (e.g., 'CSC')")
    name = prompt_required("Subject name (e.g., 'Computer Science')")
    if _insert_subject(conn, school_id, code, name) is not None:
        log(f"Added '{code} — {name}'.", "success")


def _edit_subject(conn: sqlite3.Connection, school_id: int) -> None:
    rows = _fetch_subjects(conn, school_id)
    if not rows:
        log("(No subjects to edit.)", "info")
        return
    subject_id = prompt_pick(
        "Subject to edit",
        [(r["id"], f"{r['code']} — {r['name']}") for r in rows],
    )
    current = next(r for r in rows if r["id"] == subject_id)
    log(f"  Current code: {current['code']}", "ui")
    new_code = log_input("New code (blank = keep): ").strip() or current["code"]
    log(f"  Current name: {current['name']}", "ui")
    new_name = log_input("New name (blank = keep): ").strip() or current["name"]
    try:
        with conn:
            conn.execute(
                "UPDATE subjects SET code = ?, name = ? WHERE id = ?",
                (new_code, new_name, subject_id),
            )
    except sqlite3.IntegrityError:
        log(f"A subject with code '{new_code}' already exists for this school.", "warning")
        return
    log(
        f"UPDATE subjects id={subject_id}: code={new_code!r}, name={new_name!r}",
        "debug",
    )
    log("Updated.", "success")


def _delete_subject(conn: sqlite3.Connection, school_id: int) -> None:
    rows = _fetch_subjects(conn, school_id)
    if not rows:
        log("(No subjects to delete.)", "info")
        return
    subject_id = prompt_pick(
        "Subject to delete",
        [(r["id"], f"{r['code']} — {r['name']}") for r in rows],
    )
    picked = next(r for r in rows if r["id"] == subject_id)
    n_courses = conn.execute(
        "SELECT COUNT(*) AS n FROM course_catalog WHERE subject_id = ?",
        (subject_id,),
    ).fetchone()["n"]
    if n_courses:
        log(
            f"Cannot delete '{picked['code']}' — it has {n_courses} course(s) "
            "in the catalog. Delete those courses first if you really want to "
            "remove this subject.",
            "warning",
        )
        return
    if not prompt_yes_no(f"Delete '{picked['code']} — {picked['name']}'?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM subjects WHERE id = ?", (subject_id,))
    log(f"DELETE subjects id={subject_id}", "debug")
    log(f"Deleted '{picked['code']}'.", "success")


def _insert_subject(
    conn: sqlite3.Connection, school_id: int, code: str, name: str
) -> int | None:
    """INSERT and return id, or None on duplicate."""
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO subjects (school_id, code, name) VALUES (?, ?, ?)",
                (school_id, code, name),
            )
    except sqlite3.IntegrityError:
        log(f"A subject with code '{code}' already exists for this school.", "warning")
        return None
    log(
        f"INSERT subjects id={cur.lastrowid}: school_id={school_id}, "
        f"code={code!r}, name={name!r}",
        "debug",
    )
    return cur.lastrowid


def _fetch_subjects(conn: sqlite3.Connection, school_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, code, name
        FROM subjects
        WHERE school_id = ?
        ORDER BY code
        """,
        (school_id,),
    ).fetchall()

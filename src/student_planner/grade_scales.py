"""Grade-scale CRUD: add / edit / delete / list.

A grade scale is a named collection of (letter, gpa_points) entries. Schools
reference a scale via `schools.grade_scale_id`; classes resolve their letter
final-grade through the school's scale at GPA-calculation time. The default
seeded scale is `Straight Letters (A-F, 4.0)` (A=4.0, B=3.0, …, F=0.0).

Edits to a scale or its entries affect every school using it. Add-entry is
purely additive (other schools see the new letter as available but their
existing classes' final_grade letters don't change). Edit-entry's points
DOES affect any class graded with that letter under that scale — the flow
warns the user when the scale is in use.

Delete-scale is FK-protected: schools' grade_scale_id has no CASCADE/SET NULL,
so SQLite will refuse the DELETE if any school still references the scale.
This module pre-checks and shows a friendly explanation rather than letting
the IntegrityError bubble up.
"""
from __future__ import annotations

import sqlite3

from color_logger import log, log_input

from student_planner._prompt import (
    prompt_float,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)


def manage_grade_scales_menu(conn: sqlite3.Connection) -> None:
    """Top-level submenu for grade-scale CRUD."""
    log("Entering manage_grade_scales_menu", "tracking")
    while True:
        print()
        log("--- Manage Grade Scales ---", "ui")
        log("  1. List Scales", "menu")
        log("  2. Add Scale", "menu")
        log("  3. Edit Scale", "menu")
        log("  4. Delete Scale", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                list_grade_scales(conn)
            case "2":
                add_grade_scale_flow(conn)
            case "3":
                edit_grade_scale_flow(conn)
            case "4":
                delete_grade_scale_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def list_grade_scales(conn: sqlite3.Connection) -> None:
    log("Entering list_grade_scales", "tracking")
    scales = conn.execute(
        "SELECT id, name FROM grade_scales ORDER BY name"
    ).fetchall()
    print()
    if not scales:
        log("(No grade scales — should never happen; db.initialize seeds one.)", "warning")
        return
    for s in scales:
        in_use = conn.execute(
            "SELECT COUNT(*) FROM schools WHERE grade_scale_id = ?", (s["id"],)
        ).fetchone()[0]
        log(f"{s['name']}  (used by {in_use} school(s))", "ui")
        for e in _fetch_entries(conn, s["id"]):
            log(f"  {e['letter']:>3} → {_format_points(e['gpa_points'])}", "ui")
        print()


def _format_points(points: float | None) -> str:
    """Render GPA points for display. NULL = non-GPA code (per ADR-043)."""
    return "— (non-GPA)" if points is None else str(points)


def add_grade_scale_flow(conn: sqlite3.Connection) -> None:
    log("Entering add_grade_scale_flow", "tracking")
    print()
    log("--- Add Grade Scale ---", "ui")
    name = prompt_required("Scale name (e.g. 'A-F with +/- (4.0)')")

    # Try the scale row first; bail early on duplicate name before any entry prompts.
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO grade_scales (name) VALUES (?)", (name,)
            )
        scale_id = cur.lastrowid
    except sqlite3.IntegrityError:
        log(f"A scale named '{name}' already exists.", "warning")
        return
    log(f"INSERT grade_scales id={scale_id}: name={name!r}", "debug")

    # Per ADR-043: seed non-GPA codes (CR / P / I / W / AU / NC) into every
    # new scale so all schools have them automatically.
    from student_planner.db import _NON_GPA_CODES
    with conn:
        for letter in _NON_GPA_CODES:
            conn.execute(
                "INSERT OR IGNORE INTO grade_scale_entries "
                "(scale_id, letter, gpa_points) VALUES (?, ?, NULL)",
                (scale_id, letter),
            )

    print()
    log("Define the letter → GPA-points entries.", "info")
    log(
        f"(Non-GPA codes {', '.join(_NON_GPA_CODES)} pre-seeded; you only need "
        "to add the letter grades that contribute to GPA.)",
        "info",
    )
    log("Press Enter on the letter prompt when done.", "info")
    _entry_loop(conn, scale_id)
    print()
    n = conn.execute(
        "SELECT COUNT(*) FROM grade_scale_entries WHERE scale_id = ?", (scale_id,)
    ).fetchone()[0]
    log(f"Added scale '{name}' with {n} entry/entries.", "success")


def edit_grade_scale_flow(conn: sqlite3.Connection) -> None:
    log("Entering edit_grade_scale_flow", "tracking")
    print()
    log("--- Edit Grade Scale ---", "ui")
    scale_id = _pick_scale(conn, label="Scale to edit")
    if scale_id is None:
        return
    while True:
        print()
        scale = conn.execute(
            "SELECT name FROM grade_scales WHERE id = ?", (scale_id,)
        ).fetchone()
        in_use = conn.execute(
            "SELECT COUNT(*) FROM schools WHERE grade_scale_id = ?", (scale_id,)
        ).fetchone()[0]
        log(f"Editing: {scale['name']}  (used by {in_use} school(s))", "ui")
        for e in _fetch_entries(conn, scale_id):
            log(f"  {e['letter']:>3} → {_format_points(e['gpa_points'])}", "ui")
        log("  1. Rename scale", "menu")
        log("  2. Add entry", "menu")
        log("  3. Edit entry (changes points for that letter)", "menu")
        log("  4. Delete entry", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                _rename_scale(conn, scale_id, scale["name"])
            case "2":
                _add_entry(conn, scale_id)
            case "3":
                _edit_entry(conn, scale_id, in_use)
            case "4":
                _delete_entry(conn, scale_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def delete_grade_scale_flow(conn: sqlite3.Connection) -> None:
    log("Entering delete_grade_scale_flow", "tracking")
    print()
    log("--- Delete Grade Scale ---", "ui")
    scale_id = _pick_scale(conn, label="Scale to delete")
    if scale_id is None:
        return
    in_use = conn.execute(
        "SELECT name, abbreviation FROM schools WHERE grade_scale_id = ?",
        (scale_id,),
    ).fetchall()
    if in_use:
        log(
            f"Cannot delete — this scale is referenced by {len(in_use)} school(s):",
            "warning",
        )
        for s in in_use:
            log(f"  - [{s['abbreviation']}] {s['name']}", "ui")
        log(
            "Switch those schools to a different scale first (My Info > Edit School), "
            "then try again.",
            "info",
        )
        return
    scale = conn.execute(
        "SELECT name FROM grade_scales WHERE id = ?", (scale_id,)
    ).fetchone()
    if not prompt_yes_no(f"Permanently delete '{scale['name']}'?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM grade_scales WHERE id = ?", (scale_id,))
    log(f"DELETE grade_scales id={scale_id} (entries cascaded)", "debug")
    log(f"Deleted '{scale['name']}'.", "success")


def pick_grade_scale(
    conn: sqlite3.Connection, label: str = "Grade scale"
) -> int | None:
    """Public picker — used by add_school / edit_school. Auto-skips on single match."""
    return _pick_scale(conn, label=label)


# --- internals ---------------------------------------------------------------

def _pick_scale(conn: sqlite3.Connection, label: str) -> int | None:
    rows = conn.execute(
        "SELECT id, name FROM grade_scales ORDER BY name"
    ).fetchall()
    if not rows:
        log("(No grade scales available.)", "warning")
        return None
    if len(rows) == 1:
        return rows[0]["id"]
    return prompt_pick(  # type: ignore[return-value]
        label,
        [(r["id"], r["name"]) for r in rows],
    )


def _fetch_entries(conn: sqlite3.Connection, scale_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, letter, gpa_points FROM grade_scale_entries "
        "WHERE scale_id = ? ORDER BY gpa_points DESC",
        (scale_id,),
    ).fetchall()


def _entry_loop(conn: sqlite3.Connection, scale_id: int) -> None:
    """Loop on (letter, points) prompts. Blank letter exits.

    Per ADR-043: blank input on the points prompt stores NULL (non-GPA
    code — `CR` / `P` / `I` / `W` / `AU` / `NC`).
    """
    while True:
        print()
        letter = log_input("Letter (blank when done): ").strip()
        if not letter:
            return
        letter = letter.upper()
        points = _prompt_optional_points("GPA points")
        if not _try_insert_entry(conn, scale_id, letter, points):
            continue
        log(f"Added {letter} → {_format_points(points)}", "success")


def _prompt_optional_points(label: str) -> float | None:
    """Prompt for GPA points; blank = NULL (non-GPA code per ADR-043)."""
    while True:
        s = log_input(f"{label} (blank for non-GPA code): ").strip()
        if not s:
            return None
        try:
            n = float(s)
        except ValueError:
            log("  (must be a number, or blank for non-GPA)", "warning")
            continue
        if n < 0:
            log("  (must be >= 0)", "warning")
            continue
        return n


def _try_insert_entry(
    conn: sqlite3.Connection, scale_id: int, letter: str, points: float | None
) -> bool:
    try:
        with conn:
            conn.execute(
                "INSERT INTO grade_scale_entries (scale_id, letter, gpa_points) "
                "VALUES (?, ?, ?)",
                (scale_id, letter, points),
            )
        log(
            f"INSERT grade_scale_entries scale_id={scale_id}, letter={letter!r}, "
            f"points={points}",
            "debug",
        )
        return True
    except sqlite3.IntegrityError:
        log(f"Letter '{letter}' already exists in this scale.", "warning")
        return False


def _rename_scale(conn: sqlite3.Connection, scale_id: int, current_name: str) -> None:
    log(f"  Current name: {current_name}", "ui")
    new_name = log_input("New name (blank = keep): ").strip()
    if not new_name:
        return
    try:
        with conn:
            conn.execute(
                "UPDATE grade_scales SET name = ? WHERE id = ?", (new_name, scale_id)
            )
    except sqlite3.IntegrityError:
        log(f"A scale named '{new_name}' already exists.", "warning")
        return
    log(f"UPDATE grade_scales id={scale_id}: name={new_name!r}", "debug")
    log(f"Renamed to '{new_name}'.", "success")


def _add_entry(conn: sqlite3.Connection, scale_id: int) -> None:
    letter = prompt_required("Letter").upper()
    points = _prompt_optional_points("GPA points")
    if _try_insert_entry(conn, scale_id, letter, points):
        log(f"Added {letter} → {_format_points(points)}", "success")


def _edit_entry(conn: sqlite3.Connection, scale_id: int, in_use: int) -> None:
    entries = _fetch_entries(conn, scale_id)
    if not entries:
        log("(No entries to edit.)", "info")
        return
    if in_use:
        log(
            f"Heads up: {in_use} school(s) use this scale. Changing a letter's "
            "points DOES affect any class graded with that letter under those schools.",
            "warning",
        )
    entry_id = prompt_pick(
        "Entry to edit",
        [
            (e["id"], f"{e['letter']:>3} → {_format_points(e['gpa_points'])}")
            for e in entries
        ],
    )
    current = next(e for e in entries if e["id"] == entry_id)
    log(f"  Current: {current['letter']} → {_format_points(current['gpa_points'])}", "ui")
    new_points_str = log_input(
        "New GPA points (blank = keep, '-' = clear to non-GPA): "
    ).strip()
    if not new_points_str:
        return
    new_points: float | None
    if new_points_str == "-":
        new_points = None
    else:
        try:
            new_points = float(new_points_str)
        except ValueError:
            log("(must be a number, '-', or blank)", "warning")
            return
        if new_points < 0:
            log("(must be >= 0)", "warning")
            return
    with conn:
        conn.execute(
            "UPDATE grade_scale_entries SET gpa_points = ? WHERE id = ?",
            (new_points, entry_id),
        )
    log(
        f"UPDATE grade_scale_entries id={entry_id}: gpa_points={new_points}",
        "debug",
    )
    log(f"Updated {current['letter']} → {_format_points(new_points)}.", "success")


def _delete_entry(conn: sqlite3.Connection, scale_id: int) -> None:
    entries = _fetch_entries(conn, scale_id)
    if not entries:
        log("(No entries to delete.)", "info")
        return
    entry_id = prompt_pick(
        "Entry to delete",
        [
            (e["id"], f"{e['letter']:>3} → {_format_points(e['gpa_points'])}")
            for e in entries
        ],
    )
    picked = next(e for e in entries if e["id"] == entry_id)
    if not prompt_yes_no(f"Delete entry '{picked['letter']}'?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute(
            "DELETE FROM grade_scale_entries WHERE id = ?", (entry_id,)
        )
    log(f"DELETE grade_scale_entries id={entry_id}", "debug")
    log(f"Deleted '{picked['letter']}'.", "success")

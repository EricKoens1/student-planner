"""Student info display + school/degree management."""
from __future__ import annotations

import sqlite3

from color_logger import log, log_input

from student_planner._prompt import (
    prompt_optional,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)
from student_planner.grade_scales import pick_grade_scale
from student_planner.grades import combined_gpa, school_gpa
from student_planner.models import EducationStatus
from student_planner.programs import _PROGRAM_TYPE_LABEL


def display_student_info(conn: sqlite3.Connection) -> None:
    log("Entering display_student_info", "tracking")
    row = conn.execute(
        """
        SELECT si.name, si.email, si.student_id, s.name AS school_name, s.abbreviation
        FROM student_info si
        JOIN schools s ON si.current_school_id = s.id
        WHERE si.id = 1
        """
    ).fetchone()
    print()
    log("--- My Info ---", "ui")
    if row is None:
        log("(No student info on file.)", "info")
        return
    log(f"  Name:        {row['name']}", "ui")
    log(f"  Email:       {row['email']}", "ui")
    log(f"  Student ID:  {row['student_id']}", "ui")
    log(f"  School:      {row['abbreviation']} — {row['school_name']}", "ui")

    degrees = conn.execute(
        """
        SELECT eh.degree_title, eh.start_date, eh.end_date, eh.status, s.abbreviation
        FROM education_history eh
        JOIN schools s ON eh.school_id = s.id
        ORDER BY eh.start_date DESC
        """
    ).fetchall()
    log(f"Fetched {len(degrees)} education_history row(s)", "debug")
    if degrees:
        log("  Degrees:", "ui")
        for d in degrees:
            dates = format_degree_dates(d["start_date"], d["end_date"], d["status"])
            log(
                f"    - {d['degree_title']} @ {d['abbreviation']}  ({dates})",
                "ui",
            )

    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools ORDER BY abbreviation"
    ).fetchall()
    have_any_gpa = False
    for s in schools:
        result = school_gpa(conn, s["id"])
        if result is None:
            continue
        if not have_any_gpa:
            log("  GPA:", "ui")
            have_any_gpa = True
        gpa, n_classes, credits = result
        log(
            f"    [{s['abbreviation']}] {gpa:.3f}  "
            f"({n_classes} class(es), {credits} credit(s))",
            "ui",
        )
    if have_any_gpa:
        combined = combined_gpa(conn)
        if combined is not None and len(schools) > 1:
            gpa, n_classes, credits = combined
            log(
                f"    Combined: {gpa:.3f}  "
                f"({n_classes} class(es), {credits} credit(s))",
                "ui",
            )


def edit_info_flow(conn: sqlite3.Connection) -> None:
    """Edit the single student_info row: name / email / student_id / current_school.

    Each field follows the established blank-to-keep convention. Switching
    current_school is gated behind a yes/no so the common case (just fix a
    typo in name or email) doesn't tab through the school picker.
    """
    log("Entering edit_info_flow", "tracking")
    print()
    log("--- Edit Info ---", "ui")

    current = conn.execute(
        """
        SELECT si.name, si.email, si.student_id, si.current_school_id,
               s.name AS school_name, s.abbreviation
        FROM student_info si
        JOIN schools s ON si.current_school_id = s.id
        WHERE si.id = 1
        """
    ).fetchone()
    if current is None:
        log(
            "(No student info on file — first-launch setup hasn't run yet.)",
            "warning",
        )
        return

    print()
    log("Press Enter to keep the current value for any field.", "info")

    log(f"  Current name:        {current['name']}", "ui")
    new_name = log_input("New name: ").strip() or current["name"]

    log(f"  Current email:       {current['email']}", "ui")
    new_email = log_input("New email: ").strip() or current["email"]

    log(f"  Current student ID:  {current['student_id']}", "ui")
    new_sid = log_input("New student ID: ").strip() or current["student_id"]

    log(
        f"  Current school:      [{current['abbreviation']}] {current['school_name']}",
        "ui",
    )
    new_school_id = current["current_school_id"]
    if prompt_yes_no("Change current school?", default=False):
        # Per ADR-044: only active schools — current school can't point at archived.
        schools = conn.execute(
            "SELECT id, name, abbreviation FROM schools "
            "WHERE archived_at IS NULL ORDER BY abbreviation"
        ).fetchall()
        if len(schools) <= 1:
            log(
                "(Only one active school on file — nothing to switch to. "
                "Add another via Add School, or unarchive one.)",
                "info",
            )
        else:
            new_school_id = prompt_pick(  # type: ignore[assignment]
                "School",
                [(s["id"], f"[{s['abbreviation']}] {s['name']}") for s in schools],
            )

    with conn:
        conn.execute(
            "UPDATE student_info SET name = ?, email = ?, student_id = ?, "
            "current_school_id = ? WHERE id = 1",
            (new_name, new_email, new_sid, new_school_id),
        )
    log(
        f"UPDATE student_info: name={new_name!r}, email={new_email!r}, "
        f"student_id={new_sid!r}, current_school_id={new_school_id}",
        "debug",
    )
    print()
    log("Info updated.", "success")


def pick_school(
    conn: sqlite3.Connection,
    label: str = "School",
    active_only: bool = False,
) -> int | None:
    """Pick a school. Auto-skip if there's only one. Returns None if zero.

    Per ADR-044: when `active_only=True`, archived schools are filtered
    out entirely (used by Add Class / Add Degree / Edit Info change-current).
    When `active_only=False` (default), every school appears with an
    `[archived]` suffix on archived rows so the user can see at-a-glance
    which is which.
    """
    if active_only:
        schools = conn.execute(
            "SELECT id, name, abbreviation, archived_at FROM schools "
            "WHERE archived_at IS NULL ORDER BY abbreviation"
        ).fetchall()
    else:
        schools = conn.execute(
            "SELECT id, name, abbreviation, archived_at FROM schools "
            "ORDER BY abbreviation"
        ).fetchall()
    if not schools:
        log("(No schools yet.)", "info")
        return None
    if len(schools) == 1:
        return schools[0]["id"]

    def _label(s: sqlite3.Row) -> str:
        suffix = "  [archived]" if (not active_only and s["archived_at"]) else ""
        return f"[{s['abbreviation']}] {s['name']}{suffix}"

    return prompt_pick(  # type: ignore[return-value]
        label,
        [(s["id"], _label(s)) for s in schools],
    )


def list_schools_view(conn: sqlite3.Connection) -> None:
    """Print every school with its abbreviation, name, and grade scale.

    Per ADR-044: archived rows render with `, archived YYYY-MM-DD` after
    the scale (date portion of the ISO timestamp).
    """
    log("Entering list_schools_view", "tracking")
    rows = conn.execute(
        """
        SELECT s.id, s.name, s.abbreviation, s.archived_at, gs.name AS scale_name
        FROM schools s
        JOIN grade_scales gs ON s.grade_scale_id = gs.id
        ORDER BY s.abbreviation
        """
    ).fetchall()
    print()
    log("--- Schools ---", "ui")
    if not rows:
        log("(No schools yet.)", "info")
        return
    for r in rows:
        suffix = ""
        if r["archived_at"]:
            # ISO timestamp like "2026-04-29T14:30:00" → keep just the date
            suffix = f", archived {r['archived_at'][:10]}"
        log(
            f"  [{r['abbreviation']}] {r['name']}  "
            f"(scale: {r['scale_name']}{suffix})",
            "ui",
        )


def delete_school_flow(conn: sqlite3.Connection) -> None:
    """Delete a school. Per ADR-030, the flow refuses if the school has any
    attached data — classes, catalog entries, subjects, or degrees. Forces the
    user to clean up first instead of silently cascading away their history.

    Schema-level FKs are still ON DELETE CASCADE as a safety net (see ADR-030
    § "Why we don't actually cascade-delete via the UI"). The gate here is
    the user-facing protection.
    """
    log("Entering delete_school_flow", "tracking")
    print()
    log("--- Delete School ---", "ui")
    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log("(No schools to delete.)", "info")
        return
    school_id = prompt_pick(  # type: ignore[assignment]
        "School to delete",
        [(s["id"], f"[{s['abbreviation']}] {s['name']}") for s in schools],
    )
    picked = next(s for s in schools if s["id"] == school_id)

    # Pre-delete check — count every category of attached data.
    # NOTE: when adding a new school-owned table in a future schema migration,
    # remember to add it to this gate. The schema-level CASCADE provides a
    # belt-and-suspenders safety net, but this gate is what the user sees.
    # Currently checked: classes, course_catalog, subjects, education_history,
    # programs (added v10 per ADR-031).
    n_classes = conn.execute(
        "SELECT COUNT(*) FROM classes WHERE school_id = ?", (school_id,)
    ).fetchone()[0]
    n_catalog = conn.execute(
        "SELECT COUNT(*) FROM course_catalog WHERE school_id = ?", (school_id,)
    ).fetchone()[0]
    n_subjects = conn.execute(
        "SELECT COUNT(*) FROM subjects WHERE school_id = ?", (school_id,)
    ).fetchone()[0]
    n_degrees = conn.execute(
        "SELECT COUNT(*) FROM education_history WHERE school_id = ?", (school_id,)
    ).fetchone()[0]
    n_programs = conn.execute(
        "SELECT COUNT(*) FROM programs WHERE school_id = ?", (school_id,)
    ).fetchone()[0]

    blockers = []
    if n_classes:
        blockers.append(f"{n_classes} class(es)")
    if n_catalog:
        blockers.append(f"{n_catalog} catalog entr{'ies' if n_catalog != 1 else 'y'}")
    if n_subjects:
        blockers.append(f"{n_subjects} subject(s)")
    if n_degrees:
        blockers.append(f"{n_degrees} degree(s)")
    if n_programs:
        blockers.append(f"{n_programs} program(s)")

    if blockers:
        log(
            f"Cannot delete [{picked['abbreviation']}] {picked['name']} — "
            f"it has attached data: {', '.join(blockers)}. Delete those first "
            "if you really want to remove this school.",
            "warning",
        )
        return

    if not prompt_yes_no(
        f"Delete [{picked['abbreviation']}] {picked['name']}? (no attached data)",
        default=False,
    ):
        log("Cancelled.", "info")
        return

    # Block deleting the school the student_info row currently points at —
    # student_info.current_school_id has no FK SET NULL/DELETE behavior in
    # the schema and would silently dangle. Defensive check.
    si_row = conn.execute(
        "SELECT current_school_id FROM student_info WHERE id = 1"
    ).fetchone()
    if si_row is not None and si_row["current_school_id"] == school_id:
        log(
            "Cannot delete this school — it's set as your current school. "
            "Edit your info to switch schools first (My Info > Edit Info).",
            "warning",
        )
        return

    with conn:
        conn.execute("DELETE FROM schools WHERE id = ?", (school_id,))
    log(f"DELETE schools id={school_id}", "debug")
    log(f"Deleted [{picked['abbreviation']}] {picked['name']}.", "success")


def archive_school_flow(conn: sqlite3.Connection) -> None:
    """Archive a school — mark it historical so it stops appearing in
    "creating new associations" pickers (Add Class / Add Degree /
    Edit Info → Change current school). Per ADR-044.

    Refusal: archiving the user's `current_school_id` would orphan the
    "this is my current school" semantics. The user must switch current
    first (Edit Info → Change current school).
    """
    log("Entering archive_school_flow", "tracking")
    print()
    log("--- Archive School ---", "ui")

    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools "
        "WHERE archived_at IS NULL ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log("(No active schools to archive.)", "info")
        return
    school_id = prompt_pick(  # type: ignore[assignment]
        "School to archive",
        [(s["id"], f"[{s['abbreviation']}] {s['name']}") for s in schools],
    )
    if school_id is None:
        return
    picked = next(s for s in schools if s["id"] == school_id)

    si_row = conn.execute(
        "SELECT current_school_id FROM student_info WHERE id = 1"
    ).fetchone()
    if si_row is not None and si_row["current_school_id"] == school_id:
        log(
            f"Cannot archive [{picked['abbreviation']}] {picked['name']} — "
            "it's set as your current school. Switch current first via "
            "Edit Info → Change current school.",
            "warning",
        )
        return

    if not prompt_yes_no(
        f"Archive [{picked['abbreviation']}] {picked['name']}? "
        "(it'll stop appearing in Add Class / Add Degree pickers)",
        default=False,
    ):
        log("Cancelled.", "info")
        return

    from datetime import datetime

    now_iso = datetime.now().isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "UPDATE schools SET archived_at = ? WHERE id = ?",
            (now_iso, school_id),
        )
    log(f"UPDATE schools id={school_id} archived_at={now_iso!r}", "debug")
    log(f"Archived [{picked['abbreviation']}] {picked['name']}.", "success")


def unarchive_school_flow(conn: sqlite3.Connection) -> None:
    """Reverse of archive: clear `archived_at` so the school resumes
    showing in active-only pickers. Per ADR-044. Always allowed."""
    log("Entering unarchive_school_flow", "tracking")
    print()
    log("--- Unarchive School ---", "ui")

    schools = conn.execute(
        "SELECT id, name, abbreviation, archived_at FROM schools "
        "WHERE archived_at IS NOT NULL ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log("(No archived schools.)", "info")
        return
    school_id = prompt_pick(  # type: ignore[assignment]
        "School to unarchive",
        [(s["id"], f"[{s['abbreviation']}] {s['name']}") for s in schools],
    )
    if school_id is None:
        return
    picked = next(s for s in schools if s["id"] == school_id)

    with conn:
        conn.execute(
            "UPDATE schools SET archived_at = NULL WHERE id = ?",
            (school_id,),
        )
    log(f"UPDATE schools id={school_id} archived_at=NULL", "debug")
    log(f"Unarchived [{picked['abbreviation']}] {picked['name']}.", "success")


def add_school_flow(conn: sqlite3.Connection) -> None:
    """Add a new school, picking an existing grade scale.

    To create a custom scale (e.g., A+/A-/B+ with +/- adjustments), define it
    via My Info > Manage Grade Scales first.
    """
    log("Entering add_school_flow", "tracking")
    print()
    log("--- Add School ---", "ui")

    name = prompt_required("School full name (e.g. 'South Texas College')")
    abbreviation = prompt_required("Abbreviation (e.g. 'STC')").upper()
    scale_id = pick_grade_scale(conn)
    if scale_id is None:
        log("(No grade scales available.)", "warning")
        return

    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO schools (name, abbreviation, grade_scale_id) "
                "VALUES (?, ?, ?)",
                (name, abbreviation, scale_id),
            )
    except sqlite3.IntegrityError:
        log(
            f"A school with abbreviation '{abbreviation}' already exists.",
            "warning",
        )
        return
    log(
        f"INSERT schools id={cur.lastrowid}: name={name!r}, "
        f"abbr={abbreviation}, scale_id={scale_id}",
        "debug",
    )
    print()
    log(f"Added [{abbreviation}] {name}.", "success")


def edit_school_flow(conn: sqlite3.Connection) -> None:
    """Edit an existing school's name, abbreviation, or grade scale.

    Especially useful when transcript review reveals the school uses a
    different grade scale than originally chosen — define the new scale via
    Manage Grade Scales, then point the school at it here.
    """
    log("Entering edit_school_flow", "tracking")
    print()
    log("--- Edit School ---", "ui")

    schools = conn.execute(
        "SELECT id, name, abbreviation, grade_scale_id, passing_grade FROM schools "
        "ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log("(No schools yet.)", "info")
        return
    if len(schools) == 1:
        school_id = schools[0]["id"]
    else:
        school_id = prompt_pick(  # type: ignore[assignment]
            "School to edit",
            [(s["id"], f"[{s['abbreviation']}] {s['name']}") for s in schools],
        )
    current = next(s for s in schools if s["id"] == school_id)
    current_scale = conn.execute(
        "SELECT name FROM grade_scales WHERE id = ?", (current["grade_scale_id"],)
    ).fetchone()

    print()
    log("Press Enter to keep the current value for any field.", "info")

    log(f"  Current name:         {current['name']}", "ui")
    new_name = log_input("New name: ").strip() or current["name"]

    log(f"  Current abbreviation: {current['abbreviation']}", "ui")
    new_abbr = (log_input("New abbreviation: ").strip() or current["abbreviation"]).upper()

    log(f"  Current grade scale:  {current_scale['name']}", "ui")
    if prompt_yes_no("Change grade scale?", default=False):
        new_scale_id = pick_grade_scale(conn)
        if new_scale_id is None:
            new_scale_id = current["grade_scale_id"]
    else:
        new_scale_id = current["grade_scale_id"]

    # Per ADR-039: per-school passing grade for prereq audit. NULL means
    # "any letter passes" — the conservative default. Letter is validated
    # against the school's (possibly newly-chosen) grade scale.
    cur_pg_disp = current["passing_grade"] if current["passing_grade"] else "(none — any letter passes)"
    log(f"  Current passing grade: {cur_pg_disp}", "ui")
    if prompt_yes_no("Change passing grade?", default=False):
        new_passing_grade = _prompt_passing_grade(conn, new_scale_id)
    else:
        new_passing_grade = current["passing_grade"]

    try:
        with conn:
            conn.execute(
                "UPDATE schools SET name = ?, abbreviation = ?, grade_scale_id = ?, "
                "passing_grade = ? "
                "WHERE id = ?",
                (new_name, new_abbr, new_scale_id, new_passing_grade, school_id),
            )
    except sqlite3.IntegrityError:
        log(
            f"Abbreviation '{new_abbr}' is already in use by another school.",
            "warning",
        )
        return
    log(
        f"UPDATE schools id={school_id}: name={new_name!r}, abbr={new_abbr}, "
        f"scale_id={new_scale_id}, passing_grade={new_passing_grade!r}",
        "debug",
    )
    print()
    log(f"School updated.", "success")


def _prompt_passing_grade(
    conn: sqlite3.Connection, scale_id: int
) -> str | None:
    """Prompt for the per-school passing grade — picker over the scale's
    letters plus a "(clear / any letter passes)" option. Per ADR-039.

    Per ADR-043: only numeric-points letters are offered as threshold
    candidates. Non-GPA codes (CR / P / I / W / AU / NC) can't serve as a
    "or-better" threshold — there's no numeric ordering — so they're
    filtered out of the picker.
    """
    letters = [
        r["letter"]
        for r in conn.execute(
            "SELECT letter FROM grade_scale_entries WHERE scale_id = ? "
            "AND gpa_points IS NOT NULL "
            "ORDER BY gpa_points DESC",
            (scale_id,),
        ).fetchall()
    ]
    if not letters:
        log("(That grade scale has no letters defined yet.)", "warning")
        return None
    options: list[tuple[object, str]] = [
        (letter, f"{letter}-or-better required") for letter in letters
    ]
    options.append((None, "(none — any letter passes)"))
    return prompt_pick("Passing grade for prereq audit", options)  # type: ignore[return-value]


def add_degree_flow(conn: sqlite3.Connection) -> None:
    """Add a degree to the user's education history at any existing school.

    Status is asked first so the date prompts are tailored:
      Completed   → end_date required (the date that matters), start_date optional
      In progress → start_date optional (nice-to-have), no end_date
    """
    log("Entering add_degree_flow", "tracking")
    print()
    log("--- Add Degree ---", "ui")

    # Per ADR-044: don't open new degrees at archived schools.
    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools "
        "WHERE archived_at IS NULL ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log(
            "No active schools — add one first via 'Add School' "
            "(or unarchive one).",
            "warning",
        )
        return
    school_id = prompt_pick(
        "School",
        [(s["id"], f"{s['abbreviation']} — {s['name']}") for s in schools],
    )

    degree_title = prompt_required("Degree title (e.g. 'BS Business Administration')")

    status = prompt_pick(
        "Status",
        [
            (EducationStatus.COMPLETED.value, "Completed"),
            (EducationStatus.IN_PROGRESS.value, "In progress"),
        ],
    )

    start_date: str | None
    end_date: str | None
    if status == EducationStatus.COMPLETED.value:
        end_date = prompt_required("End (e.g. 'Spring 2022')")
        start_date = prompt_optional("Start (e.g. 'Fall 2018')")
    else:
        start_date = prompt_optional("Start (e.g. 'Fall 2023')")
        end_date = None

    with conn:
        cur = conn.execute(
            "INSERT INTO education_history "
            "(school_id, degree_title, start_date, end_date, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (school_id, degree_title, start_date, end_date, status),
        )
    log(
        f"INSERT education_history id={cur.lastrowid}: school_id={school_id}, "
        f"title={degree_title!r}, start={start_date!r}, end={end_date!r}, status={status}",
        "debug",
    )
    print()
    log(f"Added degree: {degree_title}.", "success")


def edit_degree_flow(conn: sqlite3.Connection) -> None:
    """Edit an existing degree row.

    Pick a degree, then walk the same status-aware date prompts as
    add_degree_flow, with blank-to-keep on every field. School is
    swappable (gated behind yes/no).

    Status changes between Completed and In progress retarget the date
    fields appropriately:
      → Completed: ask for end_date (required if not already set), keep
        start_date optional.
      → In progress: end_date is forced to NULL (in-progress degrees
        don't have an end date by definition).
    """
    log("Entering edit_degree_flow", "tracking")
    print()
    log("--- Edit Degree ---", "ui")

    rows = conn.execute(
        """
        SELECT eh.id, eh.school_id, eh.degree_title, eh.start_date, eh.end_date,
               eh.status, s.abbreviation
        FROM education_history eh
        JOIN schools s ON eh.school_id = s.id
        ORDER BY s.abbreviation, eh.degree_title
        """
    ).fetchall()
    if not rows:
        log("(No degrees yet — add one via Add Degree.)", "info")
        return
    if len(rows) == 1:
        degree_id = rows[0]["id"]
    else:
        degree_id = prompt_pick(  # type: ignore[assignment]
            "Degree to edit",
            [
                (
                    r["id"],
                    f"[{r['abbreviation']}] {r['degree_title']}  "
                    f"({format_degree_dates(r['start_date'], r['end_date'], r['status'])})",
                )
                for r in rows
            ],
        )
    current = next(r for r in rows if r["id"] == degree_id)

    print()
    log("Press Enter to keep the current value for any field.", "info")

    log(f"  Current title:  {current['degree_title']}", "ui")
    new_title = log_input("New title: ").strip() or current["degree_title"]

    new_school_id = current["school_id"]
    log(f"  Current school: {current['abbreviation']}", "ui")
    if prompt_yes_no("Reassign school?", default=False):
        # Past degrees may attach to archived schools — keep the picker
        # full + use the [archived] marker (per ADR-044 inventory).
        n_schools = conn.execute("SELECT COUNT(*) FROM schools").fetchone()[0]
        if n_schools <= 1:
            log("(Only one school on file — nothing to switch to.)", "info")
        else:
            picked_id = pick_school(conn, "School")
            if picked_id is not None:
                new_school_id = picked_id

    log(f"  Current status: {current['status']}", "ui")
    if prompt_yes_no("Change status?", default=False):
        new_status = prompt_pick(
            "New status",
            [
                (EducationStatus.COMPLETED.value, "Completed"),
                (EducationStatus.IN_PROGRESS.value, "In progress"),
            ],
        )
    else:
        new_status = current["status"]

    new_start: str | None
    new_end: str | None
    if new_status == EducationStatus.COMPLETED.value:
        log(f"  Current end:    {current['end_date'] or '(none)'}", "ui")
        end_input = log_input("New end (e.g. 'Spring 2022', blank = keep, '-' = clear): ").strip()
        if end_input == "":
            new_end = current["end_date"]
        elif end_input == "-":
            new_end = None
        else:
            new_end = end_input

        log(f"  Current start:  {current['start_date'] or '(none)'}", "ui")
        start_input = log_input("New start (blank = keep, '-' = clear): ").strip()
        if start_input == "":
            new_start = current["start_date"]
        elif start_input == "-":
            new_start = None
        else:
            new_start = start_input
    else:
        # in_progress: end_date forced to NULL.
        log(f"  Current start:  {current['start_date'] or '(none)'}", "ui")
        start_input = log_input("New start (blank = keep, '-' = clear): ").strip()
        if start_input == "":
            new_start = current["start_date"]
        elif start_input == "-":
            new_start = None
        else:
            new_start = start_input
        new_end = None

    with conn:
        conn.execute(
            "UPDATE education_history SET school_id = ?, degree_title = ?, "
            "start_date = ?, end_date = ?, status = ? WHERE id = ?",
            (new_school_id, new_title, new_start, new_end, new_status, degree_id),
        )
    log(
        f"UPDATE education_history id={degree_id}: title={new_title!r}, "
        f"school_id={new_school_id}, start={new_start!r}, end={new_end!r}, "
        f"status={new_status}",
        "debug",
    )
    print()
    log("Degree updated.", "success")


def delete_degree_flow(conn: sqlite3.Connection) -> None:
    """Delete a degree row. Clean DELETE — no FK references inbound."""
    log("Entering delete_degree_flow", "tracking")
    print()
    log("--- Delete Degree ---", "ui")

    rows = conn.execute(
        """
        SELECT eh.id, eh.degree_title, eh.start_date, eh.end_date, eh.status,
               s.abbreviation
        FROM education_history eh
        JOIN schools s ON eh.school_id = s.id
        ORDER BY s.abbreviation, eh.degree_title
        """
    ).fetchall()
    if not rows:
        log("(No degrees yet.)", "info")
        return
    if len(rows) == 1:
        degree_id = rows[0]["id"]
    else:
        degree_id = prompt_pick(  # type: ignore[assignment]
            "Degree to delete",
            [
                (
                    r["id"],
                    f"[{r['abbreviation']}] {r['degree_title']}  "
                    f"({format_degree_dates(r['start_date'], r['end_date'], r['status'])})",
                )
                for r in rows
            ],
        )
    picked = next(r for r in rows if r["id"] == degree_id)

    log(
        f"Selected: [{picked['abbreviation']}] {picked['degree_title']} "
        f"({format_degree_dates(picked['start_date'], picked['end_date'], picked['status'])})",
        "ui",
    )
    if not prompt_yes_no("Permanently delete this degree?", default=False):
        log("Cancelled.", "info")
        return

    with conn:
        conn.execute("DELETE FROM education_history WHERE id = ?", (degree_id,))
    log(f"DELETE education_history id={degree_id}", "debug")
    log(f"Deleted '{picked['degree_title']}'.", "success")


def format_degree_dates(
    start: str | None, end: str | None, status: str
) -> str:
    """Render the date/status portion of a degree row.

    Handles every combination of start / end / status cleanly. The "missing
    date is fine" cases reflect the v5 schema (start_date became nullable)
    plus the practical reality that for completed degrees only the end date
    really matters, and for in-progress degrees neither is strictly required.
    """
    if status == EducationStatus.COMPLETED.value:
        if end and start:
            return f"{start} – {end}, completed"
        if end:
            return f"completed {end}"
        if start:
            return f"started {start}, completed (end date unknown)"
        return "completed (dates unknown)"
    # in_progress
    if start:
        return f"started {start}, in progress"
    return "in progress"


# ---------------------------------------------------------------------------
# Per ADR-045 — assigned programs (Manage Assigned Programs flow, My Info
# option 8). Per ADR-048: program type lives on `programs.type` (not on
# `student_programs.role`); grouping in the rendered list is by type with
# specializations as a separate section between Majors and Minors.
# ---------------------------------------------------------------------------

# Render order per ADR-048 § Locked answers Q1: majors first, then their
# specializations, then minors, then certifications, then gen-eds, then
# anything not categorized.
_TYPE_RENDER_ORDER: list[str] = [
    "major",
    "specialization",
    "minor",
    "certification",
    "gen_ed",
    "other",
]


def manage_assigned_programs_flow(conn: sqlite3.Connection) -> None:
    """My Info → Manage Assigned Programs (per ADR-045).

    Sub-menu surface for the student-program junction. Three actions:
    list / assign / remove. Assignment lives at the student level (not
    per-degree) because programs represent "what I must satisfy to
    graduate," which is a student commitment, not a per-degree one.
    """
    log("Entering manage_assigned_programs_flow", "tracking")
    while True:
        print()
        log("--- Manage Assigned Programs ---", "ui")
        log("  1. List Assigned Programs", "menu")
        log("  2. Assign a Program", "menu")
        log("  3. Remove an Assignment", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                list_assigned_programs_view(conn)
            case "2":
                assign_program_flow(conn)
            case "3":
                remove_program_assignment_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def list_assigned_programs_view(conn: sqlite3.Connection) -> None:
    """Render assigned programs grouped by `programs.type`. Empty-state safe.

    Per ADR-048: specializations render under their own section between
    Majors and Minors, with the parent major's name annotated so the user
    can see which major a track belongs to.
    """
    log("Entering list_assigned_programs_view", "tracking")
    rows = conn.execute(
        """
        SELECT sp.id, sp.program_id,
               p.name AS program_name, p.type AS program_type,
               p.parent_program_id,
               parent.name AS parent_program_name,
               s.abbreviation AS school_abbr, s.name AS school_name
        FROM student_programs sp
        JOIN programs p ON p.id = sp.program_id
        JOIN schools s ON s.id = p.school_id
        LEFT JOIN programs parent ON parent.id = p.parent_program_id
        ORDER BY p.school_id, p.name
        """
    ).fetchall()
    print()
    log("--- Assigned Programs ---", "ui")
    if not rows:
        log("(No programs assigned yet.)", "info")
        return

    by_type: dict[str, list[sqlite3.Row]] = {t: [] for t in _TYPE_RENDER_ORDER}
    for r in rows:
        by_type.setdefault(r["program_type"], []).append(r)

    for ptype in _TYPE_RENDER_ORDER:
        bucket = by_type.get(ptype) or []
        if not bucket:
            continue
        section_label = _PROGRAM_TYPE_LABEL.get(ptype, ptype)
        # Pluralize section header — "Major" → "Majors", "Specialization" →
        # "Specializations". Trailing 's' is fine for every label in the
        # canonical list (Major / Minor / Gen-Ed / Certification / Specialization / Other).
        log(f"  {section_label}s:", "ui")
        for r in bucket:
            line = f"    [{r['school_abbr']}] {r['program_name']}  ({r['school_name']})"
            if ptype == "specialization" and r["parent_program_name"]:
                line += f"  — specialization of {r['parent_program_name']}"
            log(line, "info")


def assign_program_flow(conn: sqlite3.Connection) -> None:
    """Pick a school → pick an unassigned program at that school → confirm.

    Per ADR-048: no role prompt — type lives on the program itself. The
    confirmation message surfaces the program's type label so the user
    sees what they're committing to.
    """
    log("Entering assign_program_flow", "tracking")

    schools = conn.execute(
        """
        SELECT s.id, s.abbreviation, s.name
        FROM schools s
        WHERE EXISTS (
            SELECT 1 FROM programs p
            WHERE p.school_id = s.id
              AND p.id NOT IN (SELECT program_id FROM student_programs)
        )
        ORDER BY s.name
        """
    ).fetchall()
    if not schools:
        log("", "ui")
        log(
            "No schools with unassigned programs. Add programs via My Info → "
            "My Schools → Manage Programs, or remove an existing assignment first.",
            "warning",
        )
        return

    school_options = [(s["id"], f"{s['abbreviation']} — {s['name']}") for s in schools]
    school_id = prompt_pick("School", school_options)
    if school_id is None:
        return

    programs = conn.execute(
        """
        SELECT p.id, p.name, p.type
        FROM programs p
        WHERE p.school_id = ?
          AND p.id NOT IN (SELECT program_id FROM student_programs)
        ORDER BY p.name
        """,
        (school_id,),
    ).fetchall()
    if not programs:
        log("No unassigned programs at that school.", "warning")
        return
    program_options = [
        (p["id"], f"{p['name']}  [{_PROGRAM_TYPE_LABEL.get(p['type'], p['type'])}]")
        for p in programs
    ]
    program_id = prompt_pick("Program to assign", program_options)
    if program_id is None:
        return

    program_type = next(p["type"] for p in programs if p["id"] == program_id)
    program_name = next(p["name"] for p in programs if p["id"] == program_id)
    type_label = _PROGRAM_TYPE_LABEL.get(program_type, program_type)

    with conn:
        conn.execute(
            "INSERT INTO student_programs (program_id) VALUES (?)",
            (program_id,),
        )
    log(
        f"Assigned program: {program_name} ({type_label}).",
        "success",
    )


def remove_program_assignment_flow(conn: sqlite3.Connection) -> None:
    """Pick from current assignments → confirm → delete the junction row.
    The program itself is untouched (CASCADE only fires program → junction)."""
    log("Entering remove_program_assignment_flow", "tracking")
    rows = conn.execute(
        """
        SELECT sp.id, p.name AS program_name, p.type AS program_type,
               s.abbreviation AS school_abbr
        FROM student_programs sp
        JOIN programs p ON p.id = sp.program_id
        JOIN schools s ON s.id = p.school_id
        ORDER BY s.abbreviation, p.name
        """
    ).fetchall()
    if not rows:
        log("No programs assigned to remove.", "info")
        return
    options = [
        (
            r["id"],
            f"[{r['school_abbr']}] {r['program_name']}  "
            f"({_PROGRAM_TYPE_LABEL.get(r['program_type'], r['program_type'])})",
        )
        for r in rows
    ]
    sp_id = prompt_pick("Assignment to remove", options)
    if sp_id is None:
        return
    if not prompt_yes_no("Remove this assignment?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM student_programs WHERE id = ?", (sp_id,))
    log("Assignment removed.", "success")

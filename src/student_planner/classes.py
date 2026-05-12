"""Class-related flows: add / list / pick / edit / end / delete classes.

Per ADR-034: classes link to course_catalog via `catalog_course_id`. The
free-text `code` column was dropped in schema v11; display reconstructs
the `SUBJECT NUMBER` form via JOIN through subjects + course_catalog.
Most queries here use the `_class_display_join` SQL fragment for
consistency.
"""
from __future__ import annotations

import sqlite3

from color_logger import log, log_input

from student_planner._prompt import (
    prompt_int,
    prompt_optional,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)
from student_planner.categories import define_categories_inline
from student_planner.grades import (
    class_graded_points,
    class_running_grade,
    format_grade_pct,
)
from student_planner.models import ClassStatus, GradingMode


# SQL fragment that adds the catalog + subjects LEFT JOINs to a classes query.
# Use with a `c` alias for `classes` and select `subj.code AS subject_code`,
# `cc.course_number AS course_number`. LEFT JOIN so unlinked classes (parse-
# fail rows from the v11 migration that the user hasn't reconciled yet)
# still appear, with NULLs for the catalog fields. Display code uses
# `format_class_code` to handle the NULL case.
_CLASS_DISPLAY_JOIN = """
LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
LEFT JOIN subjects subj ON cc.subject_id = subj.id
"""


def format_class_code(subject_code: str | None, course_number: str | None) -> str:
    """Format a class's `SUBJECT NUMBER` display from the JOIN-derived columns.

    Returns "(unlinked)" if the class has no catalog_course_id — applies to
    parse-fail rows from the v11 migration that the user hasn't reconciled
    yet (My Classes > Reconcile with Catalog).
    """
    if subject_code is None or course_number is None:
        return "(unlinked)"
    return f"{subject_code} {course_number}"


_SEASON_ORDER = {"Spring": 0, "Summer": 1, "Fall": 2, "Winter": 3}
_SEASONS = ("Spring", "Summer", "Fall", "Winter")


def format_semester(year: int | None, season: str | None) -> str | None:
    """Render `(year, season)` as `"Season Year"` for display.

    Returns None when both pieces are NULL (no semester recorded). If only
    one piece is present, falls back to the populated piece — shouldn't
    happen in practice (Add/Edit Class pair the prompts) but handled for
    legacy / partial-reconcile rows.
    """
    if year is None and season is None:
        return None
    if year is not None and season is not None:
        return f"{season} {year}"
    if season is not None:
        return season
    return str(year)


def _semester_sort_key(
    year: int | None, season: str | None
) -> tuple[int, int]:
    """Sort key for `(year, season)` pairs.

    Per ADR-035: year is primary; season order within year is
    Spring < Summer < Fall < Winter. NULLs sort to the end via sentinel
    `(9999, 9)`.
    """
    if year is None or season is None:
        return (9999, 9)
    return (year, _SEASON_ORDER.get(season, 9))


def _prompt_semester(
    current_year: int | None = None, current_season: str | None = None
) -> tuple[int | None, str | None]:
    """Prompt for a (year, season) pair. Both optional independently —
    blank year → NULL year, "skip" season → NULL season. Used by both Add
    Class (no current values) and Edit Class (defaults to keep current).

    Per ADR-035 § Add/Edit Class flow.
    """
    keep_mode = current_year is not None or current_season is not None

    # Year prompt.
    if keep_mode:
        cur_disp = str(current_year) if current_year is not None else "(none)"
        log(f"  Current semester year: {cur_disp}", "ui")
        year_label = "Semester year (blank = keep, '-' = clear)"
    else:
        year_label = "Semester year (optional, blank to skip)"
    while True:
        s = log_input(f"{year_label}: ").strip()
        if not s:
            year = current_year if keep_mode else None
            break
        if s == "-" and keep_mode:
            year = None
            break
        try:
            year = int(s)
            break
        except ValueError:
            log("  (must be a year as an integer, or blank)", "warning")
            continue

    # Season prompt — numbered picker with a "skip / clear" option at 0.
    if keep_mode:
        cur_disp = current_season if current_season else "(none)"
        log(f"  Current semester season: {cur_disp}", "ui")
    log("Semester season:", "ui")
    log("  0. Skip / keep none" if not keep_mode else "  0. Clear", "menu")
    for i, s_name in enumerate(_SEASONS, start=1):
        log(f"  {i}. {s_name}", "menu")
    if keep_mode:
        log("  (blank = keep current)", "menu")
    while True:
        s = log_input("Choose: ").strip()
        if not s:
            if keep_mode:
                season = current_season
                break
            season = None
            break
        if s == "0":
            season = None
            break
        try:
            idx = int(s)
        except ValueError:
            log("  (enter a number)", "warning")
            continue
        if 1 <= idx <= len(_SEASONS):
            season = _SEASONS[idx - 1]
            break
        log("  (out of range)", "warning")

    return year, season


def add_class_flow(conn: sqlite3.Connection) -> None:
    """Add a new class enrollment.

    Per ADR-034: every class links to a course in the catalog. Two paths:
    pick from existing catalog (when the course is already there), or add
    a new catalog entry + enroll in one flow (auto-stub-create — leaves
    description / prereqs / coreqs blank, user fleshes them out via Edit
    Course later).
    """
    log("Entering add_class_flow", "tracking")
    print()
    log("--- Add New Class ---", "ui")

    # Status picker (per ADR-036). Order is "1. Current, 2. Past,
    # 3. Registered, 4. Planned" — frequency-of-use rather than chronological
    # — Current is what most adds are for; Past is for backfilling; the
    # future statuses come last.
    status = prompt_pick(
        "Status",
        [
            (ClassStatus.IN_PROGRESS.value, "Current (in progress this semester)"),
            ("_past", "Past (already completed / withdrawn / dropped)"),
            (ClassStatus.REGISTERED.value, "Registered (signed up, not started yet)"),
            (ClassStatus.PLANNED.value, "Planned (intend to take in a future semester)"),
        ],
    )

    # Per ADR-044: Add Class only offers active schools — archived
    # schools are historical and shouldn't accept new enrollments.
    schools = conn.execute(
        "SELECT id, name, abbreviation FROM schools "
        "WHERE archived_at IS NULL ORDER BY abbreviation"
    ).fetchall()
    if not schools:
        log(
            "No active schools — add or unarchive a school first.",
            "warning",
        )
        return
    school_id = prompt_pick(
        "School",
        [(s["id"], f"{s['abbreviation']} — {s['name']}") for s in schools],
    )

    print()
    log("How is this class identified in the catalog?", "ui")
    log("  1. Pick from existing catalog", "menu")
    log("  2. Add new course to catalog + enroll", "menu")
    log("  0. Cancel", "menu")
    while True:
        path_choice = log_input("Choose: ").strip()
        if path_choice in ("0", "1", "2"):
            break
        log("Unknown choice — try again.", "warning")
    if path_choice == "0":
        log("Cancelled.", "info")
        return

    catalog_course_id, catalog_name, credits = _resolve_catalog_link(
        conn, school_id, path_choice
    )
    if catalog_course_id is None:
        # User cancelled mid-resolve.
        log("Cancelled.", "info")
        return

    # Class name defaults to the catalog name on blank input. This is the
    # most common case (the catalog course's name IS the class name); only
    # diverge when this specific section/instructor uses a different label.
    name_input = log_input(
        f"Class name (blank = catalog default '{catalog_name}'): "
    ).strip()
    name = name_input if name_input else catalog_name
    semester_year, semester_season = _prompt_semester()
    instructor = prompt_optional("Instructor / Professor")
    notes = prompt_optional("Notes")

    # Per-status downstream prompts. Each branch sets `status`,
    # `final_grade`, `grading_mode`. The "_past" sentinel from the picker
    # forks into the existing completed/withdrawn/dropped sub-picker so
    # backfilling old transcript rows works the same as before.
    final_grade: str | None = None
    if status == ClassStatus.IN_PROGRESS.value:
        grading_mode = prompt_pick(
            "Grading mode",
            [
                (GradingMode.RAW_POINTS.value, "Raw points (sum earned / sum possible)"),
                (
                    GradingMode.WEIGHTED_EQUAL.value,
                    "Weighted categories — each assignment counts equally within its category",
                ),
                (
                    GradingMode.WEIGHTED_POINTS.value,
                    "Weighted categories — sum of points within each category",
                ),
            ],
        )
    elif status == "_past":
        outcome = prompt_pick(
            "Outcome",
            [
                (ClassStatus.COMPLETED.value, "Completed (with a final grade)"),
                (ClassStatus.WITHDRAWN.value, "Withdrawn (W/WW — excluded from GPA)"),
                (ClassStatus.DROPPED.value, "Dropped (excluded from GPA)"),
            ],
        )
        status = outcome
        if outcome == ClassStatus.COMPLETED.value:
            final_grade = _prompt_letter_grade(conn, school_id)
        grading_mode = GradingMode.RAW_POINTS.value
    else:
        # Planned or Registered. Per ADR-036 these require a semester
        # (enforced at the schema level too). Refuse if the user skipped it
        # rather than letting the INSERT fail downstream.
        assert status in ClassStatus.future_values()
        if semester_year is None or semester_season is None:
            log(
                f"{status.title()} classes need a semester (year + season) — "
                "the whole point is mapping them to a future term. Cancelled.",
                "warning",
            )
            return
        # `grading_mode` stored as raw_points placeholder; only matters once
        # the class transitions to in_progress (ADR-037 transition flow will
        # prompt for the real choice at that point).
        grading_mode = GradingMode.RAW_POINTS.value

    with conn:
        cur = conn.execute(
            """
            INSERT INTO classes
                (school_id, catalog_course_id, name, semester_year, semester_season,
                 credits, status, final_grade, grading_mode, notes, instructor)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                school_id,
                catalog_course_id,
                name,
                semester_year,
                semester_season,
                credits,
                status,
                final_grade,
                grading_mode,
                notes,
                instructor,
            ),
        )

    log(
        f"INSERT classes id={cur.lastrowid}: school_id={school_id}, "
        f"catalog_course_id={catalog_course_id}, status={status}, "
        f"grading_mode={grading_mode}, final_grade={final_grade!r}, "
        f"instructor={instructor!r}",
        "debug",
    )
    print()
    # Reconstruct the display code by reading back from the catalog.
    code_row = conn.execute(
        """
        SELECT subj.code AS subject_code, cc.course_number
        FROM course_catalog cc JOIN subjects subj ON cc.subject_id = subj.id
        WHERE cc.id = ?
        """,
        (catalog_course_id,),
    ).fetchone()
    code = format_class_code(code_row["subject_code"], code_row["course_number"])
    log(f"Added class [{code}] {name} (id={cur.lastrowid}).", "success")

    # Inline category setup for weighted classes — saves a trip through the
    # menu when the user already has the syllabus open.
    if grading_mode in GradingMode.weighted_values():
        define_categories_inline(conn, cur.lastrowid)

    # Per ADR-039: soft-warn for unmet prereqs. Never blocks; just informs.
    # Local import to avoid circular dependency (audit.py imports from
    # classes.py for format_class_code / format_semester).
    from student_planner.audit import add_class_warn_if_prereqs_missing
    add_class_warn_if_prereqs_missing(conn, cur.lastrowid)


def _resolve_catalog_link(
    conn: sqlite3.Connection, school_id: int, path_choice: str
) -> tuple[int | None, str, int]:
    """Resolve which catalog course the new class will link to.

    Path 1 (pick from catalog): subject-first picker. If the catalog course
    has a credits range (min < max), prompt for the actual credit choice
    within range. Returns (catalog_course_id, catalog_name, chosen_credits).

    Path 2 (add new catalog stub): minimal add-course (subject + course_number
    + name + credits — description/prereqs/coreqs left NULL); INSERT into
    course_catalog; return its id + name + credits.

    Returns (None, "", 0) if user cancels.
    """
    # Local imports to avoid circular dependencies — `course_catalog` and
    # `subjects` import from `classes` is *not* the case (they don't), but
    # keeping the import local makes the dep direction explicit.
    from student_planner.course_catalog import _pick_course_for_requirement
    from student_planner.subjects import get_or_create_subject

    if path_choice == "1":
        course_id = _pick_course_for_requirement(
            conn, school_id, exclude_course_id=None
        )
        if course_id is None or course_id == "_DONE_":
            return (None, "", 0)
        row = conn.execute(
            "SELECT name, credits_min, credits_max FROM course_catalog WHERE id = ?",
            (course_id,),
        ).fetchone()
        if row["credits_min"] == row["credits_max"]:
            credits = row["credits_min"]
        else:
            credits = _prompt_credits_in_range(row["credits_min"], row["credits_max"])
        return (course_id, row["name"], credits)

    # Path 2: stub-create.
    subject_code = prompt_required("Subject code (e.g. 'CSC')")
    subject_id = get_or_create_subject(conn, school_id, subject_code)
    if subject_id is None:
        return (None, "", 0)
    # Lazy import: course_catalog imports classes-related symbols too via
    # _pick_course_for_requirement's reachable closure of imports. Keeping
    # the import inside the function avoids a top-level circular dependency.
    from student_planner.course_catalog import prompt_course_number
    course_number = prompt_course_number(
        label="Course number (e.g. '300', '101L')"
    )
    # Pre-check uniqueness against the catalog.
    dup = conn.execute(
        """
        SELECT id, name FROM course_catalog
        WHERE school_id = ? AND subject_id = ? AND course_number = ?
        """,
        (school_id, subject_id, course_number),
    ).fetchone()
    if dup is not None:
        log(
            f"'{subject_code} {course_number}' already exists in the catalog "
            f"as '{dup['name']}'. Linking your enrollment to that row.",
            "info",
        )
        # Reuse the existing row; user enters credits per-enrollment.
        existing = conn.execute(
            "SELECT credits_min, credits_max FROM course_catalog WHERE id = ?",
            (dup["id"],),
        ).fetchone()
        if existing["credits_min"] == existing["credits_max"]:
            credits = existing["credits_min"]
        else:
            credits = _prompt_credits_in_range(existing["credits_min"], existing["credits_max"])
        return (dup["id"], dup["name"], credits)

    course_name = prompt_required("Course name (e.g. 'Data Structures')")
    credits = prompt_int("Credit hours", minimum=0)
    with conn:
        cur = conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (school_id, subject_id, course_number, course_name, credits, credits),
        )
    new_course_id = cur.lastrowid
    log(
        f"INSERT course_catalog id={new_course_id} (stub from add-class): "
        f"{subject_code} {course_number} — {course_name!r}",
        "debug",
    )
    log(
        f"Added '{subject_code} {course_number}' to the catalog. "
        "Use Edit Course later to flesh out description / prereqs / coreqs.",
        "info",
    )
    return (new_course_id, course_name, credits)


def reconcile_classes_flow(conn: sqlite3.Connection) -> None:
    """List classes whose `catalog_course_id` is NULL (parse-fail rows from
    the v11 migration) and let the user link each to a catalog row.

    Per ADR-034: the v11 migration auto-stubs catalog entries for classes
    whose `code` parses cleanly. This flow handles the leftover cases where
    parse failed (e.g., malformed code like 'CSC260' with no whitespace).
    For each, the user can either:
      1. Pick a catalog course (via subject-first picker) → link.
      2. Add a new catalog course on the spot → link.
      3. Skip (leave unlinked for now).
    """
    log("Entering reconcile_classes_flow", "tracking")
    while True:
        rows = conn.execute(
            """
            SELECT c.id, c.name, c.semester_year, c.semester_season, c.credits,
                   s.id AS school_id, s.abbreviation
            FROM classes c
            JOIN schools s ON c.school_id = s.id
            WHERE c.catalog_course_id IS NULL
            ORDER BY s.abbreviation, c.name
            """
        ).fetchall()
        print()
        log("--- Reconcile Classes with Catalog ---", "ui")
        if not rows:
            log("(All classes are linked to a catalog course. Nothing to reconcile.)", "info")
            return
        log(
            f"{len(rows)} class(es) have no catalog link "
            "(usually parse-fails from the v11 migration).",
            "info",
        )
        for i, r in enumerate(rows, start=1):
            sem_disp = format_semester(r["semester_year"], r["semester_season"])
            sem = f"  ({sem_disp})" if sem_disp else ""
            log(
                f"  {i}. [{r['abbreviation']}] {r['name']}  "
                f"({r['credits']} credits){sem}",
                "menu",
            )
        log("  0. Back", "menu")
        choice = log_input("Choose a class to reconcile: ").strip()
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
        _reconcile_one(conn, rows[idx - 1])


def _reconcile_one(conn: sqlite3.Connection, class_row: sqlite3.Row) -> None:
    """Per-class reconcile menu: pick existing catalog course OR add new + link OR skip."""
    print()
    log(f"--- Reconcile: {class_row['name']} ---", "ui")
    log(f"  School: {class_row['abbreviation']}  Credits: {class_row['credits']}", "ui")
    log("  1. Pick existing catalog course → link", "menu")
    log("  2. Add new course to catalog → link", "menu")
    log("  0. Skip for now", "menu")
    while True:
        choice = log_input("Choose: ").strip()
        if choice in ("0", "1", "2"):
            break
        log("Unknown choice — try again.", "warning")

    if choice == "0":
        return

    catalog_course_id, _, _ = _resolve_catalog_link(
        conn, class_row["school_id"], choice
    )
    if catalog_course_id is None:
        log("Cancelled.", "info")
        return

    with conn:
        conn.execute(
            "UPDATE classes SET catalog_course_id = ? WHERE id = ?",
            (catalog_course_id, class_row["id"]),
        )
    log(
        f"UPDATE classes id={class_row['id']}: catalog_course_id={catalog_course_id}",
        "debug",
    )
    log("Class linked to catalog.", "success")


def _prompt_credits_in_range(credits_min: int, credits_max: int) -> int:
    """Prompt for a credit count within a [min, max] range. Per ADR-034 this
    fires when a catalog course has variable credits — the enrollment captures
    the actual choice the student made for this section."""
    log(
        f"This course has variable credits ({credits_min}-{credits_max}). "
        "How many credits is this section?",
        "info",
    )
    while True:
        n = prompt_int("Credits", minimum=credits_min)
        if n > credits_max:
            log(f"  (must be <= {credits_max})", "warning")
            continue
        return n


def list_current_classes(conn: sqlite3.Connection) -> None:
    log("Entering list_current_classes", "tracking")
    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.semester_year, c.semester_season, c.credits,
               c.instructor, c.notes,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.status = 'in_progress'
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """
    ).fetchall()
    log(f"Fetched {len(rows)} current class(es)", "debug")
    print()
    log("--- Current Classes ---", "ui")
    if not rows:
        log("(None yet. Add one from the 'Add New Class' option.)", "info")
        return
    from student_planner.replace_lowest import render_running_grade_annotation
    for r in rows:
        grade = class_running_grade(conn, r["id"])
        grade_str = format_grade_pct(grade) if grade is not None else "—"
        points = class_graded_points(conn, r["id"])
        points_str = f"  ({points[0]:g}/{points[1]:g} pts)" if points else ""
        annotation = render_running_grade_annotation(conn, r["id"])
        code = format_class_code(r["subject_code"], r["course_number"])
        sem_disp = format_semester(r["semester_year"], r["semester_season"])
        print()
        log(f"  [{r['abbreviation']}/{code}] {r['name']}", "ui")
        log(f"      Credits:    {r['credits']}", "ui")
        log(f"      Semester:   {sem_disp or '—'}", "ui")
        log(f"      Instructor: {r['instructor'] or '—'}", "ui")
        log(f"      Grade:      {grade_str}{points_str}{annotation}", "ui")
        if r["notes"]:
            log(f"      Notes:      {r['notes']}", "ui")


def list_all_classes_browse(conn: sqlite3.Connection) -> None:
    """Read-only browse: pick a semester → see all classes (any status) in
    it, grouped by status with running/final grades where applicable.

    Per ADR-038: replaces the flat Past Classes dump. Includes every real
    status cohort — Planned, Registered, Current (in_progress), Past
    (completed/withdrawn/dropped) — so the user can see "what does Spring
    2027 look like?" or "what did I take Fall 2024?" via one entry point.
    Read-only — edits go through Edit Class or the Planned & Registered
    submenu's Edit option.
    """
    log("Entering list_all_classes_browse", "tracking")
    print()
    log("--- All Classes (browse by semester) ---", "ui")
    pick = _pick_semester(conn, label="Pick a semester to view")
    if pick is None:
        return
    year, season = pick
    _render_semester_block(conn, year=year, season=season)


def _pick_semester(
    conn: sqlite3.Connection, *, label: str
) -> tuple[int | None, str | None] | None:
    """Two-step picker step 1: prompt for a semester bucket.

    Used by All Classes browse + Edit Class + Delete Class (per 2026-04-29
    polish round 3 — Edit/Delete now use the same semester-then-class flow
    as All Classes rather than a flat 60-row list).

    Returns:
      - `(year, season)` for a fully-populated bucket
      - `(year, None)`   for year-only (e.g., transfer credit-by-exam)
      - `(None, None)`   for fully-NULL bucket
      - `None`           when the user backs out OR the DB has no classes

    Three bucket shapes mirror `_render_semester_block`:
      (year, season) — fully populated, rendered as "Season Year"
      (year, None)   — year-only, rendered as "Year (no season)"; sorts
                       alongside that year's real semesters via sentinel
                       season-order = 5
      (None, None)   — fully blank; rendered as "(no semester)" at the end
    """
    sem_rows = conn.execute(
        "SELECT DISTINCT semester_year, semester_season FROM classes"
    ).fetchall()
    if not sem_rows:
        log("(No classes in your records yet.)", "info")
        return None

    structured = [
        (r["semester_year"], r["semester_season"])
        for r in sem_rows
        if r["semester_year"] is not None and r["semester_season"] is not None
    ]
    year_only = sorted({
        r["semester_year"]
        for r in sem_rows
        if r["semester_year"] is not None and r["semester_season"] is None
    })
    has_fully_null = any(r["semester_year"] is None for r in sem_rows)

    combined: list[tuple[object, tuple[int, int]]] = []
    for year, season in structured:
        combined.append(((year, season), _semester_sort_key(year, season)))
    for year in year_only:
        # Year-only AFTER real seasons (Spring 1 / Summer 2 / Fall 3 / Winter 4)
        # but BEFORE the next year — sentinel = 5.
        combined.append(((year, None), (year, 5)))
    combined.sort(key=lambda p: p[1])

    options: list[tuple[object, str]] = []
    for key, _ in combined:
        year, season = key  # type: ignore[misc]
        if season is None:
            disp = f"{year} (no season)"
            n = conn.execute(
                "SELECT COUNT(*) FROM classes "
                "WHERE semester_year = ? AND semester_season IS NULL",
                (year,),
            ).fetchone()[0]
        else:
            disp = format_semester(year, season) or "?"
            n = conn.execute(
                "SELECT COUNT(*) FROM classes "
                "WHERE semester_year = ? AND semester_season = ?",
                (year, season),
            ).fetchone()[0]
        options.append((key, f"{disp}  ({n} class{'es' if n != 1 else ''})"))
    if has_fully_null:
        n_null = conn.execute(
            "SELECT COUNT(*) FROM classes WHERE semester_year IS NULL"
        ).fetchone()[0]
        options.append(
            (("_NULL_",), f"(no semester)  ({n_null} class{'es' if n_null != 1 else ''})")
        )
    options.append(("_BACK_", "(back)"))

    pick = prompt_pick(label, options)
    if pick == "_BACK_":
        return None
    if isinstance(pick, tuple) and pick[0] == "_NULL_":
        return (None, None)
    year, season = pick  # type: ignore[misc]
    return (year, season)


def _pick_class_in_semester(
    conn: sqlite3.Connection,
    *,
    year: int | None,
    season: str | None,
    label: str,
) -> int | None:
    """Two-step picker step 2: pick a class within a chosen semester bucket.

    Returns the class id, or None if the user picks "(Cancel)" / the
    bucket is empty (shouldn't happen — `_pick_semester` only offers
    non-empty buckets).
    """
    if year is None and season is None:
        clause = "c.semester_year IS NULL"
        params: tuple = ()
    elif year is not None and season is None:
        clause = "c.semester_year = ? AND c.semester_season IS NULL"
        params = (year,)
    else:
        clause = "c.semester_year = ? AND c.semester_season = ?"
        params = (year, season)

    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.status,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE {clause}
        ORDER BY s.abbreviation, subj.code, cc.course_number, c.name
        """,
        params,
    ).fetchall()
    if not rows:
        return None
    options: list[tuple[object, str]] = []
    for r in rows:
        code = format_class_code(r["subject_code"], r["course_number"])
        status_part = "" if r["status"] == "in_progress" else f"  ({r['status']})"
        options.append(
            (r["id"], f"[{r['abbreviation']}/{code}] {r['name']}{status_part}")
        )
    options.append((None, "(Cancel)"))
    return prompt_pick(label, options)  # type: ignore[return-value]


def _render_semester_block(
    conn: sqlite3.Connection, *, year: int | None, season: str | None
) -> None:
    """Render every class in the picked bucket, grouped by status. Per ADR-038.

    Three bucket shapes:
      (year, season) — both set: render that specific semester.
      (year, None)   — year-only (post 2026-04-29 follow-up): render every
                       class whose year matches AND whose season is NULL.
                       Used for transfer credit-by-exam classes that don't
                       have a real term.
      (None, None)   — fully blank: render every class with NULL year (the
                       legacy STC-class shape from before ADR-035).
    """
    if year is None and season is None:
        sem_clause = "c.semester_year IS NULL"
        params: tuple = ()
        sem_label = "(no semester)"
    elif year is not None and season is None:
        sem_clause = "c.semester_year = ? AND c.semester_season IS NULL"
        params = (year,)
        sem_label = f"{year} (no season)"
    else:
        sem_clause = "c.semester_year = ? AND c.semester_season = ?"
        params = (year, season)
        sem_label = format_semester(year, season) or "(no semester)"

    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.credits, c.status, c.final_grade, c.instructor,
               c.notes, c.grading_mode, c.replaced_by_class_id,
               s.abbreviation, subj.code AS subject_code, cc.course_number,
               r.name AS r_name,
               r.semester_year AS r_semester_year,
               r.semester_season AS r_semester_season,
               rs.abbreviation AS r_abbreviation,
               r_subj.code AS r_subject_code, r_cc.course_number AS r_course_number,
               t.abbreviation AS t_abbreviation
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        LEFT JOIN classes r ON c.replaced_by_class_id = r.id
        LEFT JOIN schools rs ON r.school_id = rs.id
        LEFT JOIN course_catalog r_cc ON r.catalog_course_id = r_cc.id
        LEFT JOIN subjects r_subj ON r_cc.subject_id = r_subj.id
        LEFT JOIN schools t ON c.transferred_to_school_id = t.id
        WHERE {sem_clause}
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """,
        params,
    ).fetchall()
    print()
    log(f"=== {sem_label} ===", "ui")
    if not rows:
        log("(No classes in this semester.)", "info")
        return

    # Status groups, in chronological-lifecycle order: Planned → Registered →
    # Current → Past. The four "past" sub-statuses cluster under one header.
    cohorts: list[tuple[str, set[str]]] = [
        ("Planned", {ClassStatus.PLANNED.value}),
        ("Registered", {ClassStatus.REGISTERED.value}),
        ("Current", {ClassStatus.IN_PROGRESS.value}),
        ("Past", ClassStatus.past_values()),
    ]
    for header, status_set in cohorts:
        bucket = [r for r in rows if r["status"] in status_set]
        if not bucket:
            continue
        print()
        log(f"--- {header} ---", "ui")
        for r in bucket:
            _render_class_row(conn, r)


def _render_class_row(conn: sqlite3.Connection, r: sqlite3.Row) -> None:
    """Render a single class row's multi-line block. Used by the All Classes
    browse. Adapts the displayed fields to the class's status — running
    grade for Current, final grade for Past, no grade row for Planned /
    Registered (no assignments yet)."""
    code = format_class_code(r["subject_code"], r["course_number"])
    replaced = r["r_name"] is not None
    if r["status"] == ClassStatus.IN_PROGRESS.value:
        status_str = "Current"
    elif r["status"] in ClassStatus.past_values():
        status_str = (
            f"{r['status']} (replaced — excluded from GPA)"
            if replaced
            else r["status"]
        )
    else:
        status_str = r["status"].title()

    print()
    log(f"  [{r['abbreviation']}/{code}] {r['name']}", "ui")
    log(f"      Credits:    {r['credits']}", "ui")
    log(f"      Status:     {status_str}", "ui")
    log(f"      Instructor: {r['instructor'] or '—'}", "ui")
    if r["status"] == ClassStatus.IN_PROGRESS.value:
        grade = class_running_grade(conn, r["id"])
        grade_str = format_grade_pct(grade) if grade is not None else "—"
        points = class_graded_points(conn, r["id"])
        points_str = f"  ({points[0]:g}/{points[1]:g} pts)" if points else ""
        log(f"      Grade:      {grade_str}{points_str}", "ui")
    elif r["status"] == ClassStatus.COMPLETED.value:
        log(f"      Final:      {r['final_grade'] or '—'}", "ui")
    # Planned / Registered / Withdrawn / Dropped: no grade row.
    if r["notes"]:
        log(f"      Notes:      {r['notes']}", "ui")
    if replaced:
        r_sem_disp = format_semester(r["r_semester_year"], r["r_semester_season"])
        r_sem = f"  ({r_sem_disp})" if r_sem_disp else ""
        r_code = format_class_code(r["r_subject_code"], r["r_course_number"])
        log(
            f"      Replaced by: [{r['r_abbreviation']}/{r_code}] "
            f"{r['r_name']}{r_sem}",
            "ui",
        )
    # Per ADR-042: surface the transfer link when set.
    try:
        t_abbr = r["t_abbreviation"]
    except (IndexError, KeyError):
        t_abbr = None
    if t_abbr:
        log(f"      Transferred to: [{t_abbr}]", "ui")


def _picker_semester_sort_key(
    year: int | None, season: str | None
) -> tuple[int, int]:
    """Sort key for `pick_class` and `list_all_classes_browse` picker
    options. Mirrors the All Classes browse:
      (year, season) — chronological by year, then Spring < Summer <
                       Fall < Winter (1..4)
      (year, None)   — sorts AFTER that year's real seasons via
                       sentinel season-order = 5
      (None, *)      — sorts to the very end via (9999, 9)

    Distinct from `_semester_sort_key` which lumps year-only rows in
    with fully-null rows at the very end — `pick_class` and All Classes
    want the year-only intuition (MATH 115 from 2008 lands near Fall
    2008, not after Spring 2026).
    """
    if year is None:
        return (9999, 9)
    if season is None:
        return (year, 5)
    return (year, _SEASON_ORDER.get(season, 9))


def pick_class(
    conn: sqlite3.Connection,
    label: str = "Class",
    in_progress_only: bool = True,
    grading_modes: set[str] | None = None,
    statuses: set[str] | None = None,
    has_assignments: bool = False,
) -> int | None:
    """Prompt for a class and return its id, or None for no-matches / cancel.

    Auto-skips the prompt when only one class matches (the picker offers
    no Cancel option in that case — caller can no-op trivially if needed).
    Returns None either when there are no matches OR when the user picks
    the explicit "(Cancel)" option (post 2026-04-29 follow-up). Callers
    should treat None as "user backed out, do nothing."

    Per 2026-04-29: rows are ordered chronologically by semester (oldest
    first), matching the All Classes browse direction, including the
    year-only sentinel that places MATH 115 (2008, no season) right after
    Fall 2008 instead of at the very end. Within a semester, school /
    subject / course-number / name as tiebreakers.

    `grading_modes`, if given, restricts the candidate set to classes whose
    `grading_mode` is in the set — used by Manage Categories to show only
    weighted classes.

    `statuses`, if given, restricts to classes whose `status` is in the set
    — used by the Planned & Registered submenu (per ADR-037) to scope its
    pickers. If `statuses` is given, `in_progress_only` is ignored (the
    caller is taking control of status filtering).

    `has_assignments`, if True, restricts to classes with at least one
    assignment row — used by View Assignments so the picker doesn't waste
    the user's time offering empty classes.
    """
    clauses: list[str] = []
    params: list[object] = []
    if statuses is not None:
        placeholders = ",".join("?" * len(statuses))
        clauses.append(f"c.status IN ({placeholders})")
        params.extend(statuses)
    elif in_progress_only:
        clauses.append("c.status = 'in_progress'")
    if grading_modes is not None:
        placeholders = ",".join("?" * len(grading_modes))
        clauses.append(f"c.grading_mode IN ({placeholders})")
        params.extend(grading_modes)
    if has_assignments:
        clauses.append(
            "EXISTS (SELECT 1 FROM assignments a WHERE a.class_id = c.id)"
        )
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.status, c.semester_year, c.semester_season,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        {where}
        """,
        params,
    ).fetchall()
    if not rows:
        return None
    rows = sorted(
        rows,
        key=lambda r: (
            _picker_semester_sort_key(r["semester_year"], r["semester_season"]),
            r["abbreviation"] or "",
            r["subject_code"] or "",
            r["course_number"] or "",
            r["name"] or "",
        ),
    )
    if len(rows) == 1:
        return rows[0]["id"]
    options: list[tuple[object, str]] = []
    for r in rows:
        sem = format_semester(r["semester_year"], r["semester_season"])
        sem_part = f" — {sem}" if sem else ""
        status_part = "" if r["status"] == "in_progress" else f"  ({r['status']})"
        options.append(
            (
                r["id"],
                f"[{r['abbreviation']}/"
                f"{format_class_code(r['subject_code'], r['course_number'])}] "
                f"{r['name']}{status_part}{sem_part}",
            )
        )
    options.append((None, "(Cancel)"))
    return prompt_pick(label, options)  # type: ignore[return-value]


def delete_class_flow(conn: sqlite3.Connection) -> None:
    """Pick a class (current OR past), confirm, and DELETE.

    Cascade: per the schema's `ON DELETE CASCADE` on FKs, this also wipes the
    class's categories and assignments. The user is warned of that explicitly.
    """
    log("Entering delete_class_flow", "tracking")
    print()
    log("--- Delete Class ---", "ui")
    # Per 2026-04-29 polish round 3: two-step semester → class flow,
    # mirroring All Classes browse. Easier to navigate than a flat
    # alphabetized list of every class in the DB.
    pick = _pick_semester(conn, label="Pick semester (or back)")
    if pick is None:
        return
    sem_year, sem_season = pick
    class_id = _pick_class_in_semester(
        conn, year=sem_year, season=sem_season, label="Class to delete"
    )
    if class_id is None:
        return

    summary = conn.execute(
        f"""
        SELECT c.name, c.status, s.abbreviation,
               subj.code AS subject_code, cc.course_number,
               (SELECT COUNT(*) FROM assignments WHERE class_id = c.id) AS n_assignments,
               (SELECT COUNT(*) FROM categories  WHERE class_id = c.id) AS n_categories
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()

    code = format_class_code(summary["subject_code"], summary["course_number"])
    log(
        f"Selected: [{summary['abbreviation']}/{code}] {summary['name']}  "
        f"({summary['status']})",
        "ui",
    )
    log(
        f"This will permanently delete the class AND its "
        f"{summary['n_assignments']} assignment(s) AND "
        f"{summary['n_categories']} category/categories.",
        "warning",
    )
    if not prompt_yes_no("Are you sure?", default=False):
        log("Cancelled.", "info")
        return

    with conn:
        conn.execute("DELETE FROM classes WHERE id = ?", (class_id,))
    log(f"DELETE classes id={class_id} (cascaded)", "debug")
    log(f"Deleted [{summary['abbreviation']}/{code}] {summary['name']}.", "success")


def edit_class_flow(conn: sqlite3.Connection) -> None:
    """Edit fields on an existing class. Status changes go through end_class_flow
    (Current → Past) or the ADR-037 transition flows (Planned → Registered → Current).

    Each prompt shows the current value; pressing Enter keeps it. For optional
    fields, '-' clears the value. grading_mode change is gated behind a
    yes/no and shows a warning when assignments already exist (existing rows
    keep their data but become orphans in the new mode until recategorized).
    """
    log("Entering edit_class_flow", "tracking")
    print()
    log("--- Edit Class ---", "ui")
    # Per 2026-04-29 polish round 3: two-step semester → class flow,
    # mirroring All Classes browse. Easier to navigate than a flat
    # alphabetized list of every class in the DB.
    pick = _pick_semester(conn, label="Pick semester (or back)")
    if pick is None:
        return
    sem_year, sem_season = pick
    class_id = _pick_class_in_semester(
        conn, year=sem_year, season=sem_season, label="Class to edit"
    )
    if class_id is None:
        return
    _edit_class_by_id(conn, class_id)


def _edit_class_by_id(conn: sqlite3.Connection, class_id: int) -> None:
    """Edit a specific class by id. Factored out of `edit_class_flow` so the
    Planned & Registered submenu (per ADR-037) can reuse the same field-edit
    machinery with its own scoped picker.

    Per ADR-037: when the class's status is Planned or Registered, the
    semester is required (schema CHECK). If the user attempts to clear it
    here, the prompt re-asks until they provide a real value or keep the
    existing one — a friendlier UX than letting the UPDATE fail with a
    constraint error.
    """
    current = conn.execute(
        f"""
        SELECT c.name, c.semester_year, c.semester_season, c.credits, c.notes,
               c.instructor, c.grading_mode, c.status, c.school_id,
               c.catalog_course_id,
               subj.code AS subject_code, cc.course_number
        FROM classes c
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()

    print()
    log("Press Enter to keep the current value for any field.", "info")
    log("For optional fields, '-' clears the value.", "info")
    # Code is read-only here (per ADR-034) — it's the catalog link's identity.
    # To change a class's subject/course_number, use Reconcile (My Classes >
    # Reconcile with Catalog) to re-link to a different catalog row.
    code = format_class_code(current["subject_code"], current["course_number"])
    log(f"  Code:               {code}  (re-link via Reconcile to change)", "ui")

    log(f"  Current name:       {current['name']}", "ui")
    new_name = log_input("New name: ").strip() or current["name"]

    log(f"  Current credits:    {current['credits']}", "ui")
    new_credits = _prompt_int_keep("New credits", current["credits"], minimum=0)

    semester_required = current["status"] in ClassStatus.future_values()
    while True:
        new_semester_year, new_semester_season = _prompt_semester(
            current["semester_year"], current["semester_season"]
        )
        if semester_required and (
            new_semester_year is None or new_semester_season is None
        ):
            log(
                f"{current['status'].title()} classes require a semester (year + season). "
                "Please provide both, or press Enter on each prompt to keep the current value.",
                "warning",
            )
            continue
        break

    new_instructor = _prompt_optional_keep("Instructor / Professor", current["instructor"])
    new_notes = _prompt_optional_keep("Notes", current["notes"])

    new_grading_mode = current["grading_mode"]
    log(f"  Current grading mode: {current['grading_mode']}", "ui")
    if prompt_yes_no("Change grading mode?", default=False):
        n_assignments = conn.execute(
            "SELECT COUNT(*) FROM assignments WHERE class_id = ?", (class_id,)
        ).fetchone()[0]
        if n_assignments:
            log(
                f"This class has {n_assignments} assignment(s). Switching modes "
                "doesn't touch them — they keep their points and category links. "
                "If switching to a weighted mode and they have no category yet, "
                "they'll be excluded from the running grade until you assign one.",
                "warning",
            )
        new_grading_mode = prompt_pick(
            "New grading mode",
            [
                (GradingMode.RAW_POINTS.value, "Raw points (sum earned / sum possible)"),
                (GradingMode.WEIGHTED_EQUAL.value, "Weighted — each assignment counts equally within its category"),
                (GradingMode.WEIGHTED_POINTS.value, "Weighted — sum of points within each category"),
            ],
        )

    with conn:
        conn.execute(
            """
            UPDATE classes
            SET name = ?, credits = ?, semester_year = ?, semester_season = ?,
                instructor = ?, notes = ?, grading_mode = ?
            WHERE id = ?
            """,
            (
                new_name,
                new_credits,
                new_semester_year,
                new_semester_season,
                new_instructor,
                new_notes,
                new_grading_mode,
                class_id,
            ),
        )
    log(
        f"UPDATE classes id={class_id}: grading_mode={new_grading_mode}, "
        f"instructor={new_instructor!r}",
        "debug",
    )

    # If they switched into a weighted mode and there are no categories yet,
    # offer to define them inline (same UX as add_class_flow).
    if (
        new_grading_mode in GradingMode.weighted_values()
        and current["grading_mode"] != new_grading_mode
    ):
        n_cats = conn.execute(
            "SELECT COUNT(*) FROM categories WHERE class_id = ?", (class_id,)
        ).fetchone()[0]
        if n_cats == 0:
            log("New mode is weighted and this class has no categories yet.", "info")
            if prompt_yes_no("Define categories now?", default=True):
                define_categories_inline(conn, class_id)

    print()
    log("Class updated.", "success")


def end_class_flow(conn: sqlite3.Connection) -> None:
    """Transition a current class to completed / withdrawn / dropped.

    Per ADR-022, completion requires every assignment to be graded — the
    flow shows the list of ungraded assignments and refuses if any remain.
    On `completed`, the running grade is shown and the user is prompted for
    the corresponding final letter grade per their school's grade scale.
    """
    log("Entering end_class_flow", "tracking")
    print()
    log("--- End Class ---", "ui")
    class_id = pick_class(conn, in_progress_only=True, label="Class to end")
    if class_id is None:
        log("(No current classes.)", "info")
        return

    current = conn.execute(
        f"""
        SELECT c.name, c.school_id,
               subj.code AS subject_code, cc.course_number
        FROM classes c
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    code = format_class_code(current["subject_code"], current["course_number"])
    log(
        f"Selected: [{code}] {current['name']}",
        "ui",
    )

    outcome = prompt_pick(
        "Outcome",
        [
            (ClassStatus.COMPLETED.value, "Completed (with a final grade)"),
            (ClassStatus.WITHDRAWN.value, "Withdrawn (W/WW — excluded from GPA)"),
            (ClassStatus.DROPPED.value, "Dropped (excluded from GPA)"),
        ],
    )

    final_grade: str | None = None
    if outcome == ClassStatus.COMPLETED.value:
        ungraded = conn.execute(
            """
            SELECT name, status FROM assignments
            WHERE class_id = ? AND points_earned IS NULL
            ORDER BY due_date ASC
            """,
            (class_id,),
        ).fetchall()
        if ungraded:
            log(
                f"Cannot complete this class — {len(ungraded)} assignment(s) "
                "still ungraded. Grade them all first (Assignments > Add Grade) "
                "and try again. Ungraded:",
                "warning",
            )
            for r in ungraded:
                log(f"  - {r['name']}  ({r['status']})", "ui")
            return

        running = class_running_grade(conn, class_id)
        if running is None:
            log(
                "No running grade is computable for this class — likely no graded "
                "assignments. Add some grades first.",
                "warning",
            )
            return
        log(f"Final running grade: {format_grade_pct(running)}", "info")
        final_grade = _prompt_letter_grade(conn, current["school_id"])

    with conn:
        conn.execute(
            "UPDATE classes SET status = ?, final_grade = ? WHERE id = ?",
            (outcome, final_grade, class_id),
        )
    log(
        f"UPDATE classes id={class_id}: status={outcome}, final_grade={final_grade!r}",
        "debug",
    )
    print()
    if final_grade:
        log(
            f"[{code}] {current['name']} marked {outcome} with final grade {final_grade}.",
            "success",
        )
    else:
        log(f"[{code}] {current['name']} marked {outcome}.", "success")


# --- Planned & Registered submenu (per ADR-037) -----------------------------

def view_planned_and_registered_classes(conn: sqlite3.Connection) -> None:
    """Read-only listing of all Planned + Registered classes, grouped first
    by status (Registered before Planned — sooner first), then by semester
    chronologically within each status. Multi-line block format matches
    Current / Past Classes for visual consistency.
    """
    log("Entering view_planned_and_registered_classes", "tracking")
    rows = conn.execute(
        f"""
        SELECT c.id, c.name, c.credits, c.instructor, c.notes, c.status,
               c.semester_year, c.semester_season,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.status IN ('planned', 'registered')
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """
    ).fetchall()
    log(f"Fetched {len(rows)} planned/registered class(es)", "debug")
    print()
    log("--- Planned & Registered Classes ---", "ui")
    if not rows:
        log("(None yet. Add one via My Classes > Add New Class with status Registered or Planned.)", "info")
        return

    # Two status groups, Registered first (sooner / more concrete commitment).
    for status, header in (
        ("registered", "Registered"),
        ("planned", "Planned"),
    ):
        bucket = [r for r in rows if r["status"] == status]
        if not bucket:
            continue
        # Group within this status by semester display string.
        by_sem: dict[str | None, list[sqlite3.Row]] = {}
        for r in bucket:
            sem_disp = format_semester(r["semester_year"], r["semester_season"])
            by_sem.setdefault(sem_disp, []).append(r)
        # Sort semesters chronologically (NULL last — shouldn't happen for
        # planned/registered per the schema CHECK, but defensive).
        def _bucket_key(disp: str | None) -> tuple[int, int]:
            if disp is None:
                return (9999, 9)
            first = by_sem[disp][0]
            return _semester_sort_key(first["semester_year"], first["semester_season"])

        sems = sorted([s for s in by_sem if s is not None], key=_bucket_key)
        if None in by_sem:
            sems.append(None)

        print()
        log(f"=== {header} ===", "ui")
        for sem in sems:
            print()
            log(sem if sem is not None else "(no semester)", "ui")
            for r in by_sem[sem]:
                code = format_class_code(r["subject_code"], r["course_number"])
                print()
                log(f"  [{r['abbreviation']}/{code}] {r['name']}", "ui")
                log(f"      Credits:    {r['credits']}", "ui")
                log(f"      Instructor: {r['instructor'] or '—'}", "ui")
                if r["notes"]:
                    log(f"      Notes:      {r['notes']}", "ui")


def edit_future_class_flow(conn: sqlite3.Connection) -> None:
    """Edit a Planned or Registered class. Same field-edit UX as the
    standard Edit Class flow, scoped via the picker to future statuses only
    — keeps this submenu's actions targeted at the right cohort.
    """
    log("Entering edit_future_class_flow", "tracking")
    print()
    log("--- Edit Planned / Registered Class ---", "ui")
    class_id = pick_class(
        conn,
        label="Class to edit",
        statuses=ClassStatus.future_values(),
    )
    if class_id is None:
        log("(No planned or registered classes yet.)", "info")
        return
    _edit_class_by_id(conn, class_id)


def delete_future_class_flow(conn: sqlite3.Connection) -> None:
    """Delete a Planned or Registered class. Future-status classes shouldn't
    have assignments / categories / grades attached, so the cascade-warning
    that the standard Delete Class flow emits doesn't apply here in
    practice — but the cascade machinery still runs in case any orphan rows
    snuck in.
    """
    log("Entering delete_future_class_flow", "tracking")
    print()
    log("--- Delete Planned / Registered Class ---", "ui")
    class_id = pick_class(
        conn,
        label="Class to delete",
        statuses=ClassStatus.future_values(),
    )
    if class_id is None:
        log("(No planned or registered classes to delete.)", "info")
        return
    summary = conn.execute(
        f"""
        SELECT c.name, c.status, c.semester_year, c.semester_season,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    code = format_class_code(summary["subject_code"], summary["course_number"])
    sem_disp = format_semester(summary["semester_year"], summary["semester_season"])
    log(
        f"Selected: [{summary['abbreviation']}/{code}] {summary['name']}  "
        f"({summary['status']}, {sem_disp})",
        "ui",
    )
    if not prompt_yes_no("Delete this class?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM classes WHERE id = ?", (class_id,))
    log(f"DELETE classes id={class_id} (planned/registered)", "debug")
    log(f"Deleted [{summary['abbreviation']}/{code}] {summary['name']}.", "success")


def transition_planned_to_registered_flow(conn: sqlite3.Connection) -> None:
    """Move a Planned class to Registered.

    Per ADR-037: simplest of the transition flows — no field changes, just
    a status flip. The class's semester is required to remain populated
    (enforced by schema CHECK; preserved here naturally since we only
    UPDATE status).
    """
    log("Entering transition_planned_to_registered_flow", "tracking")
    print()
    log("--- Mark Planned Class as Registered ---", "ui")
    class_id = pick_class(
        conn,
        label="Planned class to mark Registered",
        statuses={ClassStatus.PLANNED.value},
    )
    if class_id is None:
        log("(No planned classes to transition.)", "info")
        return
    summary = conn.execute(
        f"""
        SELECT c.name, c.semester_year, c.semester_season,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    code = format_class_code(summary["subject_code"], summary["course_number"])
    sem_disp = format_semester(summary["semester_year"], summary["semester_season"])
    log(
        f"Selected: [{summary['abbreviation']}/{code}] {summary['name']}  ({sem_disp})",
        "ui",
    )
    if not prompt_yes_no("Mark this class Registered?", default=True):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute(
            "UPDATE classes SET status = 'registered' WHERE id = ?", (class_id,)
        )
    log(f"UPDATE classes id={class_id}: status=registered", "debug")
    log(
        f"[{summary['abbreviation']}/{code}] {summary['name']} marked Registered.",
        "success",
    )


def transition_registered_to_current_flow(conn: sqlite3.Connection) -> None:
    """Move a Registered class to Current (in_progress).

    Per ADR-037: this is when grading_mode actually starts mattering —
    Registered classes carry a `raw_points` placeholder from add-time, but
    the real syllabus is in the user's hands now. Prompt for grading_mode
    here, and offer the inline-categories prompt for weighted modes (same
    UX as add_class_flow).
    """
    log("Entering transition_registered_to_current_flow", "tracking")
    print()
    log("--- Mark Registered Class as Current ---", "ui")
    class_id = pick_class(
        conn,
        label="Registered class to mark Current",
        statuses={ClassStatus.REGISTERED.value},
    )
    if class_id is None:
        log("(No registered classes to transition.)", "info")
        return
    summary = conn.execute(
        f"""
        SELECT c.name, c.semester_year, c.semester_season,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id = ?
        """,
        (class_id,),
    ).fetchone()
    code = format_class_code(summary["subject_code"], summary["course_number"])
    sem_disp = format_semester(summary["semester_year"], summary["semester_season"])
    log(
        f"Selected: [{summary['abbreviation']}/{code}] {summary['name']}  ({sem_disp})",
        "ui",
    )

    grading_mode = prompt_pick(
        "Grading mode (now that the class is starting)",
        [
            (GradingMode.RAW_POINTS.value, "Raw points (sum earned / sum possible)"),
            (
                GradingMode.WEIGHTED_EQUAL.value,
                "Weighted categories — each assignment counts equally within its category",
            ),
            (
                GradingMode.WEIGHTED_POINTS.value,
                "Weighted categories — sum of points within each category",
            ),
        ],
    )

    with conn:
        conn.execute(
            "UPDATE classes SET status = 'in_progress', grading_mode = ? WHERE id = ?",
            (grading_mode, class_id),
        )
    log(
        f"UPDATE classes id={class_id}: status=in_progress, grading_mode={grading_mode}",
        "debug",
    )
    log(
        f"[{summary['abbreviation']}/{code}] {summary['name']} marked Current.",
        "success",
    )

    if grading_mode in GradingMode.weighted_values():
        define_categories_inline(conn, class_id)


def _prompt_int_keep(label: str, current: int, minimum: int | None = None) -> int:
    while True:
        s = log_input(f"{label} (blank = keep): ").strip()
        if not s:
            return current
        try:
            n = int(s)
        except ValueError:
            log("  (must be an integer, or blank)", "warning")
            continue
        if minimum is not None and n < minimum:
            log(f"  (must be >= {minimum})", "warning")
            continue
        return n


def _prompt_optional_keep(label: str, current: str | None) -> str | None:
    """Optional-string prompt: blank = keep current, '-' = clear."""
    display = current if current else "(none)"
    log(f"  Current {label.lower()}: {display}", "ui")
    s = log_input(f"New {label.lower()} (blank = keep, '-' = clear): ").strip()
    if not s:
        return current
    if s == "-":
        return None
    return s


def repeat_class_flow(conn: sqlite3.Connection) -> None:
    """Mark a past class as repeated by a more recent one (sets `replaced_by_class_id`).

    Per ADR-007: original row stays for transcript accuracy but is excluded
    from GPA; the replacement carries the GPA-counting grade.

    Original picker: past classes (status IN completed/withdrawn/dropped) that
    aren't already marked replaced. Replacement picker: any class except the
    original AND not itself already marked as a replaced original.
    """
    log("Entering repeat_class_flow", "tracking")
    print()
    log("--- Mark Class as Repeated ---", "ui")

    originals = conn.execute(
        f"""
        SELECT c.id, c.name, c.semester_year, c.semester_season,
               c.final_grade, c.status,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.status IN ('completed', 'withdrawn', 'dropped')
          AND c.replaced_by_class_id IS NULL
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """
    ).fetchall()
    if not originals:
        log("(No eligible past classes to mark as repeated.)", "info")
        return
    original_id = prompt_pick(
        "Original class (the one being repeated)",
        [
            (
                r["id"],
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}  "
                f"({format_semester(r['semester_year'], r['semester_season']) or 'no sem'}, {r['status']}"
                + (f", final {r['final_grade']}" if r["final_grade"] else "")
                + ")",
            )
            for r in originals
        ],
    )

    replacements = conn.execute(
        f"""
        SELECT c.id, c.name, c.semester_year, c.semester_season, c.status,
               s.abbreviation, subj.code AS subject_code, cc.course_number
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        {_CLASS_DISPLAY_JOIN}
        WHERE c.id != ?
          AND c.replaced_by_class_id IS NULL
        ORDER BY s.abbreviation, subj.code, cc.course_number
        """,
        (original_id,),
    ).fetchall()
    if not replacements:
        log("(No other classes available to use as the replacement.)", "info")
        return
    replacement_id = prompt_pick(
        "Replacement class (the retake)",
        [
            (
                r["id"],
                f"[{r['abbreviation']}/{format_class_code(r['subject_code'], r['course_number'])}] {r['name']}  "
                f"({format_semester(r['semester_year'], r['semester_season']) or 'no sem'}, {r['status']})",
            )
            for r in replacements
        ],
    )

    orig = next(r for r in originals if r["id"] == original_id)
    repl = next(r for r in replacements if r["id"] == replacement_id)
    print()
    log(
        f"Original:    [{orig['abbreviation']}/{format_class_code(orig['subject_code'], orig['course_number'])}] {orig['name']}  "
        f"({format_semester(orig['semester_year'], orig['semester_season']) or 'no sem'}, {orig['status']}"
        + (f", final {orig['final_grade']}" if orig["final_grade"] else "")
        + ")",
        "ui",
    )
    log(
        f"Replacement: [{repl['abbreviation']}/{format_class_code(repl['subject_code'], repl['course_number'])}] {repl['name']}  "
        f"({format_semester(repl['semester_year'], repl['semester_season']) or 'no sem'}, {repl['status']})",
        "ui",
    )
    log(
        "After this, the original stays in your records for transcript accuracy "
        "but is excluded from GPA. The replacement carries the GPA grade.",
        "info",
    )
    if not prompt_yes_no("Confirm this link?", default=False):
        log("Cancelled.", "info")
        return

    with conn:
        conn.execute(
            "UPDATE classes SET replaced_by_class_id = ? WHERE id = ?",
            (replacement_id, original_id),
        )
    log(
        f"UPDATE classes id={original_id}: replaced_by_class_id={replacement_id}",
        "debug",
    )
    log("Linked.", "success")


def _prompt_letter_grade(conn: sqlite3.Connection, school_id: int) -> str:
    # Per ADR-043: NULL gpa_points (non-GPA codes — CR / P / I / W / AU /
    # NC) sort AFTER all numeric points. Without `gpa_points IS NULL` as
    # the primary order key, SQLite's default NULL ordering is undefined
    # and CR/P/etc. could appear before A.
    letters = [
        r["letter"]
        for r in conn.execute(
            """
            SELECT e.letter
            FROM grade_scale_entries e
            JOIN schools s ON s.grade_scale_id = e.scale_id
            WHERE s.id = ?
            ORDER BY e.gpa_points IS NULL, e.gpa_points DESC, e.letter
            """,
            (school_id,),
        ).fetchall()
    ]
    while True:
        s = log_input(f"Final grade ({'/'.join(letters)}): ").strip().upper()
        if s in letters:
            return s
        log(f"  (must be one of: {', '.join(letters)})", "warning")

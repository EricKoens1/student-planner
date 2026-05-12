"""Per-school course catalog CRUD + interactive prereq/coreq builder.

Per ADR-030 (supersedes the JSON-file approach in ADR-011): the catalog is
the source of truth for what a school *offers* (distinct from `classes`,
which is what the user has *taken*). Each course has a subject (FK to
`subjects`), a course_number, name, credits range (min/max — equal for
fixed-credit), optional description, and optional prereq + coreq trees.

Prereq/coreq storage (JSON in TEXT column):
  - null            → no requirement
  - integer (id)    → single course required (bare id, no wrapper)
  - {"course": id, "concurrent": true}
                    → single course required, but may be taken in the SAME
                      semester as the dependent class (per ADR-038).
                      Prereq-only — coreqs are concurrent by definition.
                      The bare-int form is equivalent to concurrent=false.
  - {"and": [...]}  → all listed items required
  - {"or":  [...]}  → at least one listed item required
  - lists may contain bare ints, concurrent-leaf objects, OR exactly one
    nested {"and"|"or": [...]} (max two levels deep — if a real catalog
    wording needs more, drop to `prereqs_text` or `coreqs_text` free-text
    fallback)

References are integer course_catalog.id values, NOT course-code strings —
this keeps prereq trees rename-safe (changing CSC's subject code or a
course_number doesn't break the references).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from color_logger import log, log_input

from student_planner._prompt import (
    prompt_optional,
    prompt_pick,
    prompt_required,
    prompt_yes_no,
)
from student_planner import subjects as subjects_mod


# --- public flows ------------------------------------------------------------

def manage_catalog_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Top-level catalog menu for one school."""
    log("Entering manage_catalog_flow", "tracking")
    while True:
        print()
        log("--- Manage Catalog ---", "ui")
        log("  1. List Catalog", "menu")
        log("  2. Add Course", "menu")
        log("  3. Edit Course", "menu")
        log("  4. Delete Course", "menu")
        log("  5. Manage Subjects", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                list_catalog(conn, school_id)
            case "2":
                add_course_flow(conn, school_id)
            case "3":
                edit_course_flow(conn, school_id)
            case "4":
                delete_course_flow(conn, school_id)
            case "5":
                subjects_mod.manage_subjects_flow(conn, school_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def list_catalog(conn: sqlite3.Connection, school_id: int) -> None:
    """Browse the catalog: Subject → Range (100-level bucket) → Course → Detail.

    Per ADR-032: a flat dump of every course is unusable at the scale a real
    catalog reaches (500+ courses across 30+ subjects). The browse flow
    suppresses empty buckets at every level — only subjects with courses
    appear, and within a subject only ranges with courses appear. At the
    leaf, picking a course shows its full detail (description, prereq tree,
    coreq tree). Read-only — Edit Course remains the separate flow.
    """
    log("Entering list_catalog", "tracking")
    while True:
        subjects_with_counts = _fetch_populated_subjects(conn, school_id)
        print()
        log("--- Browse Catalog ---", "ui")
        if not subjects_with_counts:
            log("(No courses in this catalog yet.)", "info")
            return
        for i, r in enumerate(subjects_with_counts, start=1):
            log(
                f"  {i}. {r['code']} ({r['n']} course{'s' if r['n'] != 1 else ''})",
                "menu",
            )
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        if choice == "0":
            return
        try:
            idx = int(choice)
        except ValueError:
            log("  (enter a number)", "warning")
            continue
        if not (1 <= idx <= len(subjects_with_counts)):
            log("  (out of range)", "warning")
            continue
        subject = subjects_with_counts[idx - 1]
        _browse_subject_ranges(conn, subject["id"], subject["code"])


def _browse_subject_ranges(
    conn: sqlite3.Connection, subject_id: int, subject_code: str
) -> None:
    """Range-level menu: shows only the 100-level buckets that contain courses
    for this subject. Buckets are derived from the leading integer of each
    course_number; courses whose number doesn't start with a digit are skipped
    entirely (no "Other" bucket — those are catalog-entry typos to fix via
    Edit Course)."""
    while True:
        buckets = _fetch_populated_ranges(conn, subject_id)
        print()
        log(f"--- {subject_code} ---", "ui")
        if not buckets:
            # No courses at all (catalog ought to have at least one given the
            # `_fetch_populated_subjects` filter, but be defensive).
            log("(No courses in this subject.)", "info")
            return
        for i, b in enumerate(buckets, start=1):
            label = _format_bucket_label(b["bucket"])
            log(
                f"  {i}. {label} ({b['n']} course{'s' if b['n'] != 1 else ''})",
                "menu",
            )
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        if choice == "0":
            return
        try:
            idx = int(choice)
        except ValueError:
            log("  (enter a number)", "warning")
            continue
        if not (1 <= idx <= len(buckets)):
            log("  (out of range)", "warning")
            continue
        bucket = buckets[idx - 1]
        _browse_courses_in_range(
            conn, subject_id, subject_code, bucket["bucket"]
        )


def _browse_courses_in_range(
    conn: sqlite3.Connection,
    subject_id: int,
    subject_code: str,
    bucket,
) -> None:
    """Course-list menu: shows every course in a (subject, bucket) pair.

    `bucket` is either a numeric value from `_fetch_populated_ranges` (an
    int like 100, 200, etc.) or the OTHER_BUCKET sentinel string.
    Picking one shows its detail."""
    while True:
        courses = _fetch_courses_in_range(conn, subject_id, bucket)
        print()
        log(f"--- {subject_code} · {_format_bucket_label(bucket)} ---", "ui")
        if not courses:
            # Possible if every course in the range was deleted while the user
            # was navigating; bail rather than show an empty menu.
            log("(No courses in this range.)", "info")
            return
        for i, c in enumerate(courses, start=1):
            log(
                f"  {i}. {subject_code} {c['course_number']}: {c['name']}  "
                f"({_format_credits(c['credits_min'], c['credits_max'])})",
                "menu",
            )
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        if choice == "0":
            return
        try:
            idx = int(choice)
        except ValueError:
            log("  (enter a number)", "warning")
            continue
        if not (1 <= idx <= len(courses)):
            log("  (out of range)", "warning")
            continue
        _show_course_detail(conn, courses[idx - 1]["id"])


def _show_course_detail(conn: sqlite3.Connection, course_id: int) -> None:
    """Read-only detail view: name + credits + description + prereqs + coreqs."""
    row = conn.execute(
        """
        SELECT cc.course_number, cc.name, cc.credits_min, cc.credits_max,
               cc.description, cc.prereqs_json, cc.prereqs_text,
               cc.coreqs_json, cc.coreqs_text, s.code AS subject_code
        FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.id = ?
        """,
        (course_id,),
    ).fetchone()
    if row is None:
        log("(Course no longer exists.)", "warning")
        return
    print()
    log(f"{row['subject_code']} {row['course_number']}: {row['name']}", "ui")
    log(f"  Credits: {_format_credits(row['credits_min'], row['credits_max'])}", "ui")
    if row["description"]:
        log(f"  Description: {row['description']}", "ui")
    log(
        f"  Prerequisites: {_format_requirement(conn, row['prereqs_json'], row['prereqs_text'])}",
        "ui",
    )
    log(
        f"  Corequisites: {_format_requirement(conn, row['coreqs_json'], row['coreqs_text'])}",
        "ui",
    )
    log_input("(Press Enter to go back)")


# --- browse helpers ---------------------------------------------------------

def _leading_int(course_number: str) -> int | None:
    """Parse the leading integer from a course_number string.

    Examples (per ADR-032):
      "101"   → 101
      "101L"  → 101
      "1010"  → 1010
      "260W"  → 260
      "DEV90" → None  (no leading digit)
      ""      → None
    """
    s = course_number.strip()
    digits = []
    for ch in s:
        if ch.isdigit():
            digits.append(ch)
        else:
            break
    if not digits:
        return None
    return int("".join(digits))


# Threshold for the "is this really a course number?" warn-and-confirm gate.
# 6 chars covers the longest legitimate format we've seen ("1010CL", "211LW",
# etc.). Anything longer is almost certainly the user typing the course name
# into the wrong prompt — surface a confirmation before letting it through.
_COURSE_NUMBER_MAX_REASONABLE_LEN = 6


def _looks_like_course_number(course_number: str) -> bool:
    """Heuristic gate: does this string plausibly look like a course number?

    Returns False if either:
      - length exceeds `_COURSE_NUMBER_MAX_REASONABLE_LEN`, OR
      - the input contains no digits at all (typical name-typed-into-number-
        prompt failure mode looks like 'Advanced Income Tax').

    Real course numbers virtually always have at least one digit and stay
    short. This isn't a hard validator — the prompt warns and asks for
    confirmation rather than rejecting outright, since some catalogs really
    do have weird codes.
    """
    s = course_number.strip()
    if len(s) > _COURSE_NUMBER_MAX_REASONABLE_LEN:
        return False
    if not any(ch.isdigit() for ch in s):
        return False
    return True


def prompt_course_number(label: str = "Course number (e.g., '260', '101L')") -> str:
    """Prompt for a course number, with a warn-and-confirm gate for inputs
    that don't look like course numbers.

    Surfaces the typical "user typed the course name into the number prompt"
    mistake (e.g., 'Advanced Income Tax' as the number for what should have
    been '431'). The user can confirm to override (real edge cases like
    'DEV90' or unusually long lab codes) or decline to re-enter.

    Public so the inline stub-create path in `classes.add_class_flow` can
    reuse the same gate without re-implementing it.
    """
    while True:
        course_number = prompt_required(label)
        if _looks_like_course_number(course_number):
            return course_number
        log(
            f"  '{course_number}' doesn't look like a course number "
            f"(too long or no digits). Did you mean to type something like "
            f"'431' or '101L' instead?",
            "warning",
        )
        if prompt_yes_no("Use this value anyway?", default=False):
            return course_number
        log("  OK, try again.", "info")


def _fetch_populated_subjects(
    conn: sqlite3.Connection, school_id: int
) -> list[sqlite3.Row]:
    """Subjects with at least one course. Same shape used elsewhere in catalog
    pickers — kept here so the browse flow stays self-contained."""
    return conn.execute(
        """
        SELECT s.id, s.code, COUNT(cc.id) AS n
        FROM subjects s
        JOIN course_catalog cc ON cc.subject_id = s.id
        WHERE s.school_id = ?
        GROUP BY s.id
        ORDER BY s.code
        """,
        (school_id,),
    ).fetchall()


# Sentinel bucket value for course_numbers without a leading digit. Surfaces
# them in the "Other (non-numeric)" bucket in browse / edit / delete pickers
# so they remain reachable for repair (otherwise a typo'd row becomes
# invisible). Using a string keeps it from colliding with any real int bucket.
OTHER_BUCKET = "OTHER"


def _format_bucket_label(bucket) -> str:
    """Render a bucket value as a menu label.

    Numeric buckets render as "100-Level" / "200-Level" etc. The OTHER_BUCKET
    sentinel renders as "Other (non-numeric)" so the user sees it's not a
    real range.
    """
    if bucket == OTHER_BUCKET:
        return "Other (non-numeric)"
    return f"{bucket}-Level"


def _fetch_populated_ranges(
    conn: sqlite3.Connection, subject_id: int
) -> list[dict]:
    """Return list of {bucket, n} dicts for the buckets that have at least one
    course in this subject. Numeric buckets sorted ascending; the "Other"
    bucket (non-numeric course_numbers) appended last when present.

    Bucket math: leading-digits-as-int, then (n // 100) * 100. Course numbers
    without a leading digit go into the OTHER_BUCKET sentinel so they're
    findable via Edit Course / Delete Course rather than silently invisible.
    """
    rows = conn.execute(
        "SELECT id, course_number FROM course_catalog WHERE subject_id = ?",
        (subject_id,),
    ).fetchall()
    counts: dict = {}
    other_count = 0
    for r in rows:
        n = _leading_int(r["course_number"])
        if n is None:
            other_count += 1
            continue
        bucket = (n // 100) * 100
        counts[bucket] = counts.get(bucket, 0) + 1
    result: list[dict] = [{"bucket": b, "n": counts[b]} for b in sorted(counts)]
    if other_count > 0:
        result.append({"bucket": OTHER_BUCKET, "n": other_count})
    return result


def _fetch_courses_in_range(
    conn: sqlite3.Connection, subject_id: int, bucket
) -> list[sqlite3.Row]:
    """Every course in a subject whose leading-int falls in [bucket, bucket+100),
    OR every course with a non-numeric course_number when `bucket == OTHER_BUCKET`.

    Numeric-bucket rows sort by leading-int then course_number lexicographically
    (so 101 comes before 101L). The Other bucket sorts by course_number alone
    since there's no numeric anchor.
    """
    rows = conn.execute(
        """
        SELECT id, course_number, name, credits_min, credits_max
        FROM course_catalog
        WHERE subject_id = ?
        """,
        (subject_id,),
    ).fetchall()
    matches: list[sqlite3.Row] = []
    if bucket == OTHER_BUCKET:
        for r in rows:
            if _leading_int(r["course_number"]) is None:
                matches.append(r)
        matches.sort(key=lambda r: r["course_number"])
        return matches
    for r in rows:
        n = _leading_int(r["course_number"])
        if n is None:
            continue
        if bucket <= n < bucket + 100:
            matches.append(r)
    matches.sort(
        key=lambda r: (_leading_int(r["course_number"]) or 0, r["course_number"])
    )
    return matches


def add_course_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Interactive add-course flow. Walks subject → number → name → credits →
    description → prereqs → coreqs."""
    log("Entering add_course_flow", "tracking")
    print()
    log("--- Add Course ---", "ui")

    subject_code = prompt_required("Subject code (e.g., 'CSC')")
    subject_id = subjects_mod.get_or_create_subject(conn, school_id, subject_code)
    if subject_id is None:
        log("Cancelled — subject not added.", "info")
        return

    course_number = prompt_course_number()
    # Pre-check uniqueness so we can fail fast before walking the rest of the flow.
    dup = conn.execute(
        """
        SELECT id FROM course_catalog
        WHERE school_id = ? AND subject_id = ? AND course_number = ?
        """,
        (school_id, subject_id, course_number),
    ).fetchone()
    if dup is not None:
        log(
            f"'{subject_code} {course_number}' already exists in this catalog. "
            "Use Edit Course to modify it.",
            "warning",
        )
        return

    name = prompt_required("Course name")
    credits_min, credits_max = _prompt_credits()
    description = prompt_optional("Description")

    prereq_result = _prompt_requirements(
        conn, school_id, label="Prerequisites", exclude_course_id=None,
        for_prereq=True,
    )
    if prereq_result is None:
        log("Cancelled.", "info")
        return
    prereqs_json, prereqs_text = prereq_result

    coreq_result = _prompt_requirements(
        conn, school_id, label="Corequisites", exclude_course_id=None
    )
    if coreq_result is None:
        log("Cancelled.", "info")
        return
    coreqs_json, coreqs_text = coreq_result

    with conn:
        cur = conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max, description,
                 prereqs_json, prereqs_text, coreqs_json, coreqs_text)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                school_id, subject_id, course_number, name,
                credits_min, credits_max, description,
                prereqs_json, prereqs_text, coreqs_json, coreqs_text,
            ),
        )
        new_course_id = cur.lastrowid
    log(
        f"INSERT course_catalog id={new_course_id}: "
        f"{subject_code} {course_number} — {name!r}, credits={credits_min}-{credits_max}",
        "debug",
    )
    log(f"Added {subject_code} {course_number} — {name}.", "success")

    # Symmetric coreq reverse-link prompt: if the new course has a single
    # course as its coreq, offer to set the reverse link on that course too.
    if coreqs_json:
        _maybe_add_reverse_coreq(conn, new_course_id, coreqs_json)


def edit_course_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Pick a course, walk every field with blank-to-keep prompts."""
    log("Entering edit_course_flow", "tracking")
    print()
    log("--- Edit Course ---", "ui")
    course_id = _pick_course(conn, school_id, label="Course to edit")
    if course_id is None:
        return
    current = conn.execute(
        """
        SELECT cc.id, cc.subject_id, cc.course_number, cc.name,
               cc.credits_min, cc.credits_max, cc.description,
               cc.prereqs_json, cc.prereqs_text,
               cc.coreqs_json, cc.coreqs_text,
               s.code AS subject_code
        FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.id = ?
        """,
        (course_id,),
    ).fetchone()

    print()
    log("Press Enter to keep the current value for any field.", "info")

    log(f"  Current course number: {current['course_number']}", "ui")
    new_number = log_input("New course number (blank = keep): ").strip() or current["course_number"]

    log(f"  Current name:          {current['name']}", "ui")
    new_name = log_input("New name (blank = keep): ").strip() or current["name"]

    log(f"  Current credits:       {_format_credits(current['credits_min'], current['credits_max'])}", "ui")
    if prompt_yes_no("Change credits?", default=False):
        new_min, new_max = _prompt_credits()
    else:
        new_min, new_max = current["credits_min"], current["credits_max"]

    desc_display = current["description"] if current["description"] else "(none)"
    log(f"  Current description:   {desc_display}", "ui")
    desc_input = log_input("New description (blank = keep, '-' = clear): ").strip()
    if desc_input == "":
        new_desc = current["description"]
    elif desc_input == "-":
        new_desc = None
    else:
        new_desc = desc_input

    log(f"  Current prereqs:       {_format_requirement(conn, current['prereqs_json'], current['prereqs_text'])}", "ui")
    if prompt_yes_no("Change prerequisites?", default=False):
        result = _prompt_requirements(
            conn, school_id, label="Prerequisites", exclude_course_id=course_id,
            for_prereq=True,
        )
        if result is None:
            log("Cancelled.", "info")
            return
        new_prereqs_json, new_prereqs_text = result
    else:
        new_prereqs_json = current["prereqs_json"]
        new_prereqs_text = current["prereqs_text"]

    log(f"  Current coreqs:        {_format_requirement(conn, current['coreqs_json'], current['coreqs_text'])}", "ui")
    if prompt_yes_no("Change corequisites?", default=False):
        result = _prompt_requirements(
            conn, school_id, label="Corequisites", exclude_course_id=course_id
        )
        if result is None:
            log("Cancelled.", "info")
            return
        new_coreqs_json, new_coreqs_text = result
        coreq_changed = True
    else:
        new_coreqs_json = current["coreqs_json"]
        new_coreqs_text = current["coreqs_text"]
        coreq_changed = False

    with conn:
        conn.execute(
            """
            UPDATE course_catalog
            SET course_number = ?, name = ?,
                credits_min = ?, credits_max = ?, description = ?,
                prereqs_json = ?, prereqs_text = ?,
                coreqs_json = ?, coreqs_text = ?
            WHERE id = ?
            """,
            (
                new_number, new_name, new_min, new_max, new_desc,
                new_prereqs_json, new_prereqs_text,
                new_coreqs_json, new_coreqs_text,
                course_id,
            ),
        )
    log(f"UPDATE course_catalog id={course_id}", "debug")
    log("Course updated.", "success")

    if coreq_changed and new_coreqs_json:
        _maybe_add_reverse_coreq(conn, course_id, new_coreqs_json)


def delete_course_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Delete a course from the catalog. Warn if other courses reference it
    in their prereq/coreq trees — those references will become stale."""
    log("Entering delete_course_flow", "tracking")
    print()
    log("--- Delete Course ---", "ui")
    course_id = _pick_course(conn, school_id, label="Course to delete")
    if course_id is None:
        return
    picked = conn.execute(
        """
        SELECT cc.course_number, cc.name, s.code AS subject_code
        FROM course_catalog cc JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.id = ?
        """,
        (course_id,),
    ).fetchone()

    # Find catalog rows whose prereq/coreq JSON contains this course id.
    referencing = _find_referencing_courses(conn, school_id, course_id)
    if referencing:
        log(
            f"Warning: {len(referencing)} other course(s) reference "
            f"{picked['subject_code']} {picked['course_number']} in their "
            "prereq/coreq trees. Those references will become stale; you'll "
            "need to edit them manually after this delete.",
            "warning",
        )
        for r in referencing:
            log(f"  - {r['subject_code']} {r['course_number']} — {r['name']}", "warning")

    if not prompt_yes_no(
        f"Permanently delete '{picked['subject_code']} {picked['course_number']} — {picked['name']}'?",
        default=False,
    ):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM course_catalog WHERE id = ?", (course_id,))
    log(f"DELETE course_catalog id={course_id}", "debug")
    log(f"Deleted {picked['subject_code']} {picked['course_number']}.", "success")


# --- prereq/coreq builder ---------------------------------------------------


def _prompt_requirements(
    conn: sqlite3.Connection,
    school_id: int,
    *,
    label: str,
    exclude_course_id: int | None,
    for_prereq: bool = False,
) -> tuple[str | None, str | None] | None:
    """Walk the user through specifying prereqs (or coreqs) for a course.

    `label` is "Prerequisites" or "Corequisites" — appears in prompts.
    `exclude_course_id` excludes the course being edited from its own
    requirement picker (prevents self-reference). Pass None when adding.
    `for_prereq` (per ADR-038) enables the per-leaf "concurrent OK?" prompt
    — only applies to prereqs, since coreqs are concurrent by definition.

    Returns (json_text_or_None, free_text_or_None). Mutually exclusive: at
    most one is non-None. Returns None (not a tuple) if the user cancelled
    mid-flow.
    """
    print()
    log(f"{label}?", "ui")
    log("  1. None", "menu")
    log("  2. Single course required", "menu")
    log("  3. Multiple courses, ALL required", "menu")
    log("  4. Multiple courses, ONE required", "menu")
    log("  5. Complex (combination of AND + OR)", "menu")
    log("  6. Skip — enter as free text (mark for later structuring)", "menu")
    log("  0. Cancel", "menu")
    while True:
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                return (None, None)
            case "2":
                leaf = _pick_leaf(
                    conn, school_id, exclude_course_id, for_prereq=for_prereq
                )
                if leaf is None:
                    return None
                return (json.dumps(leaf), None)
            case "3":
                tree = _build_flat_group(
                    conn, school_id, exclude_course_id, op="and",
                    for_prereq=for_prereq,
                )
                if tree is None:
                    return None
                return (json.dumps(tree), None)
            case "4":
                tree = _build_flat_group(
                    conn, school_id, exclude_course_id, op="or",
                    for_prereq=for_prereq,
                )
                if tree is None:
                    return None
                return (json.dumps(tree), None)
            case "5":
                tree = _build_complex_tree(
                    conn, school_id, exclude_course_id, for_prereq=for_prereq
                )
                if tree is None:
                    return None
                return (json.dumps(tree), None)
            case "6":
                free_text = prompt_required("Free-text requirement description")
                return (None, free_text)
            case "0":
                return None
            case _:
                log("Unknown choice — try again.", "warning")


def _pick_leaf(
    conn: sqlite3.Connection,
    school_id: int,
    exclude_course_id: int | None,
    *,
    for_prereq: bool,
    allow_done: bool = False,
    already_picked: list[int] | None = None,
) -> Any:
    """Pick one course-leaf for a requirement tree. Returns:
      - bare int (concurrent=false) — the canonical default form
      - `{"course": id, "concurrent": true}` (per ADR-038, prereq only)
      - "_DONE_" sentinel if `allow_done=True` and the user selected (done)
      - None on cancel

    The concurrent prompt only fires when `for_prereq=True`. Coreqs always
    return bare ints since concurrent is implicit there.
    """
    course_id = _pick_course_for_requirement(
        conn, school_id,
        exclude_course_id=exclude_course_id,
        allow_done=allow_done,
        already_picked=already_picked,
    )
    if course_id is None or course_id == "_DONE_":
        return course_id
    if not for_prereq:
        return course_id
    if prompt_yes_no(
        "Can this prereq be taken concurrently (same semester)?", default=False
    ):
        return {"course": course_id, "concurrent": True}
    return course_id


def _build_flat_group(
    conn: sqlite3.Connection,
    school_id: int,
    exclude_course_id: int | None,
    *,
    op: str,
    for_prereq: bool = False,
) -> Any | None:
    """Build a flat AND or OR group of courses. Returns:
      - None if user cancelled
      - bare int (or concurrent-leaf) if exactly one course was picked
      - {op: [leaf, leaf, ...]} for 2+ courses
    """
    print()
    log(f"Pick courses for the {op.upper()} group. Pick '(done)' when finished.", "info")
    chosen: list[Any] = []
    while True:
        leaf = _pick_leaf(
            conn, school_id, exclude_course_id,
            for_prereq=for_prereq,
            allow_done=True,
            already_picked=_flatten_children_ids(chosen),
        )
        if leaf == "_DONE_":
            break
        if leaf is None:
            return None  # cancel
        chosen.append(leaf)
    if not chosen:
        return None
    if len(chosen) == 1:
        # Single-element group is just the leaf itself (canonical form).
        return chosen[0]
    return {op: chosen}


def _build_complex_tree(
    conn: sqlite3.Connection,
    school_id: int,
    exclude_course_id: int | None,
    for_prereq: bool = False,
) -> dict[str, Any] | None:
    """Build a two-level requirement tree. Top level is AND or OR; each child
    is either a single course or a sub-group of the OPPOSITE type.

    Two levels covers the common 'A and B and (C or D)' pattern. Three+
    levels are rare enough that the user can drop to free-text-fallback if
    they hit one (option 6 in the top-level menu).
    """
    print()
    log("Complex requirements: top level is AND or OR; each child can be a single", "info")
    log("course OR a sub-group of the opposite type. Max two levels deep.", "info")
    print()
    top_op = prompt_pick(
        "Top-level operator",
        [("and", "AND — all of the children required"),
         ("or",  "OR — at least one of the children required")],
    )
    inner_op = "or" if top_op == "and" else "and"
    children: list[Any] = []
    log(f"Add children to the {top_op.upper()} group. Each can be a single course or a sub-group.", "info")
    while True:
        print()
        log(f"  Children so far: {len(children)}", "info")
        log("  1. Add a single course", "menu")
        log(f"  2. Add a sub-group ({inner_op.upper()} of multiple courses)", "menu")
        log("  3. Done", "menu")
        log("  0. Cancel", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                leaf = _pick_leaf(
                    conn, school_id, exclude_course_id,
                    for_prereq=for_prereq,
                    already_picked=_flatten_children_ids(children),
                )
                if leaf is None:
                    continue
                children.append(leaf)
            case "2":
                sub = _build_flat_group(
                    conn, school_id, exclude_course_id, op=inner_op,
                    for_prereq=for_prereq,
                )
                if sub is None:
                    continue
                children.append(sub)
            case "3":
                if len(children) < 2:
                    log("(Need at least 2 children for a complex group — keep adding or pick option 0 to cancel.)", "warning")
                    continue
                return {top_op: children}
            case "0":
                return None
            case _:
                log("Unknown choice — try again.", "warning")


def _flatten_children_ids(children: list[Any]) -> list[int]:
    """Collect all course ids referenced anywhere in a partial tree. Used to
    avoid re-picking the same course.

    Per ADR-038: also handles `{"course": id, "concurrent": bool}` leaves.
    """
    out: list[int] = []
    for child in children:
        if isinstance(child, int):
            out.append(child)
        elif isinstance(child, dict):
            if "course" in child:
                out.append(int(child["course"]))
                continue
            for key in ("and", "or"):
                if key in child:
                    for grandchild in child[key]:
                        if isinstance(grandchild, int):
                            out.append(grandchild)
                        elif isinstance(grandchild, dict) and "course" in grandchild:
                            out.append(int(grandchild["course"]))
    return out


def _pick_course_for_requirement(
    conn: sqlite3.Connection,
    school_id: int,
    *,
    exclude_course_id: int | None,
    allow_done: bool = False,
    already_picked: list[int] | None = None,
) -> Any:
    """Subject → Range → Course picker. Mirrors the read-only `list_catalog`
    browse (Subject → Range → Course → Detail) so prereq/coreq pickers don't
    dump every course in a populous subject as one flat list.

    Returns:
      - course_id (int) on a successful pick
      - "_DONE_" sentinel if `allow_done=True` and the user selected (done)
      - None on cancel

    Reuses the same `_fetch_populated_subjects` / `_fetch_populated_ranges` /
    `_fetch_courses_in_range` helpers as `list_catalog`. The `already_picked`
    + `exclude_course_id` filter is applied at the course-menu level only —
    subject + range counts reflect the catalog as a whole (matches catalog
    browse exactly). If every course in a bucket is filtered out, recurse
    back to the range menu so the user can pick a different bucket.
    """
    already = set(already_picked or [])
    if exclude_course_id is not None:
        already.add(exclude_course_id)

    # Step 1: pick subject (only those with at least one course visible).
    subject_rows = _fetch_populated_subjects(conn, school_id)
    if not subject_rows:
        log("(No courses available in the catalog yet.)", "warning")
        return None

    subject_options: list[tuple[Any, str]] = [
        (
            (r["id"], r["code"]),
            f"{r['code']} ({r['n']} course{'s' if r['n'] != 1 else ''})",
        )
        for r in subject_rows
    ]
    if allow_done:
        subject_options.append(("_DONE_", "(done — finished picking)"))
    subject_options.append(("_CANCEL_", "(cancel)"))

    subject_choice = prompt_pick("Subject", subject_options)
    if subject_choice == "_CANCEL_":
        return None
    if subject_choice == "_DONE_":
        return "_DONE_"

    subject_id, subject_code = subject_choice

    # Step 2: pick range bucket within the subject.
    while True:
        buckets = _fetch_populated_ranges(conn, subject_id)
        if not buckets:
            # Subject has courses (per _fetch_populated_subjects's filter)
            # but they all got filtered out by the time we got here — this
            # really shouldn't happen since OTHER_BUCKET catches all
            # non-numeric rows. Defensive bail.
            log("(No courses available for this subject.)", "info")
            return _pick_course_for_requirement(
                conn, school_id,
                exclude_course_id=exclude_course_id,
                allow_done=allow_done,
                already_picked=already_picked,
            )

        range_options: list[tuple[Any, str]] = [
            (
                b["bucket"],
                f"{_format_bucket_label(b['bucket'])} ({b['n']} course{'s' if b['n'] != 1 else ''})",
            )
            for b in buckets
        ]
        range_options.append(("_BACK_", "(back — pick a different subject)"))
        range_choice = prompt_pick(f"{subject_code} — Range", range_options)
        if range_choice == "_BACK_":
            return _pick_course_for_requirement(
                conn, school_id,
                exclude_course_id=exclude_course_id,
                allow_done=allow_done,
                already_picked=already_picked,
            )

        bucket = range_choice

        # Step 3: pick course within the bucket, excluding already-picked.
        course_rows = _fetch_courses_in_range(conn, subject_id, bucket)
        course_rows = [r for r in course_rows if r["id"] not in already]
        if not course_rows:
            log(
                "(No courses available in that range — they may all be already picked or excluded.)",
                "warning",
            )
            # Loop back to the range menu so the user can try another bucket.
            continue

        course_options: list[tuple[Any, str]] = [
            (r["id"], f"{subject_code} {r['course_number']} — {r['name']}")
            for r in course_rows
        ]
        course_options.append(("_BACK_", "(back — pick a different range)"))
        course_choice = prompt_pick("Course", course_options)
        if course_choice == "_BACK_":
            continue
        return course_choice


# --- coreq symmetric reverse-link --------------------------------------------

def _maybe_add_reverse_coreq(
    conn: sqlite3.Connection, course_id: int, coreqs_json: str
) -> None:
    """When a course's coreq is a single course (the most common case — lab/
    lecture pair), offer to set the reverse coreq on that other course.

    Only fires for the simple 'single course' shape. AND/OR groups are
    skipped — they're rarer and the right reverse-link is ambiguous (does
    each child also get a reverse? do we merge with existing trees?). The
    user can manually edit the other side if they need that.
    """
    parsed = json.loads(coreqs_json)
    if not isinstance(parsed, int):
        return
    other_id = parsed
    other = conn.execute(
        """
        SELECT cc.coreqs_json, cc.coreqs_text, cc.course_number, s.code AS subject_code
        FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.id = ?
        """,
        (other_id,),
    ).fetchone()
    if other is None:
        return
    if other["coreqs_json"] is not None or other["coreqs_text"] is not None:
        # Other side already has a coreq — don't auto-merge, just inform.
        log(
            f"Note: {other['subject_code']} {other['course_number']} already "
            "has a coreq set; if it should also reference this course, edit "
            "it manually.",
            "info",
        )
        return
    this = conn.execute(
        """
        SELECT cc.course_number, s.code AS subject_code
        FROM course_catalog cc JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.id = ?
        """,
        (course_id,),
    ).fetchone()
    print()
    log(
        f"Coreqs are usually symmetric (e.g., PHYS 185 ↔ PHYS 185L). "
        f"Should {other['subject_code']} {other['course_number']} also have "
        f"{this['subject_code']} {this['course_number']} as a coreq?",
        "info",
    )
    if not prompt_yes_no("Set reverse coreq?", default=True):
        return
    with conn:
        conn.execute(
            "UPDATE course_catalog SET coreqs_json = ? WHERE id = ?",
            (json.dumps(course_id), other_id),
        )
    log(
        f"UPDATE course_catalog id={other_id}: coreqs_json={course_id} (reverse-link)",
        "debug",
    )
    log(
        f"Reverse coreq set: {other['subject_code']} {other['course_number']} "
        f"→ {this['subject_code']} {this['course_number']}.",
        "success",
    )


# --- helpers ----------------------------------------------------------------

def _pick_course(
    conn: sqlite3.Connection, school_id: int, *, label: str
) -> int | None:
    """Subject-first picker over the whole catalog. Used by edit/delete flows.
    Returns the course_id, or None if the user cancelled."""
    result = _pick_course_for_requirement(
        conn, school_id, exclude_course_id=None
    )
    if result == "_DONE_" or result is None:
        return None
    return result


def _prompt_credits() -> tuple[int, int]:
    """Prompt for credits as either a single integer or 'min-max' range."""
    while True:
        s = log_input("Credits (e.g., '3' for fixed or '1-3' for range): ").strip()
        if not s:
            log("  (required)", "warning")
            continue
        if "-" in s:
            try:
                lo_str, hi_str = s.split("-", 1)
                lo, hi = int(lo_str.strip()), int(hi_str.strip())
            except ValueError:
                log("  (range must be 'min-max', both integers)", "warning")
                continue
            if lo < 0 or hi < lo:
                log("  (min must be >= 0 and max must be >= min)", "warning")
                continue
            return lo, hi
        try:
            n = int(s)
        except ValueError:
            log("  (must be a number, or a 'min-max' range)", "warning")
            continue
        if n < 0:
            log("  (must be >= 0)", "warning")
            continue
        return n, n


def _format_credits(credits_min: int, credits_max: int) -> str:
    if credits_min == credits_max:
        return f"{credits_min} credit{'s' if credits_min != 1 else ''}"
    return f"{credits_min}-{credits_max} credits"


def _format_requirement(
    conn: sqlite3.Connection, json_text: str | None, free_text: str | None
) -> str:
    """Human-readable form of a requirement field for display."""
    if json_text is None and free_text is None:
        return "(none)"
    if free_text is not None:
        return f"(free text) {free_text}"
    parsed = json.loads(json_text)
    return _render_tree(conn, parsed)


def _render_tree(conn: sqlite3.Connection, node: Any) -> str:
    """Render a parsed requirement tree as a human-readable string.

    Per ADR-038: leaves can be bare int (concurrent=false implied) or
    `{"course": id, "concurrent": true}`. The latter renders with a
    " (concurrent OK)" annotation so the user can see which prereqs are
    flagged.
    """
    if isinstance(node, int):
        return _render_course_leaf(conn, node, concurrent=False)
    if isinstance(node, dict):
        if "course" in node:
            return _render_course_leaf(
                conn, node["course"], concurrent=bool(node.get("concurrent"))
            )
        if "and" in node:
            return "(" + " AND ".join(_render_tree(conn, c) for c in node["and"]) + ")"
        if "or" in node:
            return "(" + " OR ".join(_render_tree(conn, c) for c in node["or"]) + ")"
    return str(node)


def _render_course_leaf(
    conn: sqlite3.Connection, course_id: int, *, concurrent: bool
) -> str:
    """Render a single course-id leaf as 'CSC 300' (or 'CSC 300 (concurrent OK)')."""
    row = conn.execute(
        """
        SELECT cc.course_number, s.code AS subject_code
        FROM course_catalog cc JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.id = ?
        """,
        (course_id,),
    ).fetchone()
    if row is None:
        return f"<missing course id={course_id}>"
    base = f"{row['subject_code']} {row['course_number']}"
    return f"{base} (concurrent OK)" if concurrent else base


def _find_referencing_courses(
    conn: sqlite3.Connection, school_id: int, course_id: int
) -> list[sqlite3.Row]:
    """Find courses whose prereq or coreq trees reference `course_id`.

    Implementation: scan all rows for this school and walk their JSON. The
    JSON-text-LIKE search would have false positives (id=42 matches "421"
    via substring) so we parse properly.
    """
    rows = conn.execute(
        """
        SELECT cc.id, cc.course_number, cc.name,
               cc.prereqs_json, cc.coreqs_json,
               s.code AS subject_code
        FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE cc.school_id = ? AND cc.id != ?
        """,
        (school_id, course_id),
    ).fetchall()
    matches: list[sqlite3.Row] = []
    for r in rows:
        for json_text in (r["prereqs_json"], r["coreqs_json"]):
            if json_text is None:
                continue
            ids = _collect_ids(json.loads(json_text))
            if course_id in ids:
                matches.append(r)
                break
    return matches


def _collect_ids(node: Any) -> set[int]:
    """Walk a parsed requirement tree and return every course-id leaf.

    Per ADR-038: handles both leaf shapes — bare int and the
    `{"course": id, "concurrent": bool}` form (concurrent flag is
    irrelevant for id-collection; only the course identity matters here).
    """
    if isinstance(node, int):
        return {node}
    if isinstance(node, dict):
        if "course" in node:
            return {int(node["course"])}
        out: set[int] = set()
        for key in ("and", "or"):
            if key in node:
                for child in node[key]:
                    out |= _collect_ids(child)
        return out
    return set()

"""Per-school program / requirement-bundle CRUD.

Per ADR-031: a *program* is a named bundle of requirement_groups — a GenEd
goal, a major, a minor, a certificate. Each requirement_group has a
`rule_kind` (`all` / `choose_n_courses` / `choose_n_credits`) and a list of
options pointing at courses in the catalog. The program is satisfied when
every group is satisfied; a group is satisfied per its rule_kind:

  - `all` — every option's course must be in the user's transcript.
  - `choose_n_courses` — at least `rule_n` of the options must be in the
    user's transcript.
  - `choose_n_credits` — the credit-sum of completed options must be ≥ `rule_n`.

Per ADR-048: programs carry a `type` (major / minor / gen_ed / certification /
specialization / other) set at creation time. Specializations link to a parent
program via `parent_program_id` (hard FK, ON DELETE RESTRICT — same-school).
Majors carry `requires_specialization` to gate the cross-program audit.
Requirement groups carry a `shareable` flag for cross-program-sharing intent;
gen_ed / minor / certification programs override the flag at audit time, so
the prompt is suppressed for those types here.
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
from student_planner.course_catalog import _pick_course_for_requirement


# Per ADR-048: program type enum + display labels. Order is the
# canonical render order in pickers and audit views (see student_info /
# audit_assigned_programs_view).
_PROGRAM_TYPES: list[tuple[str, str]] = [
    ("major", "Major"),
    ("minor", "Minor"),
    ("gen_ed", "Gen-Ed"),
    ("certification", "Certification"),
    ("specialization", "Specialization"),
    ("other", "Other"),
]
_PROGRAM_TYPE_LABEL: dict[str, str] = dict(_PROGRAM_TYPES)

# Per ADR-048 § Type-driven sharing rules: gen_ed always non-shareable;
# minor / certification always shareable; major / specialization / other
# honor the authored `shareable` flag. The Add/Edit Group flow suppresses
# the shareable prompt for the override types.
_TYPES_THAT_HONOR_SHAREABLE: frozenset[str] = frozenset(
    {"major", "specialization", "other"}
)

# Types that can be a specialization's parent (anything but specialization
# itself — specs of specs aren't a model we support).
_TYPES_VALID_AS_PARENT: frozenset[str] = frozenset(
    {"major", "minor", "gen_ed", "certification", "other"}
)


# --- public flows ------------------------------------------------------------

def manage_programs_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Top-level program menu for one school."""
    log("Entering manage_programs_flow", "tracking")
    while True:
        print()
        log("--- Manage Programs ---", "ui")
        log("  1. List Programs", "menu")
        log("  2. Add Program", "menu")
        log("  3. Edit Program", "menu")
        log("  4. Delete Program", "menu")
        log("  5. Copy Program from another school", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                list_programs(conn, school_id)
            case "2":
                add_program_flow(conn, school_id)
            case "3":
                edit_program_flow(conn, school_id)
            case "4":
                delete_program_flow(conn, school_id)
            case "5":
                copy_program_flow(conn, school_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def list_programs(conn: sqlite3.Connection, school_id: int) -> None:
    """Pick a program, then print its full structure (groups + options).

    Per 2026-04-30 polish: the prior version dumped every program at once,
    which became unreadable as program counts grew. Same UX as Edit Program
    now — pick first, render second. Use `_render_program_detail` directly
    if you want to skip the picker (tests do).
    """
    log("Entering list_programs", "tracking")
    program_id = _pick_program(conn, school_id, label="Program to view")
    if program_id is None:
        return
    _render_program_detail(conn, program_id)


def _render_program_detail(conn: sqlite3.Connection, program_id: int) -> None:
    """Print one program's full structure (header + groups + options).

    Per ADR-048: surfaces type / parent name (when specialization) /
    requires_specialization (when major) / per-group shareable annotation.
    """
    p = conn.execute(
        """
        SELECT id, name, description, total_credits,
               type, parent_program_id, requires_specialization
        FROM programs
        WHERE id = ?
        """,
        (program_id,),
    ).fetchone()
    if p is None:  # deleted from under us
        log("(Program no longer exists.)", "warning")
        return
    print()
    log("--- Program ---", "ui")
    print()
    credits_suffix = f" ({p['total_credits']} credits)" if p["total_credits"] is not None else ""
    type_label = _PROGRAM_TYPE_LABEL.get(p["type"], p["type"])
    log(f"  {p['name']}{credits_suffix}  [{type_label}]", "ui")
    if p["description"]:
        log(f"    {p['description']}", "info")
    if p["type"] == "specialization" and p["parent_program_id"] is not None:
        parent = conn.execute(
            "SELECT name FROM programs WHERE id = ?", (p["parent_program_id"],)
        ).fetchone()
        if parent is not None:
            log(f"    Specialization of: {parent['name']}", "info")
    if p["type"] == "major" and p["requires_specialization"]:
        log("    Requires a specialization to be fully satisfied.", "info")
    groups = _fetch_groups(conn, p["id"])
    if not groups:
        log("    (No requirement groups defined yet.)", "info")
        return
    for g in groups:
        log(f"    {_format_group_header(g)}", "ui")
        options = _fetch_options(conn, g["id"])
        if not options:
            log("      (No options yet.)", "info")
            continue
        for opt in options:
            notes = f"  — {opt['notes']}" if opt["notes"] else ""
            credits = _format_credits(opt["credits_min"], opt["credits_max"])
            log(
                f"      - {opt['subject_code']} {opt['course_number']}: "
                f"{opt['name']}  ({credits}){notes}",
                "ui",
            )


def add_program_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Create a program shell. The user adds groups + options via Edit Program.

    Per ADR-048: type is set at creation time. If type='specialization',
    a parent program (same school, non-spec) must also be chosen. If
    type='major', requires_specialization is asked. Other types take no
    extra prompts beyond the original name/description/credits.
    """
    log("Entering add_program_flow", "tracking")
    print()
    log("--- Add Program ---", "ui")
    name = prompt_required("Program name (e.g., 'General Education: Goal 1 — Written Communication')")
    description = prompt_optional("Description")
    credits_input = log_input("Total credits (blank if unknown / not applicable): ").strip()
    total_credits: int | None
    if not credits_input:
        total_credits = None
    else:
        try:
            total_credits = int(credits_input)
            if total_credits < 0:
                log("(Total credits must be >= 0; treating as unset.)", "warning")
                total_credits = None
        except ValueError:
            log("(Not a number; treating as unset.)", "warning")
            total_credits = None

    program_type = _prompt_program_type()
    parent_program_id: int | None = None
    requires_specialization = 0
    if program_type == "specialization":
        parent_program_id = _pick_parent_program(conn, school_id)
        if parent_program_id is None:
            # No eligible parent → cancel the whole add (specialization
            # without a parent would violate the CHECK).
            log(
                "Cancelled: a specialization needs a parent program "
                "(same school, non-specialization). Add the parent first, "
                "then re-run Add Program.",
                "warning",
            )
            return
    elif program_type == "major":
        requires_specialization = 1 if prompt_yes_no(
            "Does this major require a specialization?", default=False
        ) else 0

    try:
        with conn:
            cur = conn.execute(
                """
                INSERT INTO programs
                    (school_id, name, description, total_credits,
                     type, parent_program_id, requires_specialization)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    school_id, name, description, total_credits,
                    program_type, parent_program_id, requires_specialization,
                ),
            )
        program_id = cur.lastrowid
    except sqlite3.IntegrityError:
        log(f"A program named '{name}' already exists for this school.", "warning")
        return
    log(
        f"INSERT programs id={program_id}: name={name!r}, type={program_type}, "
        f"parent={parent_program_id}, requires_spec={requires_specialization}",
        "debug",
    )
    log(f"Added '{name}' ({_PROGRAM_TYPE_LABEL[program_type]}).", "success")
    log(
        "Use Edit Program to add requirement groups and options.",
        "info",
    )


def edit_program_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Per-program editor. Sub-loop lets the user manipulate fields, groups, and options."""
    log("Entering edit_program_flow", "tracking")
    program_id = _pick_program(conn, school_id, label="Program to edit")
    if program_id is None:
        return
    while True:
        prog = conn.execute(
            """
            SELECT id, name, description, total_credits,
                   type, parent_program_id, requires_specialization
            FROM programs
            WHERE id = ?
            """,
            (program_id,),
        ).fetchone()
        if prog is None:  # deleted from under us somehow
            return
        print()
        log(f"--- Edit Program: {prog['name']} ---", "ui")
        _show_program_summary(conn, prog)
        print()
        log("  1. Edit program name / description / credits / type", "menu")
        log("  2. Add requirement group", "menu")
        log("  3. Edit requirement group", "menu")
        log("  4. Delete requirement group", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                _edit_program_fields(conn, prog)
            case "2":
                _add_group(conn, program_id)
            case "3":
                _edit_group(conn, school_id, program_id)
            case "4":
                _delete_group(conn, program_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def delete_program_flow(conn: sqlite3.Connection, school_id: int) -> None:
    """Delete a program. CASCADEs through to its groups + options.

    Per ADR-048: refused when one or more specializations point at this
    program (parent_program_id FK is ON DELETE RESTRICT). The pre-flight
    count gives a clearer error than the raw IntegrityError.
    """
    log("Entering delete_program_flow", "tracking")
    print()
    log("--- Delete Program ---", "ui")
    program_id = _pick_program(conn, school_id, label="Program to delete")
    if program_id is None:
        return
    prog = conn.execute(
        "SELECT name FROM programs WHERE id = ?", (program_id,)
    ).fetchone()

    # Pre-flight: refuse if any specialization points at this program
    # (per ADR-048's RESTRICT FK + the ADR's gating-message guidance).
    spec_rows = conn.execute(
        "SELECT name FROM programs WHERE parent_program_id = ? ORDER BY name",
        (program_id,),
    ).fetchall()
    if spec_rows:
        log(
            f"Refused: '{prog['name']}' has {len(spec_rows)} specialization(s) "
            "pointing at it. Delete or reassign those first:",
            "warning",
        )
        for s in spec_rows:
            log(f"  - {s['name']}", "warning")
        return

    n_groups = conn.execute(
        "SELECT COUNT(*) AS n FROM requirement_groups WHERE program_id = ?",
        (program_id,),
    ).fetchone()["n"]
    n_options = conn.execute(
        """
        SELECT COUNT(*) AS n FROM requirement_options
        WHERE group_id IN (SELECT id FROM requirement_groups WHERE program_id = ?)
        """,
        (program_id,),
    ).fetchone()["n"]
    if n_groups:
        log(
            f"Warning: '{prog['name']}' has {n_groups} group(s) and "
            f"{n_options} option(s) — they'll all be deleted with the program.",
            "warning",
        )
    if not prompt_yes_no(f"Permanently delete '{prog['name']}'?", default=False):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM programs WHERE id = ?", (program_id,))
    log(f"DELETE programs id={program_id}", "debug")
    log(f"Deleted '{prog['name']}'.", "success")


def copy_program_flow(conn: sqlite3.Connection, target_school_id: int) -> None:
    """Copy a program from another school into this one.

    Per ADR-033: snapshot copy. Pick source school → pick source program →
    we plan the copy (option-by-option course resolution against the target
    school's catalog by `(subject_code, course_number)` exact match;
    missing courses are queued for copy from the source catalog with
    `name`/`credits`/`description` carried over but `prereqs`/`coreqs` set
    to NULL; missing subjects are queued for inline create) → render the
    dry-run summary → user confirms → everything applies in one transaction.

    The blank prereqs/coreqs are intentional. Source-school prereq trees
    reference source-school course ids; rewriting them against the target
    catalog would be either unsafe (wrong refs) or speculative (recursive
    course copy of arbitrary depth). Per ADR-033 the user re-edits the
    target courses' prereqs after the copy if they want them populated.
    """
    log("Entering copy_program_flow", "tracking")
    print()
    log("--- Copy Program from another school ---", "ui")

    other_schools = conn.execute(
        """
        SELECT id, name, abbreviation FROM schools
        WHERE id != ?
        ORDER BY abbreviation
        """,
        (target_school_id,),
    ).fetchall()
    if not other_schools:
        log("(No other schools in the database — nothing to copy from.)", "info")
        return
    target_school = conn.execute(
        "SELECT name, abbreviation FROM schools WHERE id = ?",
        (target_school_id,),
    ).fetchone()

    source_school_id = prompt_pick(
        "Source school",
        [(s["id"], f"[{s['abbreviation']}] {s['name']}") for s in other_schools],
    )
    source_program_id = _pick_program(
        conn, source_school_id, label="Program to copy"
    )
    if source_program_id is None:
        return

    # Per ADR-048: refuse to copy a specialization. Specializations are tied
    # to their parent program via parent_program_id; copying across schools
    # would either dangle that ref or speculatively recreate the parent.
    # The user can re-author the specialization in the target school manually
    # (typically the parent name differs across schools anyway).
    src_type = conn.execute(
        "SELECT type FROM programs WHERE id = ?", (source_program_id,)
    ).fetchone()["type"]
    if src_type == "specialization":
        log(
            "Refused: copying a specialization across schools is not supported "
            "(specializations are tied to their parent program). Re-author it "
            "manually in the target school after the parent program exists there.",
            "warning",
        )
        return

    plan = _plan_program_copy(conn, source_program_id, target_school_id)
    if plan is None:
        return  # planning surfaced a blocker (e.g., name collision)

    print()
    _render_copy_plan(plan, target_school)
    print()
    if not prompt_yes_no("Proceed with the copy?", default=False):
        log("Cancelled.", "info")
        return

    new_program_id = _apply_program_copy(conn, plan)
    log(
        f"Copied program into [{target_school['abbreviation']}] as id={new_program_id}.",
        "success",
    )


# --- copy program internals --------------------------------------------------

def _plan_program_copy(
    conn: sqlite3.Connection,
    source_program_id: int,
    target_school_id: int,
) -> dict | None:
    """Plan a cross-school program copy without writing anything.

    Returns a plan dict (consumed by `_render_copy_plan` and `_apply_program_copy`),
    or None if a hard blocker means the copy can't proceed (e.g., target
    school already has a program with the same name).

    Plan shape:
      {
        "program": { source row (id, name, description, total_credits) },
        "target_school_id": int,
        "groups": [ {source group row, "options": [...]}, ... ],
        "subjects_to_create": [ {code, name}, ... ],   # subjects missing in target
        "courses_to_create": [ {                        # courses missing in target
            "subject_code": str, "course_number": str,
            "name": str, "credits_min": int, "credits_max": int,
            "description": str | None,
            # subject_id resolved at apply time
          }, ... ],
        "options_resolution": [ {                       # per-option metadata for display
            "subject_code": str, "course_number": str,
            "course_name": str,
            "status": "reuse" | "copy",  # reuse: matched in target; copy: queued for catalog copy
            "group_index": int,           # which group it belongs to (within plan["groups"])
          }, ... ],
      }
    """
    program = conn.execute(
        """
        SELECT id, name, description, total_credits,
               type, requires_specialization
        FROM programs WHERE id = ?
        """,
        (source_program_id,),
    ).fetchone()

    # Hard blocker: target already has a program with this name.
    collision = conn.execute(
        "SELECT id FROM programs WHERE school_id = ? AND name = ?",
        (target_school_id, program["name"]),
    ).fetchone()
    if collision is not None:
        log(
            f"Cannot copy: a program named '{program['name']}' already "
            "exists in the target school. Rename or delete it first if you "
            "want to copy a fresh version.",
            "warning",
        )
        return None

    groups = [
        {"source": dict(g), "options": []}
        for g in conn.execute(
            """
            SELECT id, name, display_order, rule_kind, rule_n, shareable
            FROM requirement_groups
            WHERE program_id = ?
            ORDER BY display_order, id
            """,
            (source_program_id,),
        ).fetchall()
    ]

    subjects_to_create: list[dict] = []
    courses_to_create: list[dict] = []
    options_resolution: list[dict] = []
    # Track keys we've already queued for create so we don't double-queue when
    # the same source course shows up in multiple options/groups.
    queued_subject_codes: set[str] = set()
    queued_course_keys: set[tuple[str, str]] = set()  # (subject_code, course_number)

    for g_idx, g in enumerate(groups):
        opt_rows = conn.execute(
            """
            SELECT ro.id AS option_id, ro.notes,
                   cc.id AS course_id, cc.name AS course_name,
                   cc.course_number, cc.credits_min, cc.credits_max,
                   cc.description,
                   s.code AS subject_code, s.name AS subject_name
            FROM requirement_options ro
            JOIN course_catalog cc ON ro.course_id = cc.id
            JOIN subjects s ON cc.subject_id = s.id
            WHERE ro.group_id = ?
            ORDER BY s.code, cc.course_number
            """,
            (g["source"]["id"],),
        ).fetchall()
        for opt in opt_rows:
            target_match = conn.execute(
                """
                SELECT cc.id FROM course_catalog cc
                JOIN subjects s ON cc.subject_id = s.id
                WHERE cc.school_id = ? AND s.code = ? AND cc.course_number = ?
                """,
                (target_school_id, opt["subject_code"], opt["course_number"]),
            ).fetchone()
            status = "reuse" if target_match is not None else "copy"
            options_resolution.append({
                "subject_code": opt["subject_code"],
                "course_number": opt["course_number"],
                "course_name": opt["course_name"],
                "status": status,
                "group_index": g_idx,
            })
            g["options"].append({
                "source_course_id": opt["course_id"],
                "subject_code": opt["subject_code"],
                "course_number": opt["course_number"],
                "notes": opt["notes"],
                "target_course_id": target_match["id"] if target_match else None,
            })
            if status == "copy":
                key = (opt["subject_code"], opt["course_number"])
                if key not in queued_course_keys:
                    queued_course_keys.add(key)
                    courses_to_create.append({
                        "subject_code": opt["subject_code"],
                        "course_number": opt["course_number"],
                        "name": opt["course_name"],
                        "credits_min": opt["credits_min"],
                        "credits_max": opt["credits_max"],
                        "description": opt["description"],
                    })
                # Subject auto-create if the target doesn't have it yet.
                target_subject = conn.execute(
                    "SELECT id FROM subjects WHERE school_id = ? AND code = ?",
                    (target_school_id, opt["subject_code"]),
                ).fetchone()
                if target_subject is None and opt["subject_code"] not in queued_subject_codes:
                    queued_subject_codes.add(opt["subject_code"])
                    subjects_to_create.append({
                        "code": opt["subject_code"],
                        "name": opt["subject_name"],
                    })

    return {
        "program": dict(program),
        "target_school_id": target_school_id,
        "groups": groups,
        "subjects_to_create": subjects_to_create,
        "courses_to_create": courses_to_create,
        "options_resolution": options_resolution,
    }


def _render_copy_plan(plan: dict, target_school: sqlite3.Row) -> None:
    """Print the dry-run summary so the user knows what'll happen."""
    p = plan["program"]
    log(
        f"Copy '{p['name']}' → [{target_school['abbreviation']}] {target_school['name']}?",
        "ui",
    )
    print()
    log("Program will be created.", "info")
    n_groups = len(plan["groups"])
    log(
        f"{n_groups} group{'s' if n_groups != 1 else ''} will be copied:",
        "info",
    )
    for g in plan["groups"]:
        src = g["source"]
        rule = _format_rule(src["rule_kind"], src["rule_n"])
        name = src["name"] if src["name"] else "(unnamed)"
        log(f"  - {name}  [{rule}]  ({len(g['options'])} option(s))", "ui")

    if plan["subjects_to_create"]:
        print()
        log(
            f"{len(plan['subjects_to_create'])} new subject(s) will be created:",
            "info",
        )
        for s in plan["subjects_to_create"]:
            log(f"  - {s['code']} — {s['name']}", "ui")

    if plan["courses_to_create"]:
        print()
        log(
            f"{len(plan['courses_to_create'])} new course(s) will be added "
            "to the target catalog (with prereqs/coreqs blanked — fill them "
            "in via Edit Course later if needed):",
            "info",
        )
        for c in plan["courses_to_create"]:
            log(
                f"  - {c['subject_code']} {c['course_number']}: {c['name']}  "
                f"({_format_credits_range(c['credits_min'], c['credits_max'])})",
                "ui",
            )

    print()
    n_total = len(plan["options_resolution"])
    n_reuse = sum(1 for o in plan["options_resolution"] if o["status"] == "reuse")
    n_copy = n_total - n_reuse
    log(
        f"Option resolution: {n_total} total — {n_reuse} match existing target "
        f"course{'s' if n_reuse != 1 else ''}, {n_copy} will be copied.",
        "info",
    )


def _apply_program_copy(conn: sqlite3.Connection, plan: dict) -> int:
    """Apply the planned copy in a single transaction. Returns the new
    program_id at the target school."""
    target_school_id = plan["target_school_id"]
    p = plan["program"]
    with conn:
        # 1) Auto-create missing subjects.
        subject_id_by_code: dict[str, int] = {}
        for s in plan["subjects_to_create"]:
            cur = conn.execute(
                "INSERT INTO subjects (school_id, code, name) VALUES (?, ?, ?)",
                (target_school_id, s["code"], s["name"]),
            )
            subject_id_by_code[s["code"]] = cur.lastrowid

        # Also resolve any pre-existing target subjects that the new courses need.
        for c in plan["courses_to_create"]:
            if c["subject_code"] in subject_id_by_code:
                continue
            row = conn.execute(
                "SELECT id FROM subjects WHERE school_id = ? AND code = ?",
                (target_school_id, c["subject_code"]),
            ).fetchone()
            if row is not None:
                subject_id_by_code[c["subject_code"]] = row["id"]

        # 2) Copy missing courses (prereqs/coreqs intentionally NULL per ADR-033).
        new_course_id_by_key: dict[tuple[str, str], int] = {}
        for c in plan["courses_to_create"]:
            cur = conn.execute(
                """
                INSERT INTO course_catalog
                    (school_id, subject_id, course_number, name,
                     credits_min, credits_max, description,
                     prereqs_json, prereqs_text, coreqs_json, coreqs_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL)
                """,
                (
                    target_school_id,
                    subject_id_by_code[c["subject_code"]],
                    c["course_number"],
                    c["name"],
                    c["credits_min"],
                    c["credits_max"],
                    c["description"],
                ),
            )
            new_course_id_by_key[(c["subject_code"], c["course_number"])] = cur.lastrowid

        # 3) Insert the program shell. Per ADR-048: type + requires_specialization
        # carry through from source; parent_program_id is NULL because we
        # refused specialization copies upstream (specializations are tied
        # to a same-school parent).
        cur = conn.execute(
            """
            INSERT INTO programs
                (school_id, name, description, total_credits,
                 type, parent_program_id, requires_specialization)
            VALUES (?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                target_school_id, p["name"], p["description"], p["total_credits"],
                p["type"], p["requires_specialization"],
            ),
        )
        new_program_id = cur.lastrowid

        # 4) Insert each group + its options. Per ADR-048: shareable carries
        # through from source.
        for g in plan["groups"]:
            src = g["source"]
            cur = conn.execute(
                """
                INSERT INTO requirement_groups
                    (program_id, name, display_order, rule_kind, rule_n, shareable)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    new_program_id,
                    src["name"],
                    src["display_order"],
                    src["rule_kind"],
                    src["rule_n"],
                    src["shareable"],
                ),
            )
            new_group_id = cur.lastrowid
            for opt in g["options"]:
                target_course_id = (
                    opt["target_course_id"]
                    if opt["target_course_id"] is not None
                    else new_course_id_by_key[(opt["subject_code"], opt["course_number"])]
                )
                conn.execute(
                    """
                    INSERT INTO requirement_options (group_id, course_id, notes)
                    VALUES (?, ?, ?)
                    """,
                    (new_group_id, target_course_id, opt["notes"]),
                )

    log(
        f"INSERT programs id={new_program_id}: school_id={target_school_id}, "
        f"name={p['name']!r} (copy from source program id={p['id']})",
        "debug",
    )
    return new_program_id


def _format_credits_range(credits_min: int, credits_max: int) -> str:
    """Same shape used in the catalog list, kept local to avoid a cross-module
    import (course_catalog → programs creates a cycle)."""
    if credits_min == credits_max:
        return f"{credits_min} credit{'s' if credits_min != 1 else ''}"
    return f"{credits_min}-{credits_max} credits"


# --- internals: program-level ------------------------------------------------

def _show_program_summary(conn: sqlite3.Connection, prog: sqlite3.Row) -> None:
    credits_suffix = f" ({prog['total_credits']} credits)" if prog["total_credits"] is not None else ""
    type_label = _PROGRAM_TYPE_LABEL.get(prog["type"], prog["type"])
    log(f"  Name: {prog['name']}{credits_suffix}", "ui")
    log(f"  Type: {type_label}", "ui")
    if prog["type"] == "specialization" and prog["parent_program_id"] is not None:
        parent = conn.execute(
            "SELECT name FROM programs WHERE id = ?", (prog["parent_program_id"],)
        ).fetchone()
        if parent is not None:
            log(f"  Specialization of: {parent['name']}", "info")
    if prog["type"] == "major":
        flag = "Yes" if prog["requires_specialization"] else "No"
        log(f"  Requires specialization: {flag}", "info")
    if prog["description"]:
        log(f"  Description: {prog['description']}", "info")
    groups = _fetch_groups(conn, prog["id"])
    if not groups:
        log("  (No requirement groups yet.)", "info")
        return
    for g in groups:
        log(f"  {_format_group_header(g)}", "ui")
        options = _fetch_options(conn, g["id"])
        if not options:
            log("    (No options yet.)", "info")
            continue
        for opt in options:
            credits = _format_credits(opt["credits_min"], opt["credits_max"])
            log(
                f"    - {opt['subject_code']} {opt['course_number']}: "
                f"{opt['name']}  ({credits})",
                "ui",
            )


def _edit_program_fields(conn: sqlite3.Connection, prog: sqlite3.Row) -> None:
    """Edit name / description / total_credits / type / parent / requires_specialization.

    Per ADR-048: type is editable post-creation. When type changes:
      - Switching INTO `specialization` requires picking a parent program.
      - Switching OUT of `specialization` clears parent_program_id.
      - `requires_specialization` is only editable when the (new) type is `major`.
        The stored value is preserved across type toggles (per ADR-048's
        "not CHECK-gated against type" decision).

    Blank = keep, '-' clears optional fields.
    """
    print()
    log("Press Enter to keep the current value for any field.", "info")
    log(f"  Current name: {prog['name']}", "ui")
    new_name = log_input("New name: ").strip() or prog["name"]

    desc_display = prog["description"] if prog["description"] else "(none)"
    log(f"  Current description: {desc_display}", "ui")
    desc_input = log_input("New description (blank = keep, '-' = clear): ").strip()
    if desc_input == "":
        new_desc = prog["description"]
    elif desc_input == "-":
        new_desc = None
    else:
        new_desc = desc_input

    credits_display = str(prog["total_credits"]) if prog["total_credits"] is not None else "(unset)"
    log(f"  Current total credits: {credits_display}", "ui")
    credits_input = log_input("New total credits (blank = keep, '-' = clear): ").strip()
    if credits_input == "":
        new_credits = prog["total_credits"]
    elif credits_input == "-":
        new_credits = None
    else:
        try:
            new_credits = int(credits_input)
            if new_credits < 0:
                log("(Must be >= 0; keeping current.)", "warning")
                new_credits = prog["total_credits"]
        except ValueError:
            log("(Not a number; keeping current.)", "warning")
            new_credits = prog["total_credits"]

    cur_type = prog["type"]
    cur_parent = prog["parent_program_id"]
    cur_requires_spec = prog["requires_specialization"]
    log(f"  Current type: {_PROGRAM_TYPE_LABEL.get(cur_type, cur_type)}", "ui")
    if prompt_yes_no("Change type?", default=False):
        new_type = _prompt_program_type(default_value=cur_type)
    else:
        new_type = cur_type

    # Resolve parent_program_id based on the (possibly changed) type.
    new_parent: int | None
    if new_type == "specialization":
        if cur_type == "specialization" and cur_parent is not None:
            # Existing spec → optionally re-pick the parent.
            log(
                f"  Current parent: {_program_name(conn, cur_parent) or '(missing)'}",
                "ui",
            )
            if prompt_yes_no("Change parent program?", default=False):
                picked = _pick_parent_program(
                    conn, prog_school_id(conn, prog["id"]), exclude_program_id=prog["id"]
                )
                if picked is None:
                    log("(Keeping current parent.)", "info")
                    new_parent = cur_parent
                else:
                    new_parent = picked
            else:
                new_parent = cur_parent
        else:
            # Switching into specialization → parent must be picked.
            picked = _pick_parent_program(
                conn, prog_school_id(conn, prog["id"]), exclude_program_id=prog["id"]
            )
            if picked is None:
                log(
                    "Cancelled type change: a specialization needs a parent "
                    "program. Keeping the previous type.",
                    "warning",
                )
                new_type = cur_type
                new_parent = cur_parent
            else:
                new_parent = picked
    else:
        # Non-specialization → parent must be NULL per the CHECK.
        new_parent = None

    # requires_specialization: only meaningful for majors. Preserved across
    # type toggles per ADR-048.
    new_requires_spec = cur_requires_spec
    if new_type == "major":
        log(
            f"  Current requires-specialization: {'Yes' if cur_requires_spec else 'No'}",
            "ui",
        )
        if prompt_yes_no("Change requires-specialization?", default=False):
            new_requires_spec = 1 if prompt_yes_no(
                "Does this major require a specialization?",
                default=bool(cur_requires_spec),
            ) else 0

    try:
        with conn:
            conn.execute(
                """
                UPDATE programs SET name = ?, description = ?, total_credits = ?,
                    type = ?, parent_program_id = ?, requires_specialization = ?
                WHERE id = ?
                """,
                (
                    new_name, new_desc, new_credits,
                    new_type, new_parent, new_requires_spec,
                    prog["id"],
                ),
            )
    except sqlite3.IntegrityError as e:
        # Two cases: name collision, or CHECK constraint failure (e.g.,
        # changing type to specialization with no parent — shouldn't happen
        # given the flow above, but defensive).
        msg = str(e).lower()
        if "unique" in msg:
            log(f"A program named '{new_name}' already exists for this school.", "warning")
        else:
            log(f"Update failed: {e}", "warning")
        return
    log(f"UPDATE programs id={prog['id']}", "debug")
    log("Program updated.", "success")


# --- internals: group-level --------------------------------------------------

def _add_group(conn: sqlite3.Connection, program_id: int) -> None:
    """Create a new requirement group within a program. The user is then dropped
    into the option-management sub-loop for that group.

    Per ADR-048: the `shareable` prompt is suppressed for `gen_ed`,
    `minor`, and `certification` programs since the type-driven override
    forces the value at audit time anyway. Other types (`major`,
    `specialization`, `other`) get the prompt with default 'no' (strict).
    """
    print()
    log("--- Add Requirement Group ---", "ui")
    name = prompt_optional("Group name (e.g., 'Required' or 'Choose one of') — blank for unnamed")
    rule_kind, rule_n = _prompt_rule_kind()

    # Per ADR-048: shareable prompt only for types that honor the flag.
    program_type = _program_type(conn, program_id)
    shareable = _prompt_shareable_for_type(program_type)

    # Display order: append to the end of the existing groups for this program.
    last_order = conn.execute(
        "SELECT COALESCE(MAX(display_order), -1) AS max_order FROM requirement_groups WHERE program_id = ?",
        (program_id,),
    ).fetchone()["max_order"]
    display_order = last_order + 1

    with conn:
        cur = conn.execute(
            """
            INSERT INTO requirement_groups
                (program_id, name, display_order, rule_kind, rule_n, shareable)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (program_id, name, display_order, rule_kind, rule_n, shareable),
        )
        group_id = cur.lastrowid
    log(
        f"INSERT requirement_groups id={group_id}: program_id={program_id}, "
        f"name={name!r}, rule_kind={rule_kind}, rule_n={rule_n}, shareable={shareable}",
        "debug",
    )
    log(f"Added group ({_format_rule(rule_kind, rule_n)}). Now add its options.", "success")
    _manage_group_options(conn, group_id)


def _edit_group(conn: sqlite3.Connection, school_id: int, program_id: int) -> None:
    """Pick a group to edit, then enter the group sub-loop (fields + options)."""
    group_id = _pick_group(conn, program_id)
    if group_id is None:
        return
    while True:
        g = conn.execute(
            "SELECT id, name, rule_kind, rule_n, shareable, program_id "
            "FROM requirement_groups WHERE id = ?",
            (group_id,),
        ).fetchone()
        if g is None:
            return
        print()
        log(f"--- Edit Group: {_format_group_header(g)} ---", "ui")
        options = _fetch_options(conn, group_id)
        if options:
            for opt in options:
                credits = _format_credits(opt["credits_min"], opt["credits_max"])
                log(
                    f"  - {opt['subject_code']} {opt['course_number']}: "
                    f"{opt['name']}  ({credits})",
                    "ui",
                )
        else:
            log("  (No options yet.)", "info")
        print()
        log("  1. Edit group name / rule", "menu")
        log("  2. Add option (course)", "menu")
        log("  3. Delete option", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                _edit_group_fields(conn, g)
            case "2":
                _add_option(conn, school_id, group_id)
            case "3":
                _delete_option(conn, group_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def _delete_group(conn: sqlite3.Connection, program_id: int) -> None:
    group_id = _pick_group(conn, program_id)
    if group_id is None:
        return
    g = conn.execute(
        "SELECT name, rule_kind, rule_n, shareable FROM requirement_groups WHERE id = ?",
        (group_id,),
    ).fetchone()
    n_options = conn.execute(
        "SELECT COUNT(*) AS n FROM requirement_options WHERE group_id = ?",
        (group_id,),
    ).fetchone()["n"]
    if n_options:
        log(
            f"Warning: this group has {n_options} option(s) — they'll be "
            "deleted with the group.",
            "warning",
        )
    if not prompt_yes_no(
        f"Delete group '{_format_group_header(g)}'?", default=False
    ):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM requirement_groups WHERE id = ?", (group_id,))
    log(f"DELETE requirement_groups id={group_id}", "debug")
    log("Group deleted.", "success")


def _edit_group_fields(conn: sqlite3.Connection, g: sqlite3.Row) -> None:
    """Rename group + change rule_kind / rule_n / shareable.

    Per ADR-048: the shareable prompt is suppressed for program types
    where the flag is overridden at audit time (gen_ed / minor /
    certification). For those types, the stored value is left as-is.
    """
    print()
    log("Press Enter to keep the current value for any field.", "info")

    name_display = g["name"] if g["name"] else "(none)"
    log(f"  Current name: {name_display}", "ui")
    name_input = log_input("New name (blank = keep, '-' = clear): ").strip()
    if name_input == "":
        new_name = g["name"]
    elif name_input == "-":
        new_name = None
    else:
        new_name = name_input

    log(f"  Current rule: {_format_rule(g['rule_kind'], g['rule_n'])}", "ui")
    if prompt_yes_no("Change rule?", default=False):
        new_kind, new_n = _prompt_rule_kind()
    else:
        new_kind, new_n = g["rule_kind"], g["rule_n"]

    program_type = _program_type(conn, g["program_id"])
    new_shareable = g["shareable"]
    if program_type in _TYPES_THAT_HONOR_SHAREABLE:
        log(
            f"  Current shareable: {'Yes' if g['shareable'] else 'No'}",
            "ui",
        )
        if prompt_yes_no("Change shareable?", default=False):
            new_shareable = 1 if prompt_yes_no(
                "Shareable across other programs?", default=bool(g["shareable"])
            ) else 0

    with conn:
        conn.execute(
            "UPDATE requirement_groups SET name = ?, rule_kind = ?, rule_n = ?, "
            "shareable = ? WHERE id = ?",
            (new_name, new_kind, new_n, new_shareable, g["id"]),
        )
    log(f"UPDATE requirement_groups id={g['id']}", "debug")
    log("Group updated.", "success")


def _manage_group_options(conn: sqlite3.Connection, group_id: int) -> None:
    """Drop the user into the option-management sub-loop for a group. Used right
    after Add Group so they can populate options without round-tripping back
    to the menu."""
    while True:
        g = conn.execute(
            "SELECT id, name, rule_kind, rule_n, shareable FROM requirement_groups WHERE id = ?",
            (group_id,),
        ).fetchone()
        if g is None:
            return
        print()
        log(f"--- Group Options: {_format_group_header(g)} ---", "ui")
        options = _fetch_options(conn, group_id)
        if options:
            for opt in options:
                credits = _format_credits(opt["credits_min"], opt["credits_max"])
                log(
                    f"  - {opt['subject_code']} {opt['course_number']}: "
                    f"{opt['name']}  ({credits})",
                    "ui",
                )
        else:
            log("  (No options yet.)", "info")
        print()
        log("  1. Add option (course)", "menu")
        log("  2. Delete option", "menu")
        log("  0. Done", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                # Look up the school via the program FK chain.
                school_id = conn.execute(
                    """
                    SELECT p.school_id AS sid
                    FROM programs p
                    JOIN requirement_groups rg ON rg.program_id = p.id
                    WHERE rg.id = ?
                    """,
                    (group_id,),
                ).fetchone()["sid"]
                _add_option(conn, school_id, group_id)
            case "2":
                _delete_option(conn, group_id)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


# --- internals: option-level -------------------------------------------------

def _add_option(conn: sqlite3.Connection, school_id: int, group_id: int) -> None:
    """Pick a course from the catalog (subject-first picker, reused from
    course_catalog.py) and add it as an option."""
    # Build the already-picked list so the picker excludes them.
    already = [
        r["course_id"]
        for r in conn.execute(
            "SELECT course_id FROM requirement_options WHERE group_id = ?",
            (group_id,),
        ).fetchall()
    ]
    course_id = _pick_course_for_requirement(
        conn, school_id, exclude_course_id=None, already_picked=already
    )
    # The picker returns sentinels for done/back. None means cancel.
    if course_id in (None, "_DONE_"):
        return
    notes = prompt_optional("Notes for this option (optional)")
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO requirement_options (group_id, course_id, notes) VALUES (?, ?, ?)",
                (group_id, course_id, notes),
            )
    except sqlite3.IntegrityError:
        log("That course is already an option in this group.", "warning")
        return
    log(
        f"INSERT requirement_options id={cur.lastrowid}: group_id={group_id}, course_id={course_id}",
        "debug",
    )
    log("Option added.", "success")


def _delete_option(conn: sqlite3.Connection, group_id: int) -> None:
    options = _fetch_options(conn, group_id)
    if not options:
        log("(No options to delete.)", "info")
        return
    option_id = prompt_pick(
        "Option to delete",
        [
            (
                opt["id"],
                f"{opt['subject_code']} {opt['course_number']}: {opt['name']}  "
                f"({_format_credits(opt['credits_min'], opt['credits_max'])})",
            )
            for opt in options
        ],
    )
    picked = next(opt for opt in options if opt["id"] == option_id)
    if not prompt_yes_no(
        f"Delete option '{picked['subject_code']} {picked['course_number']}'?",
        default=False,
    ):
        log("Cancelled.", "info")
        return
    with conn:
        conn.execute("DELETE FROM requirement_options WHERE id = ?", (option_id,))
    log(f"DELETE requirement_options id={option_id}", "debug")
    log("Option deleted.", "success")


# --- prompt helpers + formatters --------------------------------------------

def _prompt_program_type(default_value: str | None = None) -> str:
    """Prompt for a program's `type` value (per ADR-048).

    The picker uses the canonical _PROGRAM_TYPES order so the labels match
    every other type-rendering surface in the app.
    """
    label = "Program type"
    if default_value is not None:
        label = f"Program type (current: {_PROGRAM_TYPE_LABEL.get(default_value, default_value)})"
    return prompt_pick(
        label,
        [(value, _PROGRAM_TYPE_LABEL[value]) for value, _ in _PROGRAM_TYPES],
    )  # type: ignore[return-value]


def _pick_parent_program(
    conn: sqlite3.Connection,
    school_id: int,
    *,
    exclude_program_id: int | None = None,
) -> int | None:
    """Pick a parent program for a specialization (same school, non-spec).

    Specializations of specializations aren't supported (no model for it),
    so the picker filters out type='specialization'. `exclude_program_id`
    skips the program currently being edited (a program can't be its own
    parent).

    Returns None when there are no eligible parents (caller treats as
    "cancel the spec creation / type change").
    """
    rows = conn.execute(
        f"""
        SELECT id, name, type
        FROM programs
        WHERE school_id = ?
          AND type != 'specialization'
          {'AND id != ?' if exclude_program_id is not None else ''}
        ORDER BY name
        """,
        (school_id, exclude_program_id) if exclude_program_id is not None else (school_id,),
    ).fetchall()
    if not rows:
        log(
            "(No eligible parent programs at this school. A specialization's "
            "parent must be a non-specialization program in the same school.)",
            "info",
        )
        return None
    options: list[tuple[object, str]] = [
        (r["id"], f"{r['name']}  [{_PROGRAM_TYPE_LABEL.get(r['type'], r['type'])}]")
        for r in rows
    ]
    options.append(("_BACK_", "(back)"))
    choice = prompt_pick("Parent program", options)
    if choice == "_BACK_":
        return None
    return choice  # type: ignore[return-value]


def _program_name(conn: sqlite3.Connection, program_id: int) -> str | None:
    """Best-effort lookup of a program's name by id (None if missing)."""
    row = conn.execute(
        "SELECT name FROM programs WHERE id = ?", (program_id,)
    ).fetchone()
    return row["name"] if row else None


def prog_school_id(conn: sqlite3.Connection, program_id: int) -> int:
    """Resolve a program's school_id. Used by edit flows that don't carry
    school_id through their call signature."""
    row = conn.execute(
        "SELECT school_id FROM programs WHERE id = ?", (program_id,)
    ).fetchone()
    return int(row["school_id"])


def _program_type(conn: sqlite3.Connection, program_id: int) -> str:
    """Resolve a program's `type` value. Used by group flows to decide
    whether to prompt for `shareable`."""
    row = conn.execute(
        "SELECT type FROM programs WHERE id = ?", (program_id,)
    ).fetchone()
    return row["type"] if row else "major"  # defensive fallback


def _prompt_shareable_for_type(program_type: str, default: bool = False) -> int:
    """Prompt for `shareable` only when the program's type honors the flag
    (per ADR-048's type-driven override table). Otherwise return 0 — the
    audit-time override (`_compute_effective_shareable`) will apply the
    real semantics regardless of stored value, but 0 is the "no surprise"
    authoring intent.
    """
    if program_type not in _TYPES_THAT_HONOR_SHAREABLE:
        # gen_ed / minor / certification — audit overrides at runtime, no
        # need to ask. Inform the user so they're not confused why no
        # prompt appeared.
        if program_type == "gen_ed":
            log(
                "(Gen-Ed groups never share with other programs — no prompt.)",
                "info",
            )
        elif program_type in ("minor", "certification"):
            log(
                f"({_PROGRAM_TYPE_LABEL[program_type]} groups always share "
                "with other programs — no prompt.)",
                "info",
            )
        return 0
    return 1 if prompt_yes_no(
        "Shareable across other programs?", default=default
    ) else 0


def _prompt_rule_kind() -> tuple[str, int | None]:
    """Prompt for a group's rule_kind (and rule_n where required)."""
    kind = prompt_pick(
        "Rule type",
        [
            ("all", "All listed courses required"),
            ("choose_n_courses", "Choose N courses from the list"),
            ("choose_n_credits", "Choose N credits from the list"),
        ],
    )
    if kind == "all":
        return "all", None
    if kind == "choose_n_courses":
        n = prompt_int("How many courses must be chosen?", minimum=1)
        return "choose_n_courses", n
    n = prompt_int("How many credits must be chosen?", minimum=1)
    return "choose_n_credits", n


def _format_rule(rule_kind: str, rule_n: int | None) -> str:
    if rule_kind == "all":
        return "all required"
    if rule_kind == "choose_n_courses":
        return f"choose {rule_n} course{'s' if rule_n != 1 else ''}"
    return f"choose {rule_n} credit{'s' if rule_n != 1 else ''}"


def _format_group_header(g: sqlite3.Row) -> str:
    """Render a group header line.

    Per ADR-048: groups may carry `shareable=1`. We surface that as a
    `[shareable]` annotation when the stored flag is set. The audit-time
    *effective* shareable can differ (gen_ed forces 0; minor / cert force 1)
    — that's a runtime override; this string shows authoring intent.

    `g` may or may not have the `shareable` column depending on the SELECT
    that produced it. Use a defensive `.keys()` check for forward compat.
    """
    rule = _format_rule(g["rule_kind"], g["rule_n"])
    shareable_suffix = ""
    if "shareable" in g.keys() and g["shareable"]:
        shareable_suffix = "  [shareable]"
    if g["name"]:
        return f"{g['name']}  [{rule}]{shareable_suffix}"
    return f"[{rule}]{shareable_suffix}"


# --- pickers + fetch helpers -------------------------------------------------

def _pick_program(
    conn: sqlite3.Connection, school_id: int, *, label: str
) -> int | None:
    rows = conn.execute(
        "SELECT id, name FROM programs WHERE school_id = ? ORDER BY name",
        (school_id,),
    ).fetchall()
    if not rows:
        log("(No programs defined for this school yet.)", "info")
        return None
    options: list[tuple[object, str]] = [(r["id"], r["name"]) for r in rows]
    options.append(("_BACK_", "(back)"))
    choice = prompt_pick(label, options)
    if choice == "_BACK_":
        return None
    return choice  # type: ignore[return-value]


def _pick_group(conn: sqlite3.Connection, program_id: int) -> int | None:
    groups = _fetch_groups(conn, program_id)
    if not groups:
        log("(No groups in this program yet.)", "info")
        return None
    return prompt_pick(  # type: ignore[return-value]
        "Group",
        [(g["id"], _format_group_header(g)) for g in groups],
    )


def _fetch_groups(conn: sqlite3.Connection, program_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, name, display_order, rule_kind, rule_n, shareable
        FROM requirement_groups
        WHERE program_id = ?
        ORDER BY display_order, id
        """,
        (program_id,),
    ).fetchall()


def _fetch_options(conn: sqlite3.Connection, group_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT ro.id, ro.notes, cc.id AS course_id,
               cc.course_number, cc.name, cc.credits_min, cc.credits_max,
               s.code AS subject_code
        FROM requirement_options ro
        JOIN course_catalog cc ON ro.course_id = cc.id
        JOIN subjects s ON cc.subject_id = s.id
        WHERE ro.group_id = ?
        ORDER BY s.code, cc.course_number
        """,
        (group_id,),
    ).fetchall()


def _format_credits(credits_min: int, credits_max: int) -> str:
    """Render a course's credit range. Fixed-credit shows `3 cr`; variable
    shows `1–3 cr`. Used in option-listing surfaces (per 2026-04-29 — Eric
    asked for credits alongside course names so picking 6-credit etc.
    requirement groups isn't blind."""
    if credits_min == credits_max:
        return f"{credits_min} cr"
    return f"{credits_min}–{credits_max} cr"

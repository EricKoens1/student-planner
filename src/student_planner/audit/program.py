"""Program audit (per ADR-045).

Walks a program's `requirement_groups` / `requirement_options` against
the student's transcript-of-record (`classes` rows) and returns a
satisfaction breakdown — both as a pure-function dict (`evaluate_program`)
and as two interactive views (`audit_assigned_programs_view` for
assigned programs and `whatif_program_view` for any program at the
user's current school).

Satisfaction model (matches ADR-039 prereq-audit conventions):

  - Completed-non-replaced: requires `final_grade ≥ school.passing_grade`
    via gpa_points lookup; NULL passing_grade = any letter passes.
    Non-GPA codes (CR / P) per ADR-043 accepted when passing_grade is
    NULL, rejected when numeric.
  - In-progress / planned / registered: count as satisfying with a
    `(in progress)` / `(planned)` / `(registered)` marker so the user
    can see what's projected vs. earned.
  - Withdrawn / dropped: never satisfy.
  - Replaced classes (per ADR-007): excluded; only the replacement
    counts.
  - Cross-school equivalence (per ADR-040): satisfying class lookup
    matches by `(subject_code, course_number)`, not by direct
    `catalog_course_id` equality, so an STC-taken ENGL 101 satisfies a
    DSU-program option pointing at DSU's ENGL 101.

Group rule dispatch:

  - `all`: every option must be satisfied.
  - `choose_n_courses`: at least N options satisfied.
  - `choose_n_credits`: sum of satisfied options' actual class credits
    must reach N. Variable-credit catalog courses use the *class's*
    `credits` value (per the registrar's transcript number), not the
    catalog's `credits_min`.

The "also satisfies" cross-program annotation (used by
`whatif_program_view`) is filtered to *assigned* programs only and
excludes the program currently being audited.
"""
from __future__ import annotations

import sqlite3
from typing import Any

from color_logger import log, log_input

from student_planner._prompt import prompt_pick
from student_planner.classes import format_class_code, format_semester
from student_planner.programs import _PROGRAM_TYPE_LABEL


# Marker strings for class status (kept short — they trail the satisfying
# class line in rendered output, e.g. "CSC 250 Fall 2024 (in progress)").
_STATUS_MARKERS: dict[str, str] = {
    "in_progress": "(in progress)",
    "planned": "(planned)",
    "registered": "(registered)",
}

# Order used to pick the "best" satisfying class when multiple records
# match the same (subject, number). Completed beats projected.
_STATUS_PRIORITY: dict[str, int] = {
    "completed": 0,
    "in_progress": 1,
    "registered": 2,
    "planned": 3,
}

# Per ADR-048 § Locked answers Q1: render order for grouping assigned
# programs in the audit view, by `programs.type`. Specializations sit
# between Majors and Minors so the user reads parent-major immediately
# before its track. Mirrors `student_info._TYPE_RENDER_ORDER` (kept
# duplicated to avoid an import cycle through programs.py).
_TYPE_RENDER_ORDER: list[str] = [
    "major",
    "specialization",
    "minor",
    "certification",
    "gen_ed",
    "other",
]


# Per ADR-048 § Type-driven sharing rules: gen_ed always non-shareable;
# minor / certification always shareable; major / specialization / other
# honor the per-group `shareable` flag. The Add/Edit Group flow already
# suppresses the prompt for the override types, so the stored value for
# those is whatever the migration default left it (0). The audit-time
# override below applies the real semantics regardless of stored value.
_TYPES_FORCE_NON_SHAREABLE: frozenset[str] = frozenset({"gen_ed"})
_TYPES_FORCE_SHAREABLE: frozenset[str] = frozenset({"minor", "certification"})


def _compute_effective_shareable(program_type: str, group_shareable: int | bool) -> bool:
    """Resolve a group's effective shareable status (per ADR-048 § Type-driven
    sharing rules).

    The truth table:
      - gen_ed → always False (Gen-Ed groups never share — once a class
        satisfies a Gen-Ed group it's "consumed" and can't ALSO satisfy a
        non-shareable major elective).
      - minor → always True (minors are add-ons; classes count for the
        minor without being consumed).
      - certification → always True (same logic as minor).
      - major / specialization / other → honor the authored flag.

    `group_shareable` accepts int (DB column value) or bool. Unknown
    program types fall back to honoring the flag (defensive — schema
    CHECK forbids them anyway).
    """
    if program_type in _TYPES_FORCE_NON_SHAREABLE:
        return False
    if program_type in _TYPES_FORCE_SHAREABLE:
        return True
    return bool(group_shareable)


# --- Public: pure evaluation ---------------------------------------------


def evaluate_program(
    conn: sqlite3.Connection,
    program_id: int,
    *,
    consumed_class_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Compute the audit result for a single program.

    Returns a structured dict — see ADR-045 § Audit engine for the shape.
    No DB writes. Both view flows render from this same dict.

    Per ADR-048: `consumed_class_ids` is the set of class ids that have
    already been "consumed" by a non-shareable group in some other
    program (per the cross-program consumption pass — orchestrator wires
    this in step 4). When supplied, those classes are filtered out of
    `_class_satisfies_option`'s candidate pool, with the same effect as
    if they weren't on the transcript at all for this program. Used by
    `whatif_program_view` (per ADR-048 Q4) to make the what-if respect
    what currently-assigned programs have already claimed.

    Result shape additions (per ADR-048):
      - `program.type`, `program.parent_program_id`, `program.requires_specialization`
        — new columns surfaced for renderer use.
      - per-group `shareable` (authored intent) and `effective_shareable`
        (post-type-override, per `_compute_effective_shareable`).
    """
    program = conn.execute(
        """
        SELECT p.id, p.name, p.school_id, p.total_credits,
               p.type, p.parent_program_id, p.requires_specialization,
               s.abbreviation AS school_abbr, s.name AS school_name,
               s.passing_grade
        FROM programs p
        JOIN schools s ON s.id = p.school_id
        WHERE p.id = ?
        """,
        (program_id,),
    ).fetchone()
    if program is None:
        raise ValueError(f"No program with id={program_id}")

    groups_raw = conn.execute(
        """
        SELECT id, name, display_order, rule_kind, rule_n, shareable
        FROM requirement_groups
        WHERE program_id = ?
        ORDER BY display_order, id
        """,
        (program_id,),
    ).fetchall()

    # Pass 1: collect groups + options + candidate matches (per ADR-045
    # `_class_satisfies_option`). We track both the candidate match and
    # the eventual allocated match — the allocator (per ADR-046) decides
    # which group each candidate ultimately belongs to so a single class
    # cannot double-count across groups in the same program.
    groups_out: list[dict[str, Any]] = []
    for g in groups_raw:
        options_raw = conn.execute(
            """
            SELECT ro.id AS option_id, ro.notes AS option_notes,
                   ro.course_id,
                   subj.code AS subject_code, cc.course_number,
                   cc.name AS course_name,
                   cc.credits_min, cc.credits_max
            FROM requirement_options ro
            JOIN course_catalog cc ON cc.id = ro.course_id
            JOIN subjects subj ON subj.id = cc.subject_id
            WHERE ro.group_id = ?
            ORDER BY subj.code, cc.course_number
            """,
            (g["id"],),
        ).fetchall()

        options_out: list[dict[str, Any]] = []
        for o in options_raw:
            match = _class_satisfies_option(
                conn,
                subject_code=o["subject_code"],
                course_number=o["course_number"],
                target_passing_grade=program["passing_grade"],
                consumed_class_ids=consumed_class_ids,
            )
            options_out.append(
                {
                    "option_id": o["option_id"],
                    "course_id": o["course_id"],
                    "subject_code": o["subject_code"],
                    "course_number": o["course_number"],
                    "course_name": o["course_name"],
                    "credits_min": o["credits_min"],
                    "credits_max": o["credits_max"],
                    "_candidate": match,  # set by _class_satisfies_option (or None)
                    "match": None,  # set by allocator
                    "match_reassigned_to": None,  # set by allocator
                }
            )

        effective_shareable = _compute_effective_shareable(
            program["type"], g["shareable"]
        )
        groups_out.append(
            {
                "group_id": g["id"],
                "name": g["name"],
                "rule_kind": g["rule_kind"],
                "rule_n": g["rule_n"],
                "display_order": g["display_order"],
                "shareable": bool(g["shareable"]),  # authored intent
                "effective_shareable": effective_shareable,  # post-type-override
                "options": options_out,
            }
        )

    # Pass 2: run the allocator (per ADR-046). Mutates each option's
    # `match` and `match_reassigned_to` in place.
    _allocate_satisfying_classes(groups_out)

    # Pass 3: compute per-group satisfaction now that allocation is final.
    for group in groups_out:
        agg = _aggregate_group_satisfaction(group, group["options"])
        group.update(agg)
        # The internal _candidate field served allocation; drop it from
        # the public result shape.
        for o in group["options"]:
            o.pop("_candidate", None)
        # display_order was needed by the allocator for tie-break; not
        # part of the documented result shape.
        group.pop("display_order", None)

    satisfied_groups = sum(1 for g in groups_out if g["satisfied"])
    return {
        "program": {
            "id": program["id"],
            "name": program["name"],
            "school_id": program["school_id"],
            "school_abbr": program["school_abbr"],
            "school_name": program["school_name"],
            "total_credits": program["total_credits"],
            "type": program["type"],
            "parent_program_id": program["parent_program_id"],
            "requires_specialization": bool(program["requires_specialization"]),
        },
        "groups": groups_out,
        "summary": {
            "satisfied_groups": satisfied_groups,
            "total_groups": len(groups_out),
            # Note: `fully_satisfied` here reflects only this program's own
            # groups. Per ADR-048 § Audit composition, a major with
            # `requires_specialization=True` ALSO requires an assigned +
            # satisfied specialization — that's a cross-program check the
            # orchestrator (step 4) layers on top via
            # `_check_specialization_requirement`. The single-program API
            # leaves the spec composition out of `fully_satisfied` so
            # callers can use the per-program result independently.
            "fully_satisfied": satisfied_groups == len(groups_out) and len(groups_out) > 0,
        },
    }


# --- Public: cross-program orchestrator (ADR-048) -------------------------


# Consumption-pass ordering tiers (per ADR-048 § Consumption-pass ordering).
# Lower tier consumes first. Tier 0 = gen_ed; tier 1 = major + specialization
# (with specs ordered after their parents within the tier); tier 2 = other.
# Tier 99 = minor / certification (never consume — only read the consumed set).
_CONSUMPTION_TIER: dict[str, int] = {
    "gen_ed": 0,
    "major": 1,
    "specialization": 1,
    "other": 2,
    "minor": 99,
    "certification": 99,
}


def evaluate_assigned_programs(
    conn: sqlite3.Connection,
) -> dict[int, dict[str, Any]]:
    """Audit every assigned program with cross-program sharing rules applied.

    Returns `{program_id: evaluation}` where each `evaluation` is the
    `evaluate_program` result shape (per ADR-045) plus the ADR-048
    additions:
      - `program.type`, `program.parent_program_id`,
        `program.requires_specialization` (already in evaluate_program).
      - `spec_requirement` (dict, per `_check_specialization_requirement`)
        — non-trivial only for majors with requires_specialization=True.
      - `summary.composed_fully_satisfied` (bool) — the single-program
        `fully_satisfied` ANDed with spec satisfaction (when the major
        requires one). For non-majors and majors without the flag, this
        equals `summary.fully_satisfied` exactly.

    Pipeline (per ADR-048):
      1. Load all assigned programs.
      2. Walk tiers in order (gen_ed → major + specialization → other →
         minor / certification). For each tier:
           a. Evaluate every program in the tier with the running
              cross-program consumed set respected. The consumed set
              passed in excludes the programs's *own* prior contribution
              so the per-program allocator stays in charge of within-
              program scarcity.
           b. For each group in the tier whose effective_shareable is
              False, add its allocator-assigned classes to the running
              consumed set (under the program's id).
         Tier 99 (minor / certification) programs are evaluated last
         and never contribute to the consumed set — they only read it.
      3. Compose specialization requirement onto each major's result.

    No DB writes. Empty result if no programs are assigned.

    Determinism: tier order is fixed (`_CONSUMPTION_TIER`); within a
    tier, ordering is by `program.id`. Specializations sort after their
    parent because we order by `program.id` ascending and ADR-048 § 3
    requires the parent to exist when a spec is created (specs get
    higher ids).
    """
    assigned_rows = conn.execute(
        """
        SELECT sp.program_id, p.type, p.parent_program_id
        FROM student_programs sp
        JOIN programs p ON p.id = sp.program_id
        ORDER BY p.id
        """
    ).fetchall()
    if not assigned_rows:
        return {}

    program_ids: list[int] = [r["program_id"] for r in assigned_rows]
    program_types: dict[int, str] = {
        r["program_id"]: r["type"] for r in assigned_rows
    }

    # Group programs by tier; within each tier preserve program-id ascending.
    by_tier: dict[int, list[int]] = {}
    for pid in program_ids:
        tier = _CONSUMPTION_TIER.get(program_types[pid], 99)
        by_tier.setdefault(tier, []).append(pid)

    # Walk tiers in order. The running consumed set accumulates across
    # tiers; each program is evaluated with its own contribution
    # excluded so the within-program allocator stays in charge.
    consumed_by_program: dict[int, set[int]] = {pid: set() for pid in program_ids}
    final: dict[int, dict[str, Any]] = {}

    def consumed_for(pid: int) -> set[int]:
        # Per ADR-048: minor and certification programs always share —
        # they READ no consumption (and per the tier walk below, they
        # also write no consumption). Skipping the union here is what
        # makes "a class satisfying a minor while ALSO satisfying a
        # major's non-shareable group" work end-to-end.
        if _CONSUMPTION_TIER.get(program_types[pid], 99) >= 99:
            return set()
        result: set[int] = set()
        for other_pid, ids in consumed_by_program.items():
            if other_pid == pid:
                continue
            result |= ids
        return result

    for tier in sorted(by_tier.keys()):
        for pid in by_tier[tier]:
            evaluation = evaluate_program(
                conn, pid, consumed_class_ids=consumed_for(pid)
            )
            final[pid] = evaluation
            # Tier 99 never consumes.
            if tier >= 99:
                continue
            # For non-shareable groups in this program, mark allocated
            # classes consumed (by this program) so subsequent tiers'
            # programs see them excluded.
            for group in evaluation["groups"]:
                if group["effective_shareable"]:
                    continue
                for option in group["options"]:
                    if option["match"] is not None:
                        consumed_by_program[pid].add(option["match"]["class_id"])

    second_pass: dict[int, dict[str, Any]] = final

    # Step 5: spec composition. For majors with requires_specialization=1,
    # AND `fully_satisfied` with the assigned spec's satisfaction.
    for pid, evaluation in second_pass.items():
        spec_req = _check_specialization_requirement(
            conn, pid, evaluations=second_pass
        )
        evaluation["spec_requirement"] = spec_req
        own_fully = evaluation["summary"]["fully_satisfied"]
        if spec_req["required"]:
            evaluation["summary"]["composed_fully_satisfied"] = (
                own_fully and spec_req["status"] == "satisfied"
            )
        else:
            evaluation["summary"]["composed_fully_satisfied"] = own_fully

    return second_pass


def compute_consumed_class_ids(
    conn: sqlite3.Connection,
    *,
    evaluations: dict[int, dict[str, Any]] | None = None,
) -> set[int]:
    """Return the set of class ids consumed by non-shareable groups in
    currently-assigned programs (per ADR-048 § Cross-program consumption).

    Used by `whatif_program_view` (per ADR-048 Q4) to make the what-if
    respect what currently-assigned programs have already claimed —
    consumed classes are filtered out of the candidate pool when
    `evaluate_program(consumed_class_ids=...)` runs against the
    hypothetical program.

    `evaluations` accepts a pre-computed orchestrator output to avoid a
    duplicate run when the caller already has it; passes `None` to
    compute fresh. Tier-99 programs (minor, certification) never
    contribute to the consumed set.
    """
    if evaluations is None:
        evaluations = evaluate_assigned_programs(conn)
    consumed: set[int] = set()
    for ev in evaluations.values():
        ptype = ev["program"]["type"]
        if _CONSUMPTION_TIER.get(ptype, 99) >= 99:
            continue
        for group in ev["groups"]:
            if group["effective_shareable"]:
                continue
            for option in group["options"]:
                if option["match"] is not None:
                    consumed.add(option["match"]["class_id"])
    return consumed


# --- Internal: per-option satisfaction lookup ----------------------------


def _class_satisfies_option(
    conn: sqlite3.Connection,
    subject_code: str,
    course_number: str,
    target_passing_grade: str | None,
    *,
    consumed_class_ids: set[int] | None = None,
) -> dict[str, Any] | None:
    """Find the best class in the user's records that satisfies an option.

    Matches by `(subject_code, course_number)` per ADR-040 — this is what
    makes cross-school transfer credit work (an STC ENGL 101 satisfies
    a DSU program's ENGL 101 option). Returns None if no class matches
    or the only matches are withdrawn/dropped/replaced/below-threshold.

    Best-match priority: completed > in_progress > registered > planned.
    Among completed, picks the highest-grade one (gpa_points DESC, NULLs
    last) — typically there's just one but a retake replacement may
    leave multiple legal candidates.

    Per ADR-048: `consumed_class_ids` (when provided) excludes those class
    ids from the candidate pool — same effect as if those classes weren't
    on the transcript for this audit. Set by the cross-program
    consumption pass (step 4 orchestrator) and passed through evaluate_program.
    """
    rows = conn.execute(
        """
        SELECT c.id AS class_id, c.school_id, c.status, c.final_grade, c.credits,
               c.semester_year, c.semester_season,
               s.abbreviation AS school_abbr,
               s.passing_grade AS class_school_passing_grade,
               gse.gpa_points AS earned_points,
               gse.letter AS earned_letter
        FROM classes c
        JOIN course_catalog cc ON cc.id = c.catalog_course_id
        JOIN subjects subj ON subj.id = cc.subject_id
        JOIN schools s ON s.id = c.school_id
        LEFT JOIN grade_scale_entries gse
               ON gse.scale_id = s.grade_scale_id
              AND gse.letter = c.final_grade
        WHERE subj.code = ?
          AND cc.course_number = ?
          AND c.replaced_by_class_id IS NULL
          AND c.status NOT IN ('withdrawn', 'dropped')
        """,
        (subject_code, course_number),
    ).fetchall()

    candidates: list[dict[str, Any]] = []
    for r in rows:
        # Per ADR-048: skip classes already consumed by a non-shareable
        # group elsewhere (cross-program consumption pass).
        if consumed_class_ids is not None and r["class_id"] in consumed_class_ids:
            continue
        status = r["status"]
        if status == "completed":
            # Use the satisfying class's own school's passing grade (per ADR-040).
            if not _grade_satisfies_threshold(
                conn,
                school_id=r["school_id"],
                final_grade=r["final_grade"],
                passing_grade=r["class_school_passing_grade"],
            ):
                continue
        candidates.append(
            {
                "class_id": r["class_id"],
                "status": status,
                "school_abbr": r["school_abbr"],
                "school_id": r["school_id"],
                "final_grade": r["final_grade"],
                "credits": r["credits"],
                "semester_year": r["semester_year"],
                "semester_season": r["semester_season"],
                "earned_points": r["earned_points"],
                "marker": _STATUS_MARKERS.get(status),
            }
        )

    if not candidates:
        return None

    def sort_key(c: dict[str, Any]) -> tuple[int, float]:
        # Lower is better. Status priority first; among completed,
        # rank by gpa_points DESC (so negate). Non-numeric earned_points
        # (None — non-GPA codes like CR / P) sort last among completed.
        prio = _STATUS_PRIORITY.get(c["status"], 99)
        if c["status"] == "completed" and c["earned_points"] is not None:
            return (prio, -float(c["earned_points"]))
        return (prio, 0.0)

    candidates.sort(key=sort_key)
    return candidates[0]


def _grade_satisfies_threshold(
    conn: sqlite3.Connection,
    school_id: int,
    final_grade: str | None,
    passing_grade: str | None,
) -> bool:
    """Whether `final_grade` meets the school's passing-grade threshold.

    Mirrors `audit.prereq._grade_satisfies_threshold` semantics:
      - NULL `passing_grade` → any letter passes (including non-GPA
        codes like CR / P per ADR-043).
      - Numeric `passing_grade` → look up gpa_points for both letters
        in the school's scale, compare. Non-GPA codes (NULL points)
        fail the comparison and are rejected.
      - Letter not in scale → fail (defensive; shouldn't happen in
        practice with current schemas).
    """
    if final_grade is None:
        return False
    if passing_grade is None:
        # Any letter passes — provided it exists in the scale.
        row = conn.execute(
            """
            SELECT 1
            FROM grade_scale_entries gse
            JOIN schools s ON s.grade_scale_id = gse.scale_id
            WHERE s.id = ? AND gse.letter = ?
            """,
            (school_id, final_grade),
        ).fetchone()
        return row is not None

    earned = conn.execute(
        """
        SELECT gse.gpa_points
        FROM grade_scale_entries gse
        JOIN schools s ON s.grade_scale_id = gse.scale_id
        WHERE s.id = ? AND gse.letter = ?
        """,
        (school_id, final_grade),
    ).fetchone()
    threshold = conn.execute(
        """
        SELECT gse.gpa_points
        FROM grade_scale_entries gse
        JOIN schools s ON s.grade_scale_id = gse.scale_id
        WHERE s.id = ? AND gse.letter = ?
        """,
        (school_id, passing_grade),
    ).fetchone()
    if earned is None or threshold is None:
        return False
    if earned["gpa_points"] is None:
        # Non-GPA code — can't compare against a numeric threshold.
        return False
    if threshold["gpa_points"] is None:
        # Threshold itself is a non-GPA code — should be filtered out
        # at picker time, but defensively treat as "any letter passes".
        return True
    return float(earned["gpa_points"]) >= float(threshold["gpa_points"])


# --- Per ADR-048: specialization-requirement composition -------------------


def _check_specialization_requirement(
    conn: sqlite3.Connection,
    program_id: int,
    evaluations: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve a major's `requires_specialization` state for the audit.

    Returns a dict with the keys:
      - `required` (bool): does this program require a specialization?
        False for non-major types or majors with `requires_specialization=0`.
      - `assigned_spec_id` (int | None): the specialization assigned to
        the student that points at this program (parent_program_id =
        this program_id). None if no specialization is assigned.
      - `assigned_spec_name` (str | None): display name for renderer use.
      - `assigned_spec_satisfied` (bool | None): True/False when an
        assigned spec exists and `evaluations` supplies its result;
        None when no spec is assigned or no evaluation was provided.
      - `status` (str): one of:
          * `not_required` — program isn't a major or doesn't require a spec.
          * `missing` — required but no spec is assigned.
          * `assigned_unsatisfied` — spec assigned but its own audit isn't
            fully satisfied.
          * `satisfied` — spec assigned AND fully satisfied.

    `evaluations` is an optional `{program_id: evaluate_program_result}`
    map. The orchestrator (step 4) populates this with all assigned
    programs' audits in one go; standalone callers (e.g. unit tests for
    this helper) can pass `None` to accept the missing-evaluation case
    or pass a partial map. When the assigned spec exists in `evaluations`,
    its `summary.fully_satisfied` is the answer; when missing, the
    helper returns `assigned_spec_satisfied=None` and `status` based on
    whether a spec is even assigned.
    """
    program = conn.execute(
        "SELECT type, requires_specialization FROM programs WHERE id = ?",
        (program_id,),
    ).fetchone()
    if program is None:
        # Defensive: caller passed an unknown id. Treat as not-required.
        return {
            "required": False,
            "assigned_spec_id": None,
            "assigned_spec_name": None,
            "assigned_spec_satisfied": None,
            "status": "not_required",
        }

    required = (
        program["type"] == "major" and bool(program["requires_specialization"])
    )
    if not required:
        return {
            "required": False,
            "assigned_spec_id": None,
            "assigned_spec_name": None,
            "assigned_spec_satisfied": None,
            "status": "not_required",
        }

    # Look for an assigned specialization pointing at this program. The
    # orchestrator's UNIQUE(program_id) on student_programs means at most
    # one spec-row of this kind can exist per student; LIMIT 1 is just
    # belt-and-suspenders.
    row = conn.execute(
        """
        SELECT p.id, p.name
        FROM student_programs sp
        JOIN programs p ON p.id = sp.program_id
        WHERE p.type = 'specialization'
          AND p.parent_program_id = ?
        LIMIT 1
        """,
        (program_id,),
    ).fetchone()
    if row is None:
        return {
            "required": True,
            "assigned_spec_id": None,
            "assigned_spec_name": None,
            "assigned_spec_satisfied": None,
            "status": "missing",
        }

    spec_id = row["id"]
    spec_name = row["name"]
    spec_satisfied: bool | None = None
    if evaluations is not None and spec_id in evaluations:
        spec_satisfied = bool(
            evaluations[spec_id]["summary"]["fully_satisfied"]
        )

    if spec_satisfied is True:
        status = "satisfied"
    elif spec_satisfied is False:
        status = "assigned_unsatisfied"
    else:
        # No evaluation provided — can't say satisfied or not from here.
        # The orchestrator always provides one; standalone callers get
        # the conservative "we know it's assigned but can't confirm"
        # signal. Renderer treats this same as assigned_unsatisfied
        # (i.e., not fully satisfied) per ADR-048's "spec must be fully
        # satisfied for parent to compose to satisfied".
        status = "assigned_unsatisfied"

    return {
        "required": True,
        "assigned_spec_id": spec_id,
        "assigned_spec_name": spec_name,
        "assigned_spec_satisfied": spec_satisfied,
        "status": status,
    }


# --- Internal: group rule dispatch ---------------------------------------


def _aggregate_group_satisfaction(
    group: sqlite3.Row,
    options: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute a group's satisfaction state from its (already-matched)
    options. Returns the keys merged into the group's audit dict.

    rule_kind dispatch:
      - `all`: every option satisfied → group satisfied.
      - `choose_n_courses`: at least rule_n options matched → satisfied.
        Progress reports satisfied / required courses.
      - `choose_n_credits`: sum of *class* credits over satisfied
        options must reach rule_n. Uses the satisfying class's actual
        `classes.credits` value, not the catalog's bounds, because that
        matches the transcript number the registrar credits.
    """
    rule_kind = group["rule_kind"]
    rule_n = group["rule_n"]
    matched = [o for o in options if o["match"] is not None]

    satisfied_count = len(matched)
    total_count = len(options)
    earned_credits = sum(int(o["match"]["credits"] or 0) for o in matched)

    if rule_kind == "all":
        satisfied = satisfied_count == total_count and total_count > 0
        # Required = total options. Required credits = sum of credits_min
        # across all options (informational only; the rule is option-count
        # based, not credit based).
        required_credits = sum(
            int(o["credits_min"] or 0) for o in options
        )
        return {
            "satisfied": satisfied,
            "satisfied_count": satisfied_count,
            "required_count": total_count,
            "earned_credits": earned_credits,
            "required_credits": required_credits,
        }
    if rule_kind == "choose_n_courses":
        required_count = int(rule_n or 0)
        satisfied = satisfied_count >= required_count
        required_credits = 0  # Not applicable for course-count rules.
        # Per ADR-046: clamp display so 'Satisfied: 3 of 1 courses' is
        # impossible. Allocation should already cap at rule_n; the
        # clamp is defensive.
        return {
            "satisfied": satisfied,
            "satisfied_count": min(satisfied_count, required_count) if required_count else satisfied_count,
            "required_count": required_count,
            "earned_credits": earned_credits,
            "required_credits": required_credits,
        }
    if rule_kind == "choose_n_credits":
        required_credits = int(rule_n or 0)
        satisfied = earned_credits >= required_credits
        # Same clamp on credits — never report 'Satisfied: 9 of 6 credits'.
        return {
            "satisfied": satisfied,
            "satisfied_count": satisfied_count,
            "required_count": total_count,  # Informational.
            "earned_credits": min(earned_credits, required_credits) if required_credits else earned_credits,
            "required_credits": required_credits,
        }
    # Defensive fallback — shouldn't happen given the CHECK constraint.
    return {
        "satisfied": False,
        "satisfied_count": satisfied_count,
        "required_count": total_count,
        "earned_credits": earned_credits,
        "required_credits": 0,
    }


# --- Internal: per-class allocation across groups (per ADR-046) ----------


def _allocate_satisfying_classes(groups: list[dict[str, Any]]) -> None:
    """Three-pass scarcity-greedy allocator.

    A single class can satisfy options across multiple groups in the
    same program (the schema allows it — UNIQUE on requirement_options
    is `(group_id, course_id)`, not `(program_id, course_id)`). Without
    allocation the audit would let one class double-count. The
    registrar treats each enrolled class as filling exactly one slot;
    so does this allocator.

    Mutates each option in place:
      - sets `match` to the class allocated to *this* option (or None
        if no class was assigned, even when a candidate existed).
      - sets `match_reassigned_to` to `{group_id, group_name}` if this
        option's candidate ended up satisfying a different group, so
        the renderer can show a "(also taken — counted toward …)" hint.

    Allocation passes:
      1. `all` groups consume their candidate matches first — those
         classes are required there and have no choice.
      2. `choose_n_courses` and `choose_n_credits` groups, sorted by
         scarcity (groups with fewest still-available alternatives go
         first). Tie-break on `display_order` so display matches user
         intent.
      3. Leftover candidates whose class wasn't assigned in 1 or 2 get
         their `match_reassigned_to` annotation pointing at whichever
         group ended up with that class.
    """
    # Index where each class id ended up (group_id, group_name).
    assigned_classes: dict[int, dict[str, Any]] = {}

    # Pass 1: `all` groups — required classes go where they're required.
    for group in groups:
        if group["rule_kind"] != "all":
            continue
        for option in group["options"]:
            cand = option.get("_candidate")
            if cand is None:
                continue
            class_id = cand["class_id"]
            if class_id in assigned_classes:
                # Same class required by two `all` groups in the same
                # program → program-data issue. Lower display_order
                # already won; this group's option stays unassigned and
                # its `match_reassigned_to` will be set in pass 3.
                continue
            option["match"] = cand
            assigned_classes[class_id] = {
                "group_id": group["group_id"],
                "group_name": group["name"],
            }

    # Pass 2: `choose_n` groups in scarcity order.
    chooseable = [
        g for g in groups
        if g["rule_kind"] in ("choose_n_courses", "choose_n_credits")
    ]

    def remaining_alternatives(group: dict[str, Any]) -> int:
        """Count of options in this group whose candidate isn't already
        allocated. Lower means scarcer means goes first."""
        return sum(
            1
            for o in group["options"]
            if o.get("_candidate") is not None
            and o["_candidate"]["class_id"] not in assigned_classes
        )

    # Repeat scarcity-sort until nothing left to assign — re-sort each
    # iteration because allocation in one group changes scarcity for
    # the others.
    while True:
        # Skip groups already satisfied.
        unsatisfied = [
            g for g in chooseable
            if not _group_is_satisfied_by_assigned(g, assigned_classes)
        ]
        if not unsatisfied:
            break
        # Sort by scarcity ascending, then display_order ascending.
        unsatisfied.sort(
            key=lambda g: (
                remaining_alternatives(g),
                g.get("display_order", 0),
                g["group_id"],
            )
        )
        # Take the scarcest group; assign one class to it from its
        # available candidates. If nothing assignable, drop it from
        # consideration and continue.
        target = unsatisfied[0]
        # Pick the first available candidate (options are already
        # ordered by subject_code, course_number — stable & predictable).
        assigned_one = False
        for option in target["options"]:
            cand = option.get("_candidate")
            if cand is None:
                continue
            class_id = cand["class_id"]
            if class_id in assigned_classes:
                continue
            option["match"] = cand
            assigned_classes[class_id] = {
                "group_id": target["group_id"],
                "group_name": target["name"],
            }
            assigned_one = True
            break
        if not assigned_one:
            # No assignable candidates remain in this group. Stop
            # trying — the group will render as unsatisfied. Repeat the
            # outer loop to reconsider remaining groups (which still
            # might be assignable).
            chooseable.remove(target)

    # Pass 3: annotate options whose candidate landed in a different
    # group so the renderer can say "(also taken — counted toward X)".
    for group in groups:
        for option in group["options"]:
            cand = option.get("_candidate")
            if cand is None:
                continue
            if option["match"] is not None:
                continue  # This option got the allocation.
            class_id = cand["class_id"]
            if class_id in assigned_classes:
                option["match_reassigned_to"] = assigned_classes[class_id]


def _group_is_satisfied_by_assigned(
    group: dict[str, Any],
    assigned_classes: dict[int, dict[str, Any]],
) -> bool:
    """Whether a `choose_n` group is already satisfied given current
    allocations on its options. Used by the allocator to short-circuit
    when no further classes need to be assigned to this group.
    """
    if group["rule_kind"] == "choose_n_courses":
        rule_n = int(group.get("rule_n") or 0)
        assigned_here = sum(1 for o in group["options"] if o["match"] is not None)
        return assigned_here >= rule_n
    if group["rule_kind"] == "choose_n_credits":
        rule_n = int(group.get("rule_n") or 0)
        earned = sum(
            int(o["match"]["credits"] or 0)
            for o in group["options"]
            if o["match"] is not None
        )
        return earned >= rule_n
    return False


# --- Internal: cross-program reuse for what-if flow ----------------------


def _find_cross_program_overlap(
    conn: sqlite3.Connection,
    course_id: int,
    exclude_program_id: int,
) -> list[dict[str, Any]]:
    """For a given catalog course, return the assigned programs that
    also list it as a requirement option.

    Filtered to *assigned* programs only (per ADR-045 § satisfaction
    semantics) and excludes the program currently being audited so a
    self-overlap doesn't show in the "also satisfies" annotation. Per
    ADR-045 user ruling #5: the annotation is for spotting reuse with
    things the student is committed to, not arbitrary catalog overlap.
    """
    return [
        {
            "program_id": r["program_id"],
            "program_name": r["program_name"],
            "group_name": r["group_name"],
        }
        for r in conn.execute(
            """
            SELECT DISTINCT p.id AS program_id, p.name AS program_name,
                   rg.name AS group_name
            FROM requirement_options ro
            JOIN requirement_groups rg ON rg.id = ro.group_id
            JOIN programs p ON p.id = rg.program_id
            JOIN student_programs sp ON sp.program_id = p.id
            WHERE ro.course_id = ?
              AND p.id != ?
            ORDER BY p.name, rg.display_order, rg.id
            """,
            (course_id, exclude_program_id),
        ).fetchall()
    ]


# --- Internal: rendering helpers (shared by both view flows) -------------


def _format_class_for_audit(match: dict[str, Any]) -> str:
    """Render a satisfying class as a one-line transcript blurb."""
    sem = format_semester(match["semester_year"], match["semester_season"]) or "(no semester)"
    parts = [match["school_abbr"], sem]
    if match["status"] == "completed" and match["final_grade"]:
        parts.append(f"grade {match['final_grade']}")
    base = ", ".join(parts)
    marker = match.get("marker")
    return f"{base} {marker}" if marker else base


def _format_credits(credits_min: int, credits_max: int) -> str:
    """Cosmetic credits format — fixed `3 cr` or variable `1–3 cr`."""
    if credits_min == credits_max:
        return f"{credits_min} cr"
    return f"{credits_min}–{credits_max} cr"


def _render_program_audit(
    conn: sqlite3.Connection,
    result: dict[str, Any],
    show_overlap: bool,
) -> None:
    """Render the audit for a single program. Used by both flow A and flow B.

    Per ADR-048: when `result` carries a `spec_requirement` dict (only
    populated by `evaluate_assigned_programs` — single-program callers
    via `evaluate_program` get nothing here), surface the spec line in
    the program header. The composed `fully_satisfied` (own AND spec)
    drives the FULLY-SATISFIED marker; the standalone summary line
    still reports the program's own group counts.
    """
    program = result["program"]
    summary = result["summary"]
    type_label = _PROGRAM_TYPE_LABEL.get(program.get("type"), "")

    log("", "ui")
    header = f"Program: {program['name']}  ({program['school_abbr']})"
    if type_label:
        header += f"  [{type_label}]"
    log(header, "ui")

    spec_req = result.get("spec_requirement") or {}
    if spec_req.get("required"):
        status = spec_req["status"]
        if status == "satisfied":
            log(
                f"  Requires specialization: ✓ {spec_req['assigned_spec_name']}",
                "info",
            )
        elif status == "assigned_unsatisfied":
            log(
                f"  Requires specialization: ⚠ {spec_req['assigned_spec_name']} "
                "(not yet fully satisfied)",
                "warning",
            )
        else:  # missing
            log(
                "  Requires specialization: ⚠ no specialization assigned",
                "warning",
            )

    if not result["groups"]:
        log("  (No requirement groups defined.)", "info")
        return

    for g in result["groups"]:
        _render_group(conn, g, program["id"], show_overlap)

    log("", "ui")
    composed = summary.get("composed_fully_satisfied", summary["fully_satisfied"])
    log(
        f"  Summary: {summary['satisfied_groups']}/{summary['total_groups']} "
        f"groups satisfied"
        + ("  ✓ FULLY SATISFIED" if composed else ""),
        "info" if composed else "ui",
    )


def _render_group(
    conn: sqlite3.Connection,
    group: dict[str, Any],
    program_id: int,
    show_overlap: bool,
) -> None:
    name = group["name"] or "(unnamed group)"
    log("", "ui")
    header = f"  {name}  [{_format_rule(group)}]"
    log(header, "ui")
    log(f"    {_format_progress(group)}", "info" if group["satisfied"] else "ui")
    # When the group is satisfied, only render the satisfying class(es).
    # The full alternatives list is noise once the requirement is met —
    # surface just what filled it. Side benefit: hides "(also taken —
    # counted toward …)" annotations for groups that don't need them
    # (those annotations are most useful when a group is unsatisfied,
    # where they explain why a class the user took isn't counting here).
    options_to_render = (
        [o for o in group["options"] if o["match"] is not None]
        if group["satisfied"]
        else group["options"]
    )
    for o in options_to_render:
        _render_option(conn, o, program_id, show_overlap)


def _format_rule(group: dict[str, Any]) -> str:
    kind = group["rule_kind"]
    n = group["rule_n"]
    if kind == "all":
        return "all required"
    if kind == "choose_n_courses":
        return f"choose {n} course{'s' if n != 1 else ''}"
    if kind == "choose_n_credits":
        return f"choose {n} credits"
    return kind


def _format_progress(group: dict[str, Any]) -> str:
    if group["rule_kind"] == "choose_n_credits":
        return (
            f"Satisfied: {group['earned_credits']} of {group['required_credits']} credits"
            + ("  ✓" if group["satisfied"] else "")
        )
    if group["rule_kind"] == "choose_n_courses":
        return (
            f"Satisfied: {group['satisfied_count']} of {group['required_count']} courses"
            + ("  ✓" if group["satisfied"] else "")
        )
    # all
    return (
        f"Satisfied: {group['satisfied_count']} of {group['required_count']} options"
        + ("  ✓" if group["satisfied"] else "")
    )


def _render_option(
    conn: sqlite3.Connection,
    option: dict[str, Any],
    program_id: int,
    show_overlap: bool,
) -> None:
    code = format_class_code(option["subject_code"], option["course_number"])
    cr = _format_credits(option["credits_min"], option["credits_max"])
    head = f"    {'✓' if option['match'] else '✗'} {code}: {option['course_name']}  ({cr})"
    if option["match"]:
        blurb = _format_class_for_audit(option["match"])
        log(f"{head} — {blurb}", "info")
    else:
        # Per ADR-046: unsatisfied lines drop from `warning` (timestamps
        # + source-location annotations + bright yellow) to `ui`
        # (white, no decorations, visible by default). They're not
        # warnings — they're plain "haven't taken this yet" rendering.
        log(head, "ui")
        # If a candidate match exists for this course but got allocated
        # elsewhere, surface the destination so the user knows the class
        # is real but counted toward another group in this program.
        reassigned = option.get("match_reassigned_to")
        if reassigned is not None:
            dest = reassigned.get("group_name") or "another group"
            log(
                f"        (also taken — counted toward {dest})",
                "ui",
            )

    if show_overlap:
        overlap = _find_cross_program_overlap(
            conn, option["course_id"], exclude_program_id=program_id
        )
        for o in overlap:
            group_part = f": {o['group_name']}" if o["group_name"] else ""
            log(f"        — also satisfies {o['program_name']}{group_part}", "ui")


# --- Flow A: audit assigned programs -------------------------------------


def audit_assigned_programs_view(conn: sqlite3.Connection) -> None:
    """Tools → 3. Audit Program — pick one assigned program (or the
    "all combined" view) and render the audit. Refusal up-front if no
    programs are assigned. Auto-skips the picker when only one program
    is assigned.

    Per ADR-048: every evaluation honors cross-program consumption (per
    the orchestrator) so non-shareable groups don't double-count classes
    that gen-eds / other majors already claimed. Picker + all-combined
    view group programs by `programs.type`, with specializations between
    Majors and Minors and parent-major name annotated on spec rows.
    """
    log("Entering audit_assigned_programs_view", "tracking")
    evaluations = evaluate_assigned_programs(conn)
    if not evaluations:
        log("", "ui")
        log("No programs assigned.", "warning")
        log(
            "Assign programs via My Info → Manage Assigned Programs.",
            "info",
        )
        return

    print()
    log("--- Audit Program (assigned) ---", "ui")

    # Group evaluations by type for picker + all-combined ordering.
    by_type: dict[str, list[dict[str, Any]]] = {t: [] for t in _TYPE_RENDER_ORDER}
    parent_name_by_id: dict[int, str] = {
        ev["program"]["id"]: ev["program"]["name"]
        for ev in evaluations.values()
    }
    for ev in evaluations.values():
        ptype = ev["program"]["type"]
        by_type.setdefault(ptype, []).append(ev)

    # Sort each bucket by school_abbr then program name for stable order.
    for bucket in by_type.values():
        bucket.sort(
            key=lambda ev: (ev["program"]["school_abbr"], ev["program"]["name"])
        )

    if len(evaluations) == 1:
        result = next(iter(evaluations.values()))
        _render_program_audit(conn, result, show_overlap=False)
        _render_additional_courses_footer(
            [result], header="Additional courses needed for this program"
        )
        return

    options: list[tuple[object, str]] = [("__all__", "All assigned programs (combined)")]
    for ptype in _TYPE_RENDER_ORDER:
        bucket = by_type.get(ptype) or []
        for ev in bucket:
            program = ev["program"]
            type_label = _PROGRAM_TYPE_LABEL.get(ptype, ptype)
            label = (
                f"[{type_label}] [{program['school_abbr']}] {program['name']}"
            )
            if ptype == "specialization" and program.get("parent_program_id"):
                parent_name = parent_name_by_id.get(program["parent_program_id"])
                if parent_name:
                    label += f"  (of {parent_name})"
            options.append((program["id"], label))

    pick = prompt_pick("Program to audit", options)
    if pick is None:
        return

    if pick == "__all__":
        results: list[dict[str, Any]] = []
        for ptype in _TYPE_RENDER_ORDER:
            bucket = by_type.get(ptype) or []
            if not bucket:
                continue
            type_label = _PROGRAM_TYPE_LABEL.get(ptype, ptype)
            # Pluralize the section header — every label in the canonical
            # list takes a plain trailing 's' cleanly.
            log("", "ui")
            log(f"=== {type_label}s ===", "ui")
            for ev in bucket:
                _render_program_audit(conn, ev, show_overlap=False)
                results.append(ev)
        _render_additional_courses_footer(
            results, header="Additional courses needed across assigned programs"
        )
        return

    # Single program picked.
    result = evaluations[int(pick)]
    _render_program_audit(conn, result, show_overlap=False)
    _render_additional_courses_footer(
        [result], header="Additional courses needed for this program"
    )


def _render_additional_courses_footer(
    results: list[dict[str, Any]], header: str
) -> None:
    """Aggregate unsatisfied options across one or more program audits
    into a deduplicated 'additional courses needed' footer."""
    needed: dict[int, dict[str, Any]] = {}
    for result in results:
        for g in result["groups"]:
            if g["satisfied"]:
                continue
            for o in g["options"]:
                if o["match"] is None:
                    needed.setdefault(
                        o["course_id"],
                        {
                            "code": format_class_code(
                                o["subject_code"], o["course_number"]
                            ),
                            "name": o["course_name"],
                            "credits_min": o["credits_min"],
                            "credits_max": o["credits_max"],
                        },
                    )
    if not needed:
        return
    log("", "ui")
    log(f"--- {header} ---", "ui")
    total_min = 0
    for _, info in sorted(needed.items(), key=lambda kv: kv[1]["code"]):
        cr = _format_credits(info["credits_min"], info["credits_max"])
        log(f"  {info['code']}: {info['name']}  ({cr})", "ui")
        total_min += int(info["credits_min"] or 0)
    log(f"  Estimated minimum credits remaining: {total_min}", "info")


# --- Flow B: what-if program audit ---------------------------------------


def whatif_program_view(conn: sqlite3.Connection) -> None:
    """Tools → 4. What-If Program — pick any program at the user's
    current school and render the same audit as flow A, plus a
    cross-program reuse annotation pointing at any assigned program
    that already lists each option.
    """
    log("Entering whatif_program_view", "tracking")
    student = conn.execute(
        "SELECT current_school_id FROM student_info WHERE id = 1"
    ).fetchone()
    if student is None:
        log("Student info not initialized.", "warning")
        return
    current_school_id = student["current_school_id"]
    school = conn.execute(
        "SELECT abbreviation, name FROM schools WHERE id = ?",
        (current_school_id,),
    ).fetchone()
    if school is None:
        log("Current school not found.", "warning")
        return

    programs = conn.execute(
        """
        SELECT p.id, p.name
        FROM programs p
        WHERE p.school_id = ?
        ORDER BY p.name
        """,
        (current_school_id,),
    ).fetchall()
    if not programs:
        log("", "ui")
        log(
            f"No programs defined for {school['abbreviation']}. "
            "Add them via My Info → My Schools → Manage Programs.",
            "warning",
        )
        return

    print()
    log(f"--- What-If Program  ({school['abbreviation']}) ---", "ui")
    options = [(p["id"], p["name"]) for p in programs]
    program_id = prompt_pick(
        f"Pick a program at {school['abbreviation']} to audit", options
    )
    if program_id is None:
        return

    # Per ADR-048 Q4: respect what currently-assigned programs have
    # already consumed. Header note signals to the user that the
    # picture they're looking at isn't an isolated "if this were my
    # only program" view — it's "if I added this on top of what I
    # already have."
    consumed = compute_consumed_class_ids(conn)
    if consumed:
        log(
            "Note: classes already consumed by your assigned programs are "
            "excluded from this what-if.",
            "info",
        )
    result = evaluate_program(conn, program_id, consumed_class_ids=consumed)
    _render_program_audit(conn, result, show_overlap=True)

    # "Additional courses needed" footer — deduplicated, this program only.
    needed: dict[int, dict[str, Any]] = {}
    for g in result["groups"]:
        if g["satisfied"]:
            continue
        for o in g["options"]:
            if o["match"] is None:
                needed.setdefault(
                    o["course_id"],
                    {
                        "code": format_class_code(
                            o["subject_code"], o["course_number"]
                        ),
                        "name": o["course_name"],
                        "credits_min": o["credits_min"],
                        "credits_max": o["credits_max"],
                    },
                )
    if needed:
        log("", "ui")
        log("--- Additional courses needed if you pursue this program ---", "ui")
        total_min = 0
        for course_id, info in sorted(needed.items(), key=lambda kv: kv[1]["code"]):
            cr = _format_credits(info["credits_min"], info["credits_max"])
            log(f"  {info['code']}: {info['name']}  ({cr})", "ui")
            total_min += int(info["credits_min"] or 0)
        log(f"  Estimated minimum credits remaining: {total_min}", "info")

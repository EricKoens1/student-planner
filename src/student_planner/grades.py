"""Grade and GPA calculations.

Class-grade and GPA rules live in PROJECT.md § Grading Model and § GPA Rules.
Never hardcode "A = 4.0" — resolve via the class's school's grade_scale.

`class_running_grade` dispatches by `classes.grading_mode` (per ADR-018):
  - raw_points     → sum(earned) / sum(possible) over graded assignments
  - weighted_equal → mean of (earned/possible) per assignment within each
                     category, then weighted by category weight_percent
  - weighted_points → sum(earned)/sum(possible) within each category, then
                      weighted by category weight_percent

For both weighted modes, categories with no graded assignments are excluded
from both the numerator AND the denominator (see ADR-021 — normalization
matches Canvas / Pearson / Blackboard expectations: a 100% on the only
graded item shows as 100%, not 15%).

**Bonus assignments** (per ADR-029): rows with `is_bonus = 1` add to the
numerator of the running grade without adding to the denominator. This is
implemented for `raw_points` and `weighted_points`. For `weighted_equal`,
bonus handling is deferred (see ADR-029 § "weighted_equal: deferred") —
bonus rows in a weighted_equal class are stored but excluded from grade
math; the user is warned at add-assignment time.
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from color_logger import log

from student_planner.models import GradingMode


def class_graded_points(
    conn: sqlite3.Connection, class_id: int
) -> tuple[float, float] | None:
    """Return `(achieved, possible)` for the LMS-verification display.

    Mode-aware (per ADR-024):
      raw_points     → raw `(sum_earned, sum_possible)` over graded assignments
      weighted_equal → weighted-points: `Σ(weight × cat_avg)` over categories
                       with at least one graded assignment, with `cat_avg` =
                       mean of (earned/possible). The denominator is the sum
                       of those same categories' weights.
      weighted_points → same shape, with `cat_avg` = sum(earned)/sum(possible).

    Returns `None` if nothing graded. Same answer the LMS would show:
    for MATH 120 with Final (20%) yet to happen, this is `(achieved, 80.0)`.
    """
    row = conn.execute(
        "SELECT grading_mode FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    if row is None:
        return None
    mode = row["grading_mode"]
    if mode == GradingMode.RAW_POINTS.value:
        return _raw_points_sum(conn, class_id)
    if mode == GradingMode.WEIGHTED_EQUAL.value:
        return _weighted_points_sum(conn, class_id, equal_share=True)
    if mode == GradingMode.WEIGHTED_POINTS.value:
        return _weighted_points_sum(conn, class_id, equal_share=False)
    return None


def class_running_grade(conn: sqlite3.Connection, class_id: int) -> float | None:
    """Return the running grade as a fraction in [0, 1], or None if nothing graded.

    Dispatches by the class's grading_mode column.
    """
    return class_what_if(conn, class_id, overrides=None)


def class_what_if(
    conn: sqlite3.Connection,
    class_id: int,
    overrides: dict[int, float] | None = None,
) -> float | None:
    """Return what `class_running_grade` would produce if the assignments
    listed in `overrides` had the hypothetical `points_earned` shown.

    Per ADR-050. Pure read — no DB writes. `overrides=None` (or empty)
    is identical to `class_running_grade`. An override on an ungraded row
    promotes it to graded for the duration of this call. Replace-lowest
    rules (ADR-041) re-evaluate against the overridden values, so a
    what-if on the rule's source assignment activates the swap correctly.
    """
    row = conn.execute(
        "SELECT grading_mode FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    if row is None:
        return None
    mode = row["grading_mode"]
    if mode == GradingMode.RAW_POINTS.value:
        points = _raw_points_sum(conn, class_id, overrides=overrides)
        if points is None:
            return None
        earned, possible = points
        return earned / possible
    if mode == GradingMode.WEIGHTED_EQUAL.value:
        points = _weighted_points_sum(
            conn, class_id, equal_share=True, overrides=overrides
        )
        if points is None:
            return None
        achieved, possible = points
        return achieved / possible
    if mode == GradingMode.WEIGHTED_POINTS.value:
        points = _weighted_points_sum(
            conn, class_id, equal_share=False, overrides=overrides
        )
        if points is None:
            return None
        achieved, possible = points
        return achieved / possible
    return None


def format_grade_pct(fraction: float) -> str:
    return f"{fraction * 100:.1f}%"


# --- GPA --------------------------------------------------------------------

def school_gpa(
    conn: sqlite3.Connection, school_id: int
) -> tuple[float, int, int] | None:
    """Per-school **institutional** GPA — classes earned at this school.

    Per ADR-004 + ADR-008 + ADR-007 + ADR-042:
      - Only `status='completed'` classes count.
      - W/WW (`status='withdrawn'` / `'dropped'`) are excluded.
      - F counts as 0.0 GPA points; credits still go into the denominator.
      - Repeat-related: original rows with `replaced_by_class_id` set are
        excluded (the repeat row carries the GPA-counting grade).
      - GPA points come from the SCHOOL's grade_scale (looked up by letter).
        If a class's `final_grade` letter isn't in the scale, that class
        is skipped with a warning — most likely a typo or a scale change
        that orphaned a letter.
      - Per ADR-042 "institutional" filter is `school_id = X` only — origin
        school. A DSU class transferred onward to a third school still
        counts for DSU institutional (you took it at DSU). Returns
        `(gpa, n_classes, total_credits)` or `None`.
    """
    return _aggregate_gpa(conn, school_id=school_id)


def school_career_gpa(
    conn: sqlite3.Connection, school_id: int
) -> tuple[float, int, int] | None:
    """Per-school **career** GPA — classes the school's portal would show.

    Per ADR-042: career GPA = institutional ∪ accepted-transfers-in. The
    filter is `school_id = X OR transferred_to_school_id = X`. Same
    eligibility rules as `school_gpa`. The GPA-points lookup uses the
    *origin* school's grade_scale (not the receiving school's), so an STC
    "B" transferred to DSU is judged by STC's scale — matches how transfer
    credit actually shows up on the receiving school's portal.
    """
    return _aggregate_gpa(conn, career_school_id=school_id)


def cumulative_gpa(conn: sqlite3.Connection) -> tuple[float, int, int] | None:
    """Cumulative GPA across all schools — every completed class counted
    once via its origin row.

    Per ADR-042 this is the well-defined replacement for the old
    "combined GPA" (which was effectively the same thing but underspecified).
    Each school's grade_scale already produces 4.0-normalized points, so
    the cross-school combine is just a credit-weighted average over every
    eligible class. Transfers in are NOT double-counted — they're already
    included via their origin row.
    """
    return _aggregate_gpa(conn)


def combined_gpa(conn: sqlite3.Connection) -> tuple[float, int, int] | None:
    """Deprecated alias for `cumulative_gpa` (per ADR-042). Kept so callers
    that haven't migrated still work; remove in a future cleanup pass."""
    return cumulative_gpa(conn)


def count_transfers_into(conn: sqlite3.Connection, school_id: int) -> int:
    """Number of completed, non-replaced classes whose
    `transferred_to_school_id` points at this school. Per ADR-042 used in
    the GPA-summary career line annotation ("[+3 transfers from STC]")."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS n FROM classes
        WHERE status = 'completed'
          AND replaced_by_class_id IS NULL
          AND transferred_to_school_id = ?
        """,
        (school_id,),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def semester_gpa(
    conn: sqlite3.Connection, year: int, season: str
) -> tuple[float, int, int] | None:
    """Per-semester GPA across all schools. Same eligibility rules as
    `school_gpa`/`combined_gpa`. Per ADR-035 the semester filter takes
    `(year, season)` as a structured pair; pass both."""
    return _aggregate_gpa(conn, semester_year=year, semester_season=season)


def semester_gpas(
    conn: sqlite3.Connection,
) -> list[tuple[str, float, int, int]]:
    """Return `(semester_display, gpa, n_classes, total_credits)` for every
    semester with at least one eligible completed class, sorted
    chronologically.

    Skips semesters where every class's letter is unresolvable in the
    school's scale (no eligible credits → no GPA computable). Classes with
    NULL semester (either column NULL) are NOT included — they don't have a
    semester bucket to belong to.
    """
    # Dependency-loop avoidance: import inside the function rather than at
    # module load (classes.py uses grades.py, so importing classes at top
    # would create a cycle).
    from student_planner.classes import _semester_sort_key, format_semester

    rows = conn.execute(
        """
        SELECT DISTINCT semester_year, semester_season FROM classes
        WHERE status = 'completed'
          AND replaced_by_class_id IS NULL
          AND semester_year IS NOT NULL
          AND semester_season IS NOT NULL
        """
    ).fetchall()
    pairs = [(r["semester_year"], r["semester_season"]) for r in rows]
    pairs.sort(key=lambda p: _semester_sort_key(p[0], p[1]))
    out: list[tuple[str, float, int, int]] = []
    for year, season in pairs:
        result = semester_gpa(conn, year, season)
        if result is None:
            continue
        gpa, n, credits = result
        out.append((format_semester(year, season), gpa, n, credits))
    return out


# --- internals ---------------------------------------------------------------

def _aggregate_gpa(
    conn: sqlite3.Connection,
    *,
    school_id: int | None = None,
    career_school_id: int | None = None,
    semester_year: int | None = None,
    semester_season: str | None = None,
) -> tuple[float, int, int] | None:
    """Shared GPA aggregation. Filters are optional and additive but mutually
    exclusive between `school_id` (institutional) and `career_school_id`
    (career, including transfers in — per ADR-042). The semester filter
    requires both year + season together (per ADR-035 they are a paired key).
    """
    if school_id is not None and career_school_id is not None:
        raise ValueError(
            "_aggregate_gpa: pass school_id (institutional) OR "
            "career_school_id (career), not both"
        )
    # Per ADR-043: `letter_in_scale` distinguishes two NULL-gpa_points
    # cases: (1) the letter is in the scale but gpa_points is NULL — an
    # intentional non-GPA code (CR / P / I / W / AU / NC), silently skip;
    # (2) the letter isn't in the scale at all — likely a typo or scale
    # mismatch, warn so the user can reconcile. The CASE expression resolves
    # to 1 when an `e` row matched, 0 when the LEFT JOIN didn't.
    sql = """
        SELECT c.id, c.credits, c.final_grade, s.abbreviation,
               COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
               e.gpa_points,
               CASE WHEN e.id IS NOT NULL THEN 1 ELSE 0 END AS letter_in_scale
        FROM classes c
        JOIN schools s ON c.school_id = s.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        LEFT JOIN grade_scale_entries e
            ON e.scale_id = s.grade_scale_id
            AND e.letter = c.final_grade
        WHERE c.status = 'completed'
          AND c.replaced_by_class_id IS NULL
    """
    params: list[object] = []
    if school_id is not None:
        sql += " AND c.school_id = ?"
        params.append(school_id)
    if career_school_id is not None:
        sql += " AND (c.school_id = ? OR c.transferred_to_school_id = ?)"
        params.append(career_school_id)
        params.append(career_school_id)
    if semester_year is not None and semester_season is not None:
        sql += " AND c.semester_year = ? AND c.semester_season = ?"
        params.append(semester_year)
        params.append(semester_season)

    rows = conn.execute(sql, params).fetchall()
    quality_points = 0.0
    credits_total = 0
    n_classes = 0
    for r in rows:
        if r["gpa_points"] is None:
            # Per ADR-043: silent skip for intentional non-GPA codes (letter
            # IS in the scale but gpa_points is NULL — CR / P / I / W / AU /
            # NC). Warn only when the letter isn't in the scale at all
            # (typo / scale mismatch).
            if not r["letter_in_scale"]:
                log(
                    f"Class [{r['abbreviation']}/{r['code']}] has final_grade="
                    f"{r['final_grade']!r} which isn't in the school's grade scale "
                    "— skipping in GPA. Fix via My Classes > Edit Class or update "
                    "the scale via My Info > Manage Grade Scales.",
                    "warning",
                )
            continue
        credits = r["credits"]
        quality_points += float(r["gpa_points"]) * credits
        credits_total += credits
        n_classes += 1

    if credits_total == 0:
        return None
    return quality_points / credits_total, n_classes, credits_total


# --- internals ---------------------------------------------------------------

def _raw_points_grade(conn: sqlite3.Connection, class_id: int) -> float | None:
    points = _raw_points_sum(conn, class_id)
    if points is None:
        return None
    earned, possible = points
    return earned / possible


def _raw_points_sum(
    conn: sqlite3.Connection,
    class_id: int,
    *,
    overrides: dict[int, float] | None = None,
) -> tuple[float, float] | None:
    """Raw `(sum_earned, sum_possible)` over graded assignments. Includes
    orphans (category_id=NULL) since the LMS would too in raw mode. Used for
    the raw_points dispatch of both `class_running_grade` and
    `class_graded_points`.

    Bonus handling (per ADR-029 + ADR-049): bonus rows (`is_bonus = 1`) are
    partitioned by `bonus_type` into refill and overflow buckets, neither
    contributes to `possible`.

      - **Overflow** bonuses contribute their `points_earned` directly to
        `earned`. Effect: a 100/100 class with a 5/5 overflow bonus shows
        105.0% (uncapped — original ADR-029 behavior).
      - **Refill** bonuses contribute up to "the gap to 100%" (i.e.,
        `regular_possible − regular_earned`) and no further. Effect: a
        99/100 class with a 5/5 refill bonus shows 100.0% — the bonus
        filled the missing point but did not overshoot. ADR-049 default
        for new bonus rows.

    Mixed types in one class compose per ADR-049: refill caps first, then
    overflow stacks on top. The `max(0, …)` clamp in the refill formula
    handles the edge case where regular alone already exceeds 100% (a curve)
    — in that case refill contributes 0 and overflow still extends.

    Per ADR-041, when a replace-lowest rule is set on the class and active
    (source% > target%), the target assignment's earned value is swapped
    in `_apply_replace_lowest_swap` before summation. The swap operates on
    regular (non-bonus) rows only, so it doesn't interact with bonus_type.

    Per ADR-050, when `overrides` is provided, each `{assignment_id:
    hypothetical_points_earned}` entry replaces that row's `points_earned`
    before any other math runs. An override on an ungraded row promotes it
    to graded. Overrides on bonus rows substitute their `points_earned`
    directly (the same role NULL→graded plays for regular rows). Overrides
    that don't match any row in this class are silently ignored — callers
    are expected to scope correctly.
    """
    overrides = overrides or {}
    # Pull all rows when there are overrides (an override may promote an
    # ungraded row to graded); otherwise filter at the SQL layer for the
    # zero-overhead common case.
    if overrides:
        rows = conn.execute(
            """
            SELECT id, points_earned, points_possible, is_bonus, bonus_type
            FROM assignments
            WHERE class_id = ?
            """,
            (class_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT id, points_earned, points_possible, is_bonus, bonus_type
            FROM assignments
            WHERE class_id = ? AND points_earned IS NOT NULL
            """,
            (class_id,),
        ).fetchall()
    if not rows:
        return None
    swap = _lookup_replace_lowest_swap(conn, class_id, overrides=overrides)
    regular_earned = 0.0
    regular_possible = 0.0
    refill_earned = 0.0
    overflow_earned = 0.0
    for r in rows:
        if r["id"] in overrides:
            earned_raw: float | None = float(overrides[r["id"]])
        elif r["points_earned"] is None:
            continue
        else:
            earned_raw = float(r["points_earned"])
        a_earned = earned_raw
        if r["is_bonus"]:
            if r["bonus_type"] == "refill":
                refill_earned += a_earned
            else:
                # 'overflow' explicitly, or NULL/legacy → overflow semantics.
                # The CHECK constraint should make NULL impossible on a bonus
                # row post-migration, but we treat it as overflow defensively
                # to match pre-ADR-049 behavior for any stray legacy rows.
                overflow_earned += a_earned
        else:
            if swap and r["id"] == swap["target_assignment_id"]:
                a_earned = swap["new_earned"]
            regular_earned += a_earned
            regular_possible += float(r["points_possible"])
    if not regular_possible:
        return None
    refill_contribution = min(
        refill_earned, max(0.0, regular_possible - regular_earned)
    )
    earned = regular_earned + refill_contribution + overflow_earned
    return earned, regular_possible


def _weighted_grade(
    conn: sqlite3.Connection, class_id: int, *, equal_share: bool
) -> float | None:
    """Weighted-categories running grade. `_weighted_points_sum` does the
    actual category math; this just divides achieved/possible to get a fraction.
    """
    points = _weighted_points_sum(conn, class_id, equal_share=equal_share)
    if points is None:
        return None
    achieved, possible = points
    return achieved / possible


def _weighted_points_sum(
    conn: sqlite3.Connection,
    class_id: int,
    *,
    equal_share: bool,
    overrides: dict[int, float] | None = None,
) -> tuple[float, float] | None:
    """Weighted-points totals: `(achieved, possible)` summed over categories
    with at least one graded assignment.

    `equal_share=True`  → cat_avg = mean of (earned/possible) per assignment
    `equal_share=False` → cat_avg = sum(earned)/sum(possible)

    For each contributing category: `achieved += weight × cat_avg`,
    `possible += weight`. So the result aligns with what an LMS shows for
    "weighted points achieved out of weighted points possible so far":
    categories that haven't started yet (no graded assignments) are excluded
    from BOTH numerator and denominator (per ADR-021's normalization rule).

    Assignments with `category_id IS NULL` are excluded — they're not in any
    category, so they have no defined weighted contribution. Per ADR-020 the
    picker warns the user about this case in add-assignment.

    Bonus handling (per ADR-029 + ADR-049):
      - `equal_share=False` (weighted_points): bonus rows are partitioned
        by `bonus_type` into refill and overflow buckets. Neither
        contributes to the category's denominator (`regular_possible`).
        - **Overflow** bonuses add their `points_earned` directly to the
          numerator. `cat_avg` can exceed 1.0. Pre-ADR-049 ADR-029 default,
          now reachable by user opt-in.
        - **Refill** bonuses contribute up to "the gap to 100%" of the
          category (i.e., `regular_possible − regular_earned`) and no
          further. `cat_avg` is capped at 1.0 by their contribution alone.
          ADR-049 default for new bonus rows.
        - Mixed types in one category: refill caps first, then overflow
          stacks on top. The `max(0, …)` clamp on the refill contribution
          handles `regular_earned > regular_possible` (a curve scenario)
          by contributing 0 from refill and letting overflow still extend.
      - `equal_share=True` (weighted_equal): bonus rows are EXCLUDED from
        the calculation entirely, regardless of `bonus_type`. This is the
        ADR-029 deferral, preserved verbatim by ADR-049. The user is warned
        at add-assignment time so they're not surprised by the bonus not
        showing up. If/when we pick an algorithm for weighted_equal, the
        change is local to this branch — search for "ADR-029 / ADR-049"
        comments in this function.
    """
    overrides = overrides or {}
    # Per ADR-050: when overrides are present, an override may promote an
    # ungraded row to graded, so we have to relax the LEFT JOIN's
    # IS NOT NULL clause and re-apply the filter in Python after override
    # substitution. Without overrides we keep the SQL filter (the common
    # path).
    if overrides:
        rows = conn.execute(
            """
            SELECT cat.id AS cat_id, cat.weight_percent,
                   a.id AS assignment_id, a.points_earned, a.points_possible,
                   a.is_bonus, a.bonus_type, a.bonus_weight_override
            FROM categories cat
            LEFT JOIN assignments a ON a.category_id = cat.id
            WHERE cat.class_id = ?
            """,
            (class_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT cat.id AS cat_id, cat.weight_percent,
                   a.id AS assignment_id, a.points_earned, a.points_possible,
                   a.is_bonus, a.bonus_type, a.bonus_weight_override
            FROM categories cat
            LEFT JOIN assignments a
              ON a.category_id = cat.id AND a.points_earned IS NOT NULL
            WHERE cat.class_id = ?
            """,
            (class_id,),
        ).fetchall()

    swap = _lookup_replace_lowest_swap(conn, class_id, overrides=overrides)

    by_cat: dict[int, dict] = defaultdict(
        lambda: {
            "weight": 0.0,
            "regular": [],
            "refill_earned": 0.0,
            "overflow_earned": 0.0,
            "manual_bonus_pct": 0.0,
        }
    )
    for r in rows:
        by_cat[r["cat_id"]]["weight"] = float(r["weight_percent"])
        # Apply override (or skip ungraded rows that have none).
        a_id = r["assignment_id"]
        if a_id is not None and a_id in overrides:
            row_earned: float | None = float(overrides[a_id])
        elif r["points_earned"] is None:
            continue
        else:
            row_earned = float(r["points_earned"])
        if not r["points_possible"]:
            continue
        if r["is_bonus"]:
            # ADR-029 / ADR-049: weighted_equal excludes bonuses entirely;
            # the user was warned about this when they marked the row bonus.
            # weighted_points partitions by bonus_type and applies refill /
            # overflow per the formula in the docstring.
            if equal_share:
                continue
            # ADR-051: if the user set a manual weight override on this
            # bonus row, the override REPLACES the refill/overflow math
            # for that row. The override value is in percentage points of
            # the overall grade — add it to a category-level bucket that
            # bypasses cat_avg entirely and goes straight onto `achieved`
            # after the per-category math runs. Skips the row from the
            # refill/overflow accumulators so it can't double-count.
            mw = r["bonus_weight_override"]
            if mw is not None:
                by_cat[r["cat_id"]]["manual_bonus_pct"] += float(mw)
                continue
            if r["bonus_type"] == "refill":
                by_cat[r["cat_id"]]["refill_earned"] += row_earned
            else:
                # 'overflow' explicitly, or NULL/legacy → overflow semantics.
                by_cat[r["cat_id"]]["overflow_earned"] += row_earned
        else:
            # Per ADR-041: swap target's earned with the rule's substituted
            # value when the rule is active. Possible stays the same so the
            # row keeps its weight in the math.
            a_earned = row_earned
            if swap and a_id == swap["target_assignment_id"]:
                a_earned = swap["new_earned"]
            by_cat[r["cat_id"]]["regular"].append(
                (a_earned, float(r["points_possible"]))
            )

    achieved = 0.0
    possible = 0.0
    for info in by_cat.values():
        regular = info["regular"]
        refill_earned = info["refill_earned"]
        overflow_earned = info["overflow_earned"]
        if not regular:
            # A category with only a bonus row graded so far has no defined
            # cat_avg — the bonus has no denominator to live against. Skip
            # the whole category until at least one regular item is graded.
            # ADR-051 manual overrides also wait for regulars: applying
            # +0.72 to a category with no other graded items would inflate
            # the running grade in a way the user can't yet see in the LMS.
            # Same effect as today's "no graded items" handling.
            continue
        if equal_share:
            cat_avg = sum(e / p for e, p in regular) / len(regular)
        else:
            regular_earned = sum(e for e, _ in regular)
            regular_possible = sum(p for _, p in regular)
            refill_contribution = min(
                refill_earned, max(0.0, regular_possible - regular_earned)
            )
            cat_avg = (
                regular_earned + refill_contribution + overflow_earned
            ) / regular_possible
        achieved += info["weight"] * cat_avg
        # ADR-051: manually-overridden bonus rows contribute their literal
        # percentage points after cat_avg math. weighted_equal skipped
        # them at row-collection time, so this only fires in weighted_points.
        achieved += info["manual_bonus_pct"]
        possible += info["weight"]

    if possible == 0:
        return None
    return achieved, possible


# --- replace-lowest overlay (ADR-041) ----------------------------------------

def _lookup_replace_lowest_swap(
    conn: sqlite3.Connection,
    class_id: int,
    *,
    overrides: dict[int, float] | None = None,
) -> dict | None:
    """Resolve a class's optional replace-lowest rule into a concrete swap
    instruction, or None when the rule doesn't change anything.

    Per ADR-041 the rule is conditional and one-way: the source assignment's
    score replaces the lowest score in the target only when the source
    actually beats the target. This function does all the bookkeeping:
      - reads the rule columns from `classes`
      - finds the target (lowest by % in target category for weighted modes,
        or the explicit target_assignment for raw_points)
      - compares source% against target% — returns None if source isn't
        strictly higher (the "if your final is lower" exclusion)
      - computes the substituted earned value to use for the target row,
        scaled to the target's `points_possible` so the row's weight in
        the math is preserved

    Returns a dict `{target_assignment_id, new_earned}` when the swap should
    fire, or None when:
      - no rule is set
      - source assignment is ungraded (rule inert)
      - target has no eligible (graded, non-bonus) assignments
      - source% is not strictly greater than target% (math instructor's
        "if your final is lower I will not replace anything" wording)

    Bonus assignments are excluded from the target search because bonus
    rows have undefined "lowest" semantics (their possible is 0 in the
    weighted accounting); this also keeps the rule from interacting badly
    with the ADR-029 deferral.

    Per ADR-050, when `overrides` is provided, each entry replaces the
    matching assignment's `points_earned` for both the source-pct check
    and the target-search candidate set. An override on the source
    promotes an ungraded source to graded (the common what-if case:
    "what if the final exam scored X?").
    """
    overrides = overrides or {}
    row = conn.execute(
        """
        SELECT
            replace_lowest_source_assignment_id AS src,
            replace_lowest_target_category_id AS tgt_cat,
            replace_lowest_target_assignment_id AS tgt_asn
        FROM classes
        WHERE id = ?
        """,
        (class_id,),
    ).fetchone()
    if row is None or row["src"] is None:
        return None
    src_row = conn.execute(
        "SELECT points_earned, points_possible, is_bonus FROM assignments WHERE id = ?",
        (row["src"],),
    ).fetchone()
    if src_row is None:
        return None
    if src_row["is_bonus"]:
        # Defensive — rule-set guard should have refused this. If somehow set,
        # the rule is inert.
        return None
    src_earned = (
        float(overrides[row["src"]])
        if row["src"] in overrides
        else (None if src_row["points_earned"] is None else float(src_row["points_earned"]))
    )
    if src_earned is None:
        return None
    src_possible = float(src_row["points_possible"])
    if not src_possible:
        return None
    src_pct = src_earned / src_possible

    if row["tgt_asn"] is not None:
        # raw_points form: explicit target assignment
        tgt_id = row["tgt_asn"]
        tgt_row = conn.execute(
            "SELECT points_earned, points_possible, is_bonus FROM assignments WHERE id = ?",
            (tgt_id,),
        ).fetchone()
        if tgt_row is None or tgt_row["is_bonus"]:
            return None
        tgt_earned = (
            float(overrides[tgt_id])
            if tgt_id in overrides
            else (None if tgt_row["points_earned"] is None else float(tgt_row["points_earned"]))
        )
        if tgt_earned is None:
            return None
        tgt_possible = float(tgt_row["points_possible"])
        if not tgt_possible:
            return None
        tgt_pct = tgt_earned / tgt_possible
        if src_pct <= tgt_pct:
            return None
        return {
            "target_assignment_id": tgt_id,
            "new_earned": src_pct * tgt_possible,
        }

    # weighted form: find lowest by % in target category. Tie → lowest id.
    # When overrides are active, broaden the candidate query and apply
    # overrides in Python so an ungraded row promoted via override becomes
    # an eligible candidate.
    cat_id = row["tgt_cat"]
    if overrides:
        raw_candidates = conn.execute(
            """
            SELECT id, points_earned, points_possible
            FROM assignments
            WHERE category_id = ?
              AND is_bonus = 0
              AND points_possible > 0
            """,
            (cat_id,),
        ).fetchall()
        candidates = []
        for c in raw_candidates:
            if c["id"] in overrides:
                cand_earned: float | None = float(overrides[c["id"]])
            elif c["points_earned"] is None:
                continue
            else:
                cand_earned = float(c["points_earned"])
            candidates.append((c["id"], cand_earned, float(c["points_possible"])))
    else:
        raw_candidates = conn.execute(
            """
            SELECT id, points_earned, points_possible
            FROM assignments
            WHERE category_id = ?
              AND points_earned IS NOT NULL
              AND is_bonus = 0
              AND points_possible > 0
            """,
            (cat_id,),
        ).fetchall()
        candidates = [
            (c["id"], float(c["points_earned"]), float(c["points_possible"]))
            for c in raw_candidates
        ]
    if not candidates:
        return None
    lowest_id, lowest_earned, lowest_possible = min(
        candidates,
        key=lambda c: (c[1] / c[2], c[0]),
    )
    tgt_pct = lowest_earned / lowest_possible
    if src_pct <= tgt_pct:
        return None
    return {
        "target_assignment_id": lowest_id,
        "new_earned": src_pct * lowest_possible,
    }

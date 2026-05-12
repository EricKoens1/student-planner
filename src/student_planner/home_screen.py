"""Launch view: overdue assignments + due-soon buckets.

Overdue is computed at display time (due_date < now AND status NOT IN
('Done', 'Submitted')). `Submitted` is treated as terminal-from-user-
perspective per ADR-026 — once you've handed something in, it shouldn't
nag you in upcoming/overdue. The In-flight one-liner still shows
`Submitted: N` so you can see what's awaiting a grade.

Tasks (per ADR-023) are unioned in alongside assignments and ordered by due
date — the home screen is "what do I need to do next?", and tasks are part
of that picture even though they don't count toward grades. They get a
visual `[task]` marker so they're distinguishable. See ADR-003 and ADR-009.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from color_logger import log

from student_planner._dates import fmt as _fmt, iso as _iso


def render(conn: sqlite3.Connection, now: datetime | None = None) -> None:
    """Print the home screen: header, in-flight counts, overdue, then four due-soon buckets.

    `now` is accepted as an argument so tests can pin the clock.
    """
    if now is None:
        now = datetime.now()

    log("Entering home_screen.render", "tracking")
    print()
    log("===== Student Planner =====", "ui")

    a_counts = _fetch_assignment_in_flight_counts(conn)
    t_counts = _fetch_task_in_flight_counts(conn)
    _render_in_flight(a_counts, t_counts)

    overdue = _fetch_overdue(conn, now)
    # Per 2026-04-29: calendar-day buckets, not rolling 24-hour windows.
    # An item due tomorrow at 9am is "Due Tomorrow", not "Due in ≤ 1 day",
    # even at 11pm tonight. Boundaries are exclusive on the upper end so
    # an item due exactly at midnight lands in the next day's bucket
    # (matches calendar intuition).
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = today_start + timedelta(days=1)
    day2 = today_start + timedelta(days=2)
    day3 = today_start + timedelta(days=3)
    day8 = today_start + timedelta(days=8)
    buckets = [
        ("Due Today",         _fetch_bucket_range(conn, _iso(now), _iso(day1))),
        ("Due Tomorrow",      _fetch_bucket_range(conn, _iso(day1), _iso(day2))),
        ("Due in 2 days",     _fetch_bucket_range(conn, _iso(day2), _iso(day3))),
        ("Due in 3–7 days",   _fetch_bucket_range(conn, _iso(day3), _iso(day8))),
    ]
    log(
        f"Home-screen counts: overdue={len(overdue)}, "
        + ", ".join(f"{lbl}={len(items)}" for lbl, items in buckets),
        "debug",
    )

    if not overdue and not any(items for _, items in buckets):
        print()
        log("(Nothing due in the next 7 days.)", "info")
        return

    if overdue:
        print()
        log("! Overdue:", "ui")
        for r in overdue:
            log(f"  {_format_row(r)}", "ui")

    for label, items in buckets:
        if not items:
            continue
        print()
        log(f"  {label}:", "ui")
        for r in items:
            log(f"    {_format_row(r)}", "ui")


# --- internals ---------------------------------------------------------------

# UNION query selects from BOTH assignments and tasks. Columns are aligned via
# explicit projection so the result rows have a consistent shape for rendering:
#   kind        — 'assignment' or 'task'
#   name        — assignment name or task name
#   due_date    — ISO timestamp string
#   status      — same enum for both
#   code        — class code (NULL for general tasks)
#   is_general  — 0/1 (only meaningful for tasks)

# Per ADR-034: classes.code was dropped in schema v11. The display "code"
# (e.g., "CSC 260") is now a JOIN-derived `subject.code || ' ' || cc.course_number`.
# COALESCEd to '(unlinked)' for the parse-fail rows the user hasn't reconciled.
_OVERDUE_SQL = """
SELECT 'assignment' AS kind, a.name AS name, a.due_date AS due_date,
       a.status AS status,
       COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
       0 AS is_general
FROM assignments a
JOIN classes c ON a.class_id = c.id
LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
LEFT JOIN subjects subj ON cc.subject_id = subj.id
WHERE a.due_date < ? AND a.status NOT IN ('Done', 'Submitted')
UNION ALL
SELECT 'task' AS kind, t.name, t.due_date, t.status,
       COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
       CASE WHEN t.class_id IS NULL THEN 1 ELSE 0 END AS is_general
FROM tasks t
LEFT JOIN classes c ON t.class_id = c.id
LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
LEFT JOIN subjects subj ON cc.subject_id = subj.id
WHERE t.due_date < ? AND t.status NOT IN ('Done', 'Submitted')
ORDER BY due_date ASC
"""


def _fetch_overdue(conn: sqlite3.Connection, now: datetime) -> list[sqlite3.Row]:
    iso = _iso(now)
    return conn.execute(_OVERDUE_SQL, (iso, iso)).fetchall()


def _fetch_bucket_range(
    conn: sqlite3.Connection,
    lo_iso: str,
    hi_iso: str,
) -> list[sqlite3.Row]:
    """Fetch assignments + tasks due in `[lo_iso, hi_iso)`.

    Per the 2026-04-29 calendar-day refactor: callers pass explicit ISO
    timestamps for the calendar-day boundaries (rather than day-offsets
    relative to `now`), so the home-screen render computes them once and
    the bucket function stays simple. Lower bound inclusive; upper
    exclusive — items due exactly at midnight land in the next day's bucket.
    """
    sql = """
        SELECT 'assignment' AS kind, a.name AS name, a.due_date AS due_date,
               a.status AS status,
               COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
               0 AS is_general
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.due_date >= ? AND a.due_date < ?
              AND a.status NOT IN ('Done', 'Submitted')
        UNION ALL
        SELECT 'task' AS kind, t.name, t.due_date, t.status,
               COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
               CASE WHEN t.class_id IS NULL THEN 1 ELSE 0 END AS is_general
        FROM tasks t
        LEFT JOIN classes c ON t.class_id = c.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE t.due_date >= ? AND t.due_date < ?
              AND t.status NOT IN ('Done', 'Submitted')
        ORDER BY due_date ASC
    """
    return conn.execute(sql, (lo_iso, hi_iso, lo_iso, hi_iso)).fetchall()


def _format_row(r: sqlite3.Row) -> str:
    name = r["name"]
    status = r["status"]
    due = _fmt(r["due_date"])
    if r["kind"] == "assignment":
        return f"[{r['code']}] {name}  due {due}  ({status})"
    # task
    if r["is_general"]:
        return f"[task] {name}  due {due}  ({status})"
    return f"[task | {r['code']}] {name}  due {due}  ({status})"


def view_all_upcoming(conn: sqlite3.Connection, now: datetime | None = None) -> None:
    """Flat chronological list of every non-Done assignment + task.

    The home screen caps at 7 days out and buckets by proximity. This view
    shows everything in flight regardless of how far away — useful for
    "what does the rest of the semester look like?" planning.
    """
    if now is None:
        now = datetime.now()
    log("Entering view_all_upcoming", "tracking")

    iso = _iso(now)
    rows = conn.execute(
        """
        SELECT 'assignment' AS kind, a.name AS name, a.due_date AS due_date,
               a.status AS status,
               COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
               0 AS is_general
        FROM assignments a
        JOIN classes c ON a.class_id = c.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE a.status NOT IN ('Done', 'Submitted')
        UNION ALL
        SELECT 'task' AS kind, t.name, t.due_date, t.status,
               COALESCE(subj.code || ' ' || cc.course_number, '(unlinked)') AS code,
               CASE WHEN t.class_id IS NULL THEN 1 ELSE 0 END AS is_general
        FROM tasks t
        LEFT JOIN classes c ON t.class_id = c.id
        LEFT JOIN course_catalog cc ON c.catalog_course_id = cc.id
        LEFT JOIN subjects subj ON cc.subject_id = subj.id
        WHERE t.status NOT IN ('Done', 'Submitted')
        ORDER BY due_date ASC
        """
    ).fetchall()
    log(f"Fetched {len(rows)} in-flight item(s) (assignments + tasks)", "debug")
    print()
    log("--- All Upcoming ---", "ui")
    if not rows:
        log("(Nothing in flight.)", "info")
        return

    overdue_count = sum(1 for r in rows if r["due_date"] < iso)
    if overdue_count:
        log(f"({overdue_count} overdue, {len(rows) - overdue_count} upcoming)", "info")

    for r in rows:
        marker = "  !OVERDUE!" if r["due_date"] < iso else ""
        log(f"  {_format_row(r)}{marker}", "ui")


# In-flight counts are split per-domain so the user can see assignments
# separately from tasks (per ADR-028's discussion: tasks are lower-priority
# todos, surfacing them on their own row reflects that). Assignments use the
# full 5-state enum; tasks use the narrower 3-state enum (no Drafted /
# Submitted columns) per ADR-028.
_ASSIGNMENT_IN_FLIGHT_LABELS = ("Not Started", "In Progress", "Drafted", "Submitted")
_TASK_IN_FLIGHT_LABELS = ("Not Started", "In Progress")

_ASSIGNMENT_IN_FLIGHT_SQL = """
SELECT status, COUNT(*) AS n FROM assignments
WHERE status != 'Done'
GROUP BY status
"""
_TASK_IN_FLIGHT_SQL = """
SELECT status, COUNT(*) AS n FROM tasks
WHERE status != 'Done'
GROUP BY status
"""


def _fetch_assignment_in_flight_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Assignment-only counts per status, Done excluded."""
    return {r["status"]: r["n"] for r in conn.execute(_ASSIGNMENT_IN_FLIGHT_SQL).fetchall()}


def _fetch_task_in_flight_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Task-only counts per status, Done excluded."""
    return {r["status"]: r["n"] for r in conn.execute(_TASK_IN_FLIGHT_SQL).fetchall()}


def _render_in_flight(
    a_counts: dict[str, int], t_counts: dict[str, int]
) -> None:
    """Render the In-flight block with split Assignments / Tasks rows.

    Columns are aligned: the label prefix (`Assignments` / `Tasks`) is padded
    to a fixed width so the em-dash lines up, and each count is right-justified
    to the max digit-width across both rows so the pipes line up too.

    Suppression rules:
    - Both empty → render nothing.
    - Only assignments non-empty → render the Assignments row alone (no header).
    - Only tasks non-empty → render the Tasks row alone (no header).
    - Both non-empty → render `In flight:` header + both indented rows.
    """
    a_total = sum(a_counts.values())
    t_total = sum(t_counts.values())
    if a_total == 0 and t_total == 0:
        return

    # Global count width: max digits across every count we'll print, minimum 1.
    # One shared width so the same column lines up across both rows even when
    # the rows have different magnitudes.
    all_counts = [a_counts.get(l, 0) for l in _ASSIGNMENT_IN_FLIGHT_LABELS]
    all_counts += [t_counts.get(l, 0) for l in _TASK_IN_FLIGHT_LABELS]
    n_w = max(len(str(n)) for n in all_counts)

    # Label prefix padded so the em-dash aligns across rows.
    label_w = max(len("Assignments"), len("Tasks"))

    a_line = f"{'Assignments':<{label_w}} — " + " | ".join(
        f"{label}: {a_counts.get(label, 0):>{n_w}}" for label in _ASSIGNMENT_IN_FLIGHT_LABELS
    )
    t_line = f"{'Tasks':<{label_w}} — " + " | ".join(
        f"{label}: {t_counts.get(label, 0):>{n_w}}" for label in _TASK_IN_FLIGHT_LABELS
    )

    if a_total > 0 and t_total > 0:
        log("In flight:", "ui")
        log(f"  {a_line}", "ui")
        log(f"  {t_line}", "ui")
    elif a_total > 0:
        log(a_line, "ui")
    else:
        log(t_line, "ui")



# Student Planner

A personal command-line tool for tracking classes, assignments, grades, and GPA across multiple schools, with course-catalog-driven prereq auditing and program requirement audits.

© 2026 Eric Koens. All rights reserved.

## About

Replaces ad-hoc spreadsheets for tracking coursework. Everything a student needs in one place:

- Current classes and assignments with due dates and statuses
- Running class grades (raw-points or weighted-categories), with optional drop-in overlays like replace-lowest and per-row bonus weight overrides
- Per-school institutional + career GPA (transfer-aware), plus a cumulative across all schools
- Per-school course catalogs with structured prereq + coreq trees
- Per-school program requirements (majors, minors, gen-ed goals, certifications) with audit + what-if flows

Personal project. Local-only. No server, no sync, no cloud.

## Features

- SQLite-backed storage of student info, multiple schools, classes, assignments, ungraded tasks, and a per-school grade-scale registry
- Home screen: per-domain "in-flight" block (assignments / tasks split, aligned columns, with suppression rules), then overdue and **calendar-day-aligned** due-soon buckets — Due Today / Due Tomorrow / Due in 2 days / Due in 3–7 days — re-rendered every time you return to the main menu
- Multiple schools, each with its own grade scale (custom +/- scales supported); active vs archived
- Three grading modes per class: `raw_points`, `weighted_equal`, `weighted_points` (running grade dispatches by mode)
- Per-class category management for weighted classes (CRUD + soft-validated weights)
- Full assignment lifecycle: add / edit / delete / mark status / View Submitted (interactive triage with one-step Mark Done w/ grade entry) / Add Grade worklist for Done-but-ungraded
- **Bonus / extra-credit assignments** with refill vs overflow types, plus a per-row manual weight-override escape hatch for LMS-discrepancy cases
- **Per-row contribution column** in View Assignments for row-by-row LMS cross-check (`→ earned/possible` shows each item's share of the overall grade)
- **What-If grade calculator** — pick an ungraded assignment, see the worst/middle/best resulting class grade plus a custom-score branch
- 5-state assignment statuses (`Not Started → In Progress → Drafted → Submitted → Done`); `Submitted` excluded from upcoming/overdue views (out of your hands → out of the way)
- Tasks (ungraded items with due dates) with their own narrower 3-state lifecycle, plus class-tied or general/standalone
- Class lifecycle: add / edit / end-class (Current → Past with required-graded gate) / delete / repeat-and-replace for retakes / mark as transferred
- Multi-school degree management: add / edit / delete degrees (per school) with status-aware date prompts
- **Per-school course catalog** with structured prereq + corequisite trees (course-id refs, rename-safe), variable-credit ranges, and symmetric coreq reverse-link prompts for lab/lecture pairs
- **Per-school program requirements** (gen-eds, majors, minors, certifications): three rule kinds (`all`, `choose_n_courses`, `choose_n_credits`) compose into multi-group programs, with cross-program-reuse annotations
- **Program audit** — `Audit Program` walks every assigned program with status markers (in progress / planned / registered); `What-If Program` filters to your current school + flags cross-program overlap
- **Cross-school transfer-credit equivalence** — STC's ENGL 101 satisfies DSU's ENGL 201 prereq via `(subject_code, course_number)` pair-matching
- **Replace-lowest grading rule** — optional drop-in overlay for "final exam replaces lowest test"-style instructor accommodations; conditional one-way fire
- GPA calculation — per-school **institutional** + per-school **career** (transfers in) + per-semester chronological + cumulative across all schools (4-section GPA Summary report)
- **Non-GPA grade codes** (`CR / P / I / W / AU / NC`) auto-seeded into every grade scale — accepted as `final_grade`, silently excluded from GPA math
- **Prereq audit** — walks each Planned/Registered/Current class's prereq tree against the transcript with status markers; soft-warn at Add Class time
- **Two-step semester→class pickers** for Edit Class / Delete Class — same UX as All Classes browse
- Help system Phase 1 — `?` at any pick-menu shows per-option help text
- Gated Delete School (refuses to delete schools with classes / catalog / subjects / degrees / programs attached)

## Requirements

- Python 3.10+ (uses `match` / `case`)
- `platformdirs` (installed automatically)
- A small in-house colored-logger package — [color_logger](https://github.com/EricKoens1/color_logger) (installed automatically from GitHub)

On Ubuntu / Debian the Python binary is `python3`, not `python`. Use `python3` for the setup steps below (or install `python-is-python3` to alias it).

## Install (in a virtualenv — recommended)

From the project root:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"     # omit [dev] if you don't want pytest
```

## Run

With the venv activated:

```bash
student-planner
# or equivalently
python -m student_planner
```

Without activating, invoke the venv's Python directly:

```bash
.venv/bin/python -m student_planner
```

On first launch the app will walk you through a short setup (name, email, student ID, current school, current degree).

## Tests

```bash
pytest
```

The full suite is at 619 passing tests as of 2026-05-12. Schema version v22.

## Data location

User data (the SQLite DB) is stored in the OS-appropriate user data directory, **not** inside the repo:

- Linux: `~/.local/share/student-planner/tracker.db`
- macOS: `~/Library/Application Support/student-planner/tracker.db`
- Windows: `%LOCALAPPDATA%\student-planner\tracker.db`

This keeps code and user data separate so the tool is cleanly installable / portable.

## Project Structure

```
student-planner/
├── pyproject.toml
├── README.md
├── PROJECT.md                  # Scope and design overview (data model, grading rules, menu structure)
├── src/
│   └── student_planner/
│       ├── __main__.py         # CLI entry point + argparse + color_logger setup
│       ├── db.py               # Schema, connection, migrations (currently v22)
│       ├── models.py           # Enums (AssignmentStatus, TaskStatus, ClassStatus, GradingMode, EducationStatus)
│       ├── _prompt.py          # Shared input helpers (prompt_pick / prompt_required / etc.)
│       ├── _dates.py           # ISO/date helpers + overdue marker
│       ├── setup.py            # First-launch setup flow
│       ├── menu.py             # Interactive menu loop
│       ├── home_screen.py      # Overdue + calendar-day due-soon buckets, in-flight summary, View All Upcoming
│       ├── student_info.py     # student_info display + school/degree CRUD
│       ├── classes.py          # Class CRUD, end-class, repeat/replace, list current/all (browse), 2-step pickers
│       ├── categories.py       # Per-class category CRUD for weighted modes
│       ├── assignments.py      # Assignment CRUD + Mark Status + Add Grade + View Assignments + View Submitted
│       ├── tasks.py            # Task CRUD + Upcoming Tasks + View All Tasks
│       ├── grades.py           # Running-grade math + institutional / career / cumulative GPA + replace-lowest + what-if
│       ├── grade_scales.py     # Grade-scale registry CRUD (+/- letter support; non-GPA codes)
│       ├── replace_lowest.py   # Manage Replace-Lowest Rule flow
│       ├── what_if_grades.py   # What-If grade calculator (per-assignment projection)
│       ├── transfers.py        # Mark Class as Transferred flow
│       ├── audit/
│       │   ├── prereq.py       # Prereq audit + cross-school equivalence
│       │   └── program.py      # Program audit + What-If program + cross-program reuse annotation
│       ├── reports.py          # Reports views (4-section GPA Summary)
│       ├── subjects.py         # Per-school subject prefixes (CSC, MATH, ...)
│       ├── course_catalog.py   # Per-school course catalog CRUD + prereq/coreq builder
│       └── programs.py         # Per-school requirement bundles (gen-ed / major / minor / certification)
└── tests/                      # 619 tests
```

## Status

Active personal project. Core promise shipped: tracks classes / assignments / grades / GPA across multiple schools, plans future semesters with `Planned` and `Registered` statuses, audits progress against assigned programs and against course prereqs, and handles real-world edge cases (transfers, retakes, non-GPA grade codes, replace-lowest rules, refill vs overflow bonuses, LMS-discrepancy bonus overrides). See `PROJECT.md` for full design notes.

# Student Planner — Project Notes

Personal tool to replace ad-hoc spreadsheets with a real, structured tracker for classes, assignments, grades, GPA, and (eventually) course planning.

## Purpose

Keep everything related to being a student in one place:

- **Current classes** — assignments with due dates, statuses, and running grades
- **Past classes** — preserved with final grades for GPA history
- **Multiple schools** — current DSU work alongside historic STI classes and degree
- **Course planning** (future) — absorbing the course-planner project: prereq chains, multi-semester plans, degree audits

## Scope

- Single user per installation, but the DB lives in the OS user-data directory so the codebase itself is distributable.
- Local-only: SQLite file, no server, no sync.
- Interactive CLI for now. A TUI or web view may come later but the CLI stays first-class.

## Data Model (high level)

All tables live in one SQLite file.

### `schools`
`id`, `name`, `abbreviation`, `grade_scale_id`, `passing_grade` (TEXT nullable, added v14 per ADR-039 — letter from the school's grade scale used by the prereq audit; NULL means "any letter passes")

### `grade_scales` / `grade_scale_entries`
`grade_scales`: `id`, `name`
`grade_scale_entries`: `scale_id`, `letter`, `gpa_points` (nullable as of v17 per ADR-043 — NULL = "letter exists in scale but doesn't contribute to GPA"; covers transcript codes `CR / P / I / W / AU / NC` which are seeded into every scale automatically)

Per-school letter → GPA-points mapping. DSU and STC both use straight letters (A=4.0 … F=0.0) plus the 6 non-GPA codes.

### `student_info`
Single row: `name`, `email`, `student_id`, `current_school_id`. Populated by initial-setup flow on first launch.

### `education_history`
`id`, `school_id`, `degree_title`, `start_date`, `end_date`, `status` (`in_progress` / `completed`).

### `classes`
`id`, `school_id`, `catalog_course_id` (nullable FK to `course_catalog.id`, ON DELETE SET NULL — added v11 per ADR-034), `name`, `semester_year` (INTEGER nullable — added v12 per ADR-035), `semester_season` (TEXT nullable, CHECK enum `Spring | Summer | Fall | Winter` — added v12 per ADR-035), `credits`, `status` (`planned` / `registered` / `in_progress` / `completed` / `withdrawn` / `dropped` — `planned` and `registered` added v13 per ADR-036; both require `(semester_year, semester_season)` to be NOT NULL via a table-level CHECK), `final_grade` (nullable letter), `grading_mode` (`raw_points` | `weighted_equal` | `weighted_points` — see ADR-018), `replaced_by_class_id` (nullable FK to `classes.id`), `notes`, `instructor` (nullable, added in v3), `replace_lowest_source_assignment_id` / `replace_lowest_target_category_id` / `replace_lowest_target_assignment_id` (all nullable FKs added v15 per ADR-041 — optional grading overlay where one assignment's score replaces the lowest in a target; mode-aware target shape; conditional one-way fire), `transferred_to_school_id` (nullable FK to `schools.id`, ON DELETE SET NULL — added v16 per ADR-042; NULL = not transferred, NOT NULL = was transferred to that school's career GPA). The `(SUBJECT, NUMBER)` pair is no longer stored on the class — it's derived via JOIN through `course_catalog` + `subjects`. Display reconstructs `"CSC 260"` from `subjects.code || ' ' || course_catalog.course_number`. Classes with `catalog_course_id IS NULL` are unreconciled migration parse-fails; they show as `[ABBR/(unlinked)]` and surface in My Classes → Reconcile with Catalog. The semester pair is rendered as `"Season Year"` via `format_semester(year, season)` and sorted via `_semester_sort_key(year, season)` — both in `classes.py`. Both columns may be NULL together (no semester recorded — e.g., legacy STC classes or transfer credit-by-exam); partial NULL is allowed by the schema (a class can have `(year=2008, season=NULL)` for credit-by-exam classes that don't have a real term — see All Classes browse for the year-only bucket).

### `categories`
Only populated when the class is in a weighted mode (`weighted_equal` or `weighted_points`):
`id`, `class_id`, `name`, `weight_percent`. Weights are soft-validated (warning if they don't sum to 100), not enforced — see ADR-020.

### `assignments`
`id`, `class_id`, `category_id` (nullable — required only when the class uses weighted categories), `name`, `status` (`Not Started` | `In Progress` | `Drafted` | `Submitted` | `Done`), `due_date` (datetime), `points_earned` (nullable), `points_possible`, `notes`, `is_bonus` (BOOLEAN, default 0 — per ADR-029, bonus rows add to the running-grade numerator without adding to the denominator).

### `tasks`
Ungraded items with due dates that don't count toward any grade — "submit FAFSA", "watch lecture 3", etc. Per ADR-023:
`id`, `class_id` (nullable — null means a general/standalone task), `name`, `status` (`Not Started` | `In Progress` | `Done` — narrower 3-state enum per ADR-028, decoupled from `AssignmentStatus`), `due_date`, `notes`.

### `subjects` (added v9, per ADR-030)
Per-school department prefixes (`CSC` for Computer Science, `MATH` for Mathematics, etc.).
`id`, `school_id` (FK to schools, ON DELETE CASCADE), `code` ("CSC"), `name` ("Computer Science"). Composite UNIQUE on `(school_id, code)` so different schools can use the same code with their own meanings.

### `course_catalog` (added v9, per ADR-030)
Per-school catalog of *available* courses (distinct from `classes`, which is what the user has *taken*).
`id`, `school_id`, `subject_id` (FK to subjects), `course_number` (TEXT — supports "260", "101L", etc.), `name`, `credits_min`, `credits_max` (integer range — equal for fixed-credit, `min < max` for variable like Independent Study at "1-3"), `description`, `prereqs_json` / `prereqs_text` (mutually exclusive — structured JSON tree OR free-text fallback), `coreqs_json` / `coreqs_text` (same shape, for corequisites). Tree leaf shapes: `null` (no requirement), bare integer (single course required), or — per ADR-038 for prereqs only — `{"course": id, "concurrent": true}` (single course required, but can be taken in the same semester). Group nodes: `{"and": [...]}` / `{"or": [...]}` with refs as integer course-catalog ids (rename-safe). Two levels max. Composite UNIQUE on `(school_id, subject_id, course_number)`. Catalog is mutable at runtime through Add Course / Edit Course flows; intentionally not yet linked from `classes` (separate forthcoming commit).

### `programs` (added v10, per ADR-031)
Per-school requirement bundles — a GenEd goal, a major, a minor, a certificate. Reusable + standalone.
`id`, `school_id` (FK), `name` (UNIQUE per school), `description`, `total_credits` (nullable). The actual requirement structure lives in child tables (groups + options).

### `requirement_groups` (added v10, per ADR-031)
Each program has any number of groups; each group represents one requirement clause.
`id`, `program_id` (FK), `name` (nullable — display only, e.g., "Required" or "Choose one of"), `display_order`, `rule_kind` (`all` | `choose_n_courses` | `choose_n_credits`), `rule_n` (NULL when `all`; positive integer otherwise — count of courses or credits). CHECK enforces nullability. Audit logic per rule_kind: `all` requires every option's course in the user's transcript; `choose_n_courses` requires ≥ rule_n options completed; `choose_n_credits` requires ≥ rule_n credit-sum from completed options.

### `requirement_options` (added v10, per ADR-031)
Each group has any number of options; each option points at a specific course in the catalog.
`id`, `group_id` (FK, ON DELETE CASCADE), `course_id` (FK to course_catalog, ON DELETE CASCADE — option dies if its course is removed; group + program survive), `notes` (nullable, per-option annotation like "only the Cultural Diversity section qualifies"). UNIQUE on `(group_id, course_id)`.

## Grading Model

Three modes per class (per ADR-018):

- **`raw_points` (default)** — class grade = `sum(points_earned) / sum(points_possible)` over *graded* assignments only. Matches how most DSU classes are actually scored (e.g., CSC 300 currently at 48.16 / 49).
- **`weighted_equal`** — assignments belong to categories; each category has a `weight_percent` (summing to ~100%). Within a category, each assignment counts equally regardless of point value (mean-of-percentages). Class grade = weighted average of category averages.
- **`weighted_points`** — same as `weighted_equal` except the per-category average is `sum(earned) / sum(possible)` across the category's assignments (point values matter within the category).

Both weighted modes share the same machinery; the only difference is the per-category formula. The running grade and `class_graded_points` display are normalized to the categories that have at least one graded assignment (per ADR-021 + ADR-024) — so a class with only Exams graded so far doesn't pretend the un-touched Final 20% is part of the denominator.

Ungraded assignments (`points_earned IS NULL`) are excluded from the running grade until graded.

### Bonus / extra-credit assignments

Per ADR-029, an assignment can be flagged `is_bonus` to mark it as extra credit. A bonus row's `points_earned` adds to the running-grade numerator but its `points_possible` does NOT add to the denominator. Effect: a perfect bonus *lifts* the percentage above what it would be without the bonus; a partial bonus lifts it less; doing nothing on the bonus is neutral. Mathematics by mode:

- **`raw_points`** — Numerator = sum of `points_earned` over all graded assignments (bonus + regular). Denominator = sum of `points_possible` over graded *non-bonus* only. Uncapped (matches Canvas / D2L). A 100/100 class with a 5/5 bonus shows 105.0%.
- **`weighted_points`** — Per category: numerator = sum(earned) over all graded items in the category (bonus + regular); denominator = sum(possible) over graded *non-bonus* items only. The category's `cat_avg` can exceed 100%, which carries into the class total via `weight × cat_avg`.
- **`weighted_equal`** — **Deferred**, per ADR-029. Bonus rows are stored, marked `[bonus]` in views, but excluded from the running-grade calculation entirely. The user is warned at add-assignment time. The deferral exists because all three plausible algorithms for fitting a no-denominator bonus into a mean-of-percentages formula are unverified against an LMS. Will be revisited when an LMS reference for a `weighted_equal` class with bonuses is available.

Bonus-only categories (no regular items graded yet) are skipped — a bonus has no defined `cat_avg` without a regular item to live against.

### Replace-lowest grading rule (per ADR-041)

An optional drop-in overlay on top of the 3 grading modes. A class can have a single rule that says "the score from assignment X replaces the lowest score in [target Y]," conditionally — only fires when source% > target%, so the rule can never lower a grade. Mode-aware target shape: weighted modes target a category (rule finds the lowest non-bonus assignment in it at evaluation time); raw_points targets a specific assignment. Three nullable columns on `classes` (`replace_lowest_source_assignment_id`, `replace_lowest_target_category_id`, `replace_lowest_target_assignment_id`) — exactly one target type set per active rule. Rule-shape consistency enforced at the application layer + 3 triggers (CHECK can't be used because it fires before AFTER UPDATE triggers, breaking FK SET NULL cascades). Math integration: `grades._lookup_replace_lowest_swap(conn, class_id)` returns either None (no rule / inert / source ≤ target) or `{target_assignment_id, new_earned}`; `_raw_points_sum` and `_weighted_points_sum` apply the swap before computing. Bonus rows excluded from target search; source can't be a bonus row. Display annotation `(replace-lowest applied: TARGET ← SOURCE)` or `(replace-lowest set, not yet applied)` in `list_current_classes`.

## Statuses

### Assignment statuses

`Not Started` → `In Progress` → `Drafted` → `Submitted` → `Done`

- **Drafted** = the work is finished but not yet submitted (proofreading / waiting on a partner / parking it overnight before sending).
- **Submitted** = handed in / posted, but not yet graded or otherwise confirmed. The "in limbo" state. Per ADR-026, `Submitted` is treated as terminal-from-the-user's-perspective for visibility purposes: items in this state are hidden from upcoming/overdue/due-soon views, on the principle that once it's been handed in there's nothing for you to act on. They surface in the In-flight one-liner counts and in the dedicated **View Submitted** flow under the Assignments menu.
- **Done** = terminal. Either graded, or wrapped up and needs no follow-up.

### Task statuses

`Not Started` → `In Progress` → `Done`

Per ADR-028, tasks have their own narrower 3-state enum (`TaskStatus` in `models.py`). Tasks are todo-shaped, not assignment-shaped — `Drafted` (proofread / parking) and `Submitted` (handed in, awaiting acceptance) are assignment-vocabulary states that don't fit a todo's lifecycle. ADR-028 supersedes the enum-sharing piece of ADR-023.

**Overdue is NOT a stored status.** It's computed at display time:

```
is_overdue = due_date < now AND status NOT IN ('Done', 'Submitted')
```

The stored status stays whatever the user last set, so late-completed work retains its real state when marked `Done`. The `Submitted` exclusion is the ADR-026 visibility rule — a Submitted-but-past-due item isn't actionable as "overdue" in the user-facing sense, since they've already done their part.

## GPA Rules

- Letter → GPA points comes from the class's school's grade scale (not a global constant). Letters whose `gpa_points` is NULL (non-GPA codes — `CR / P / I / W / AU / NC` per ADR-043) are stored as `final_grade` but silently excluded from GPA math.
- `status = 'completed' AND replaced_by_class_id IS NULL` → counted.
- `status IN ('withdrawn', 'dropped')` → excluded entirely (W / WW don't affect GPA).
- `final_grade = 'F'` with `status = 'completed'` → 0.0 points, credits still count toward denominator.
- **Repeats**: new class row for the retake; original gets `replaced_by_class_id` set to the new row's id. Original stays for transcript history; only the repeat counts.

### Per-school + cumulative GPA (per ADR-042)

Three GPA functions in `grades.py`, each filtering the same `_aggregate_gpa` helper:

- **`school_gpa(conn, school_id)` — institutional**. Filter: `school_id = X` only. Just classes earned at that school; transfers OUT to other schools still count for institutional (you took the class there).
- **`school_career_gpa(conn, school_id)` — career**. Filter: `school_id = X OR transferred_to_school_id = X`. Matches what the school's portal shows (origin + accepted transfers in). The grade-points lookup uses the *origin* school's grade scale for transferred-in rows (an STC "B" transferred to DSU is judged by STC's scale, mirroring how transfer credit appears on DSU's portal).
- **`cumulative_gpa(conn)`** — every completed-non-replaced class counted exactly once via its origin row. Replaces the underspecified `combined_gpa` (kept as a soft-deprecated alias).

The Tools → GPA Summary report renders 4 sections: Institutional GPAs (per school) / Career GPAs (per school, with `[+N transfer(s) from ORIGIN]` annotations) / By Semester (chronological) / Cumulative across all schools. Schools with no transfers in show identical institutional + career numbers; the career line is rendered anyway for parity. The `Mark Class as Transferred` flow at My Classes → option 12 sets `transferred_to_school_id` for a completed class.

## Home Screen Layout

Re-rendered every time the main menu loops (not just at launch — submenus do not re-render to keep focused tasks uncluttered):

```
===== Student Planner =====
In flight:
  Assignments — Not Started: 11 | In Progress:  2 | Drafted:  0 | Submitted:  1
  Tasks       — Not Started:  5 | In Progress:  0
{ Overdue — sorted oldest first }
{ Due Today }
{ Due Tomorrow }
{ Due in 2 days }
{ Due in 3–7 days }
```

Bucket boundaries are calendar-day-aligned (per the 2026-04-29 polish round 1) — computed from `today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)` rather than rolling 24-hour windows. Lower bound inclusive, upper exclusive: an item due exactly at midnight lands in the next day's bucket.

The In-flight rows are aligned for table-like readability: the `Tasks` label is padded so the em-dash lines up under `Assignments`, and counts are right-justified to a shared width (max digit-count across both rows, minimum 1) so the pipes line up across columns.

The "In flight" block is split per-domain (per ADR-028) so the user can see assignments separately from tasks — assignments are higher-priority and use the full 5-state enum; tasks are lower-priority todos with a narrower 3-state lifecycle (`Not Started | In Progress | Done`). Suppression rules: when both domains are empty the whole block is hidden; when only one domain has in-flight items, that row is rendered alone without the `In flight:` header (so a degenerate "I have one assignment" state stays a one-liner). Assignment counts include `Submitted` — that's where the user sees the awaiting-grade pulse. The Overdue and due-soon buckets, in contrast, exclude both `Done` AND `Submitted` per ADR-026. Buckets are non-overlapping. Both assignments and tasks are unioned in (per ADR-023) — tasks get a `[task]` marker for general or `[task | CSC 300]` for class-tied. Items due beyond 7 days don't appear on the home screen — use the main menu's **View All Upcoming** for the unbounded chronological list (also excludes `Submitted`).

## Menu Structure

`My Info` is the student-information hub: everything *about the student* (their info, classes, schools, degrees, scales, assigned programs) lives here. The main menu is intentionally short — the daily-action surface is `Assignments` / `Tasks` / `View All Upcoming`, and the audit/report surface is `Tools`.

```
=====  Main Menu  =====
1. My Info
   1. Display Info
   2. Edit Info
   3. My Classes
      1. Current Classes
      2. All Classes               (browse by semester → grouped by status; per ADR-038)
      3. Planned & Registered Classes  (per ADR-037)
         1. View Planned & Registered Classes
         2. Edit Planned/Registered Class
         3. Delete Planned/Registered Class
         4. Mark Planned as Registered
         5. Mark Registered as Current
      4. Add New Class             (catalog/stub fork per ADR-034; status picker per ADR-036)
      5. Edit Class                (two-step semester→class picker)
      6. End Class                 (mark complete / withdrawn / dropped)
      7. Mark Class as Repeated    (link a retake to its original)
      8. Manage Categories         (weighted classes only)
      9. Delete Class              (two-step semester→class picker)
     10. Reconcile with Catalog    (link unreconciled classes per ADR-034)
     11. Manage Replace-Lowest Rule (per ADR-041)
     12. Mark Class as Transferred (per ADR-042)
     13. What-If Grades            (per-assignment projection of overall class grade; per ADR-050)
   4. My Schools                 (per-school CRUD + per-school catalog; per ADR-030)
      1. List Schools
      2. Add School
      3. Edit School
      4. Delete School           (gated — refuses if school has classes/catalog/subjects/degrees/programs)
      5. Manage Catalog          (per school)
         1. List Catalog         (browse: Subject → Range → Course → Detail; per ADR-032)
         2. Add Course
         3. Edit Course
         4. Delete Course
         5. Manage Subjects      (List / Add / Edit / Delete)
      6. Manage Programs         (per school, per ADR-031)
         1. List Programs
         2. Add Program
         3. Edit Program
         4. Delete Program
         5. Copy Program from another school   (per ADR-033)
      7. Archive School          (per ADR-044)
      8. Unarchive School
   5. Add Degree
   6. Edit Degree
   7. Delete Degree
   8. Manage Grade Scales        (List / Add / Edit / Delete scales)
   9. Manage Assigned Programs   (per ADR-045 — student-level junction)
      1. List Assigned Programs
      2. Assign a Program        (pick school → pick program → pick role)
      3. Remove an Assignment
2. Assignments
   1. Upcoming Assignments      (excludes Done + Submitted per ADR-026)
   2. View Submitted            (interactive triage: Mark Done w/ grade, or Mark Rejected → In Progress; per ADR-027)
   3. View Assignments          (per class — full detail w/ orphan section)
   4. Mark Status
   5. Add Grade                 (worklist: Done-but-ungraded)
   6. Edit Assignment
   7. Add Assignment
   8. Delete Assignment
3. Tasks
   1. Upcoming Tasks
   2. View All Tasks            (grouped by status)
   3. Mark Status
   4. Edit Task
   5. Add Task
   6. Delete Task
4. View All Upcoming            (assignments + tasks, chronological, unbounded)
5. Tools                        (renamed from Reports per ADR-039)
   1. GPA Summary               (per-school institutional + career, plus by-semester + cumulative)
   2. Audit Plan                (prereq audit across Planned/Registered/Current; per ADR-039)
   3. Audit Program             (assigned programs; per ADR-045 + ADR-046 allocation)
   4. What-If Program           (audit any program at your current school; per ADR-045)
0. Quit
```

User-facing menu strings deliberately omit `(per ADR-N)` annotations — those references stay in source comments + this doc. Submenu numbering shifts as features land; `menu.py` is the source of truth.

## Data / Reference Files

The catalog is now a runtime DB table (`course_catalog` + `subjects`, schema v9, per ADR-030 — supersedes ADR-011). The legacy ODS/JSON artifacts below are kept for the manual data-entry pass:

- `data/source/dsu_courses.ods` — source catalog of DSU courses. Manual reference for entry through the Add Course flow; not parsed automatically. Eric is entering program-relevant courses one-by-one. CSV bulk-import is a planned follow-up commit.
- `src/student_planner/data/dsu_courses.json` — empty placeholder, vestigial from the ADR-011-deferred-converter approach. Slated for cleanup.
- Non-DSU classes (e.g., STI history) are entered free-text into `classes` — they don't require a catalog row. Catalog rows for STI can be added if/when needed.

## Distribution

Packaged with `hatchling`, installable via `pip install -e .` or `pip install .`. Each user gets their own data dir via `platformdirs`. Sharing the code with other DSU students is a stretch goal, not a near-term focus.

## Version Control

Tracked on self-hosted Gitea: `ssh://git@10.10.110.54:222/admin/student-planner.git`

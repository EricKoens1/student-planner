"""SQLite schema, connection, and initialization.

The DB lives under platformdirs.user_data_dir("student-planner") — never in the repo.
Schema mirrors PROJECT.md § Data Model. All setup here is idempotent so `initialize()`
is safe to call on every launch.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from color_logger import log
from platformdirs import user_data_dir

APP_NAME = "student-planner"
DB_FILENAME = "tracker.db"

DEFAULT_GRADE_SCALE_NAME = "Straight Letters (A-F, 4.0)"
_DEFAULT_GRADE_SCALE_ENTRIES: list[tuple[str, float | None]] = [
    ("A", 4.0),
    ("B", 3.0),
    ("C", 2.0),
    ("D", 1.0),
    ("F", 0.0),
]

# Per ADR-043: non-GPA codes per the STC catalog (and common to most US
# college transcripts). Stored with `gpa_points = NULL` so they're
# accepted as final_grade letters but excluded from GPA math. Seeded into
# every existing scale via INSERT OR IGNORE on migration + scale create.
_NON_GPA_CODES: list[str] = ["CR", "P", "I", "W", "AU", "NC"]

CURRENT_SCHEMA_VERSION = 22

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS grade_scales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS grade_scale_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scale_id INTEGER NOT NULL REFERENCES grade_scales(id) ON DELETE CASCADE,
    letter TEXT NOT NULL,
    gpa_points REAL,  -- NULL = non-GPA code (CR / P / I / W / AU / NC) per ADR-043
    UNIQUE (scale_id, letter)
);

CREATE TABLE IF NOT EXISTS schools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    abbreviation TEXT NOT NULL UNIQUE,
    grade_scale_id INTEGER NOT NULL REFERENCES grade_scales(id),
    passing_grade TEXT,
    archived_at TEXT  -- ISO timestamp; NULL = active. Per ADR-044.
);

CREATE TABLE IF NOT EXISTS student_info (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    student_id TEXT NOT NULL,
    current_school_id INTEGER NOT NULL REFERENCES schools(id)
);

CREATE TABLE IF NOT EXISTS education_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    degree_title TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed'))
);

CREATE TABLE IF NOT EXISTS classes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    catalog_course_id INTEGER REFERENCES course_catalog(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    semester_year INTEGER,
    semester_season TEXT CHECK (semester_season IN ('Spring', 'Summer', 'Fall', 'Winter')),
    credits INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('planned', 'registered', 'in_progress', 'completed', 'withdrawn', 'dropped')),
    final_grade TEXT,
    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_equal', 'weighted_points')),
    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
    notes TEXT,
    instructor TEXT,
    replace_lowest_source_assignment_id INTEGER REFERENCES assignments(id) ON DELETE SET NULL,
    replace_lowest_target_category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    replace_lowest_target_assignment_id INTEGER REFERENCES assignments(id) ON DELETE SET NULL,
    transferred_to_school_id INTEGER REFERENCES schools(id) ON DELETE SET NULL,
    CHECK (
        status NOT IN ('planned', 'registered')
        OR (semester_year IS NOT NULL AND semester_season IS NOT NULL)
    )
    -- Per ADR-041: replace-lowest rule shape (source set XOR-paired with
    -- exactly one target type) is enforced at the application layer rather
    -- than via CHECK because SQLite evaluates CHECKs before AFTER UPDATE
    -- triggers, which makes FK SET NULL cascades from assignment / category
    -- deletes incompatible with a strict shape CHECK. The triggers below
    -- keep the columns mutually consistent on FK SET NULL.
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    weight_percent REAL NOT NULL,
    UNIQUE (class_id, name)
);

CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Drafted', 'Submitted', 'Done')),
    due_date TEXT NOT NULL,
    points_earned REAL,
    points_possible REAL NOT NULL,
    notes TEXT,
    is_bonus INTEGER NOT NULL DEFAULT 0,
    bonus_type TEXT,
    bonus_weight_override REAL,
    CHECK (bonus_type IS NULL OR bonus_type IN ('refill', 'overflow')),
    CHECK (is_bonus = 1 OR bonus_type IS NULL),
    CHECK (is_bonus = 1 OR bonus_weight_override IS NULL)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Done')),
    due_date TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS subjects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    UNIQUE (school_id, code)
);

CREATE TABLE IF NOT EXISTS course_catalog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    course_number TEXT NOT NULL,
    name TEXT NOT NULL,
    credits_min INTEGER NOT NULL,
    credits_max INTEGER NOT NULL,
    description TEXT,
    prereqs_json TEXT,
    prereqs_text TEXT,
    coreqs_json TEXT,
    coreqs_text TEXT,
    UNIQUE (school_id, subject_id, course_number),
    CHECK (credits_min <= credits_max),
    CHECK (credits_min >= 0),
    CHECK (prereqs_json IS NULL OR prereqs_text IS NULL),
    CHECK (coreqs_json IS NULL OR coreqs_text IS NULL)
);

-- Per ADR-048: `type` carries program category (replaces student_programs.role
-- from the v19 schema). `parent_program_id` is required iff `type = 'specialization'`,
-- enforced by the inline CHECK; ON DELETE RESTRICT means a parent can't be
-- deleted while specializations point at it. `requires_specialization` is only
-- meaningful when `type = 'major'` — ignored at audit time for other types,
-- not CHECK-gated so toggling type doesn't lose the value.
-- `type` defaults to 'major' purely for test/dev ergonomics; production
-- authoring (add_program_flow) always supplies it explicitly.
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    description TEXT,
    total_credits INTEGER,
    type TEXT NOT NULL DEFAULT 'major'
        CHECK (type IN ('major', 'minor', 'gen_ed', 'certification', 'specialization', 'other')),
    parent_program_id INTEGER REFERENCES programs(id) ON DELETE RESTRICT,
    requires_specialization INTEGER NOT NULL DEFAULT 0,
    UNIQUE (school_id, name),
    CHECK ((type = 'specialization' AND parent_program_id IS NOT NULL)
        OR (type != 'specialization' AND parent_program_id IS NULL))
);

-- Per ADR-048: `shareable` is the per-group authoring intent for cross-program
-- sharing. Default false (strict). Type-driven overrides (gen_ed always non-
-- shareable, minor / certification always shareable) are applied at audit time
-- via _compute_effective_shareable; the column stores the user's intent verbatim.
CREATE TABLE IF NOT EXISTS requirement_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
    name TEXT,
    display_order INTEGER NOT NULL DEFAULT 0,
    rule_kind TEXT NOT NULL CHECK (rule_kind IN ('all', 'choose_n_courses', 'choose_n_credits')),
    rule_n INTEGER,
    shareable INTEGER NOT NULL DEFAULT 0,
    CHECK ((rule_kind = 'all' AND rule_n IS NULL) OR
           (rule_kind != 'all' AND rule_n IS NOT NULL AND rule_n > 0))
);

CREATE TABLE IF NOT EXISTS requirement_options (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL REFERENCES requirement_groups(id) ON DELETE CASCADE,
    course_id INTEGER NOT NULL REFERENCES course_catalog(id) ON DELETE CASCADE,
    notes TEXT,
    UNIQUE (group_id, course_id)
);

-- Per ADR-045: programs assigned to the student. UNIQUE on program_id alone.
-- student_id mirrors the single-row CHECK pattern from student_info.
-- Per ADR-048: `role` column dropped; type now lives on `programs.type`.
CREATE TABLE IF NOT EXISTS student_programs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL DEFAULT 1 CHECK (student_id = 1)
        REFERENCES student_info(id) ON DELETE CASCADE,
    program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
    UNIQUE (program_id)
);

-- Per ADR-041: when an FK SET NULL on assignment/category delete fires
-- against any of the replace-lowest columns, the table-level CHECK would
-- fail (rule shape requires source-and-one-target paired). These triggers
-- clear the whole rule atomically so the CHECK stays satisfied.
CREATE TRIGGER IF NOT EXISTS trg_replace_lowest_clear_on_source_null
AFTER UPDATE OF replace_lowest_source_assignment_id ON classes
WHEN NEW.replace_lowest_source_assignment_id IS NULL
  AND (NEW.replace_lowest_target_category_id IS NOT NULL
       OR NEW.replace_lowest_target_assignment_id IS NOT NULL)
BEGIN
    UPDATE classes
    SET replace_lowest_target_category_id = NULL,
        replace_lowest_target_assignment_id = NULL
    WHERE id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_replace_lowest_clear_on_target_cat_null
AFTER UPDATE OF replace_lowest_target_category_id ON classes
WHEN NEW.replace_lowest_target_category_id IS NULL
  AND NEW.replace_lowest_target_assignment_id IS NULL
  AND NEW.replace_lowest_source_assignment_id IS NOT NULL
BEGIN
    UPDATE classes
    SET replace_lowest_source_assignment_id = NULL
    WHERE id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_replace_lowest_clear_on_target_asn_null
AFTER UPDATE OF replace_lowest_target_assignment_id ON classes
WHEN NEW.replace_lowest_target_assignment_id IS NULL
  AND NEW.replace_lowest_target_category_id IS NULL
  AND NEW.replace_lowest_source_assignment_id IS NOT NULL
BEGIN
    UPDATE classes
    SET replace_lowest_source_assignment_id = NULL
    WHERE id = NEW.id;
END;
"""


# Indexes are split out so they run AFTER `_run_migrations` brings every
# column referenced below into existence on an upgrading DB. SCHEMA's
# `CREATE TABLE IF NOT EXISTS` is a no-op for existing tables, but
# `CREATE INDEX IF NOT EXISTS` only checks the index name — not the
# referenced column. On a v19 DB upgrading to v20, `programs` already
# exists without `parent_program_id`, so the index would error against
# the live table. Order is: tables → migrations → indexes.
SCHEMA_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_assignments_class_id ON assignments(class_id);
CREATE INDEX IF NOT EXISTS idx_assignments_due_date ON assignments(due_date);
CREATE INDEX IF NOT EXISTS idx_classes_school_id ON classes(school_id);
CREATE INDEX IF NOT EXISTS idx_tasks_class_id ON tasks(class_id);
CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date);
CREATE INDEX IF NOT EXISTS idx_subjects_school_id ON subjects(school_id);
CREATE INDEX IF NOT EXISTS idx_course_catalog_school_id ON course_catalog(school_id);
CREATE INDEX IF NOT EXISTS idx_course_catalog_subject_id ON course_catalog(subject_id);
CREATE INDEX IF NOT EXISTS idx_programs_school_id ON programs(school_id);
CREATE INDEX IF NOT EXISTS idx_programs_parent_program_id ON programs(parent_program_id);
CREATE INDEX IF NOT EXISTS idx_requirement_groups_program_id ON requirement_groups(program_id);
CREATE INDEX IF NOT EXISTS idx_requirement_options_group_id ON requirement_options(group_id);
CREATE INDEX IF NOT EXISTS idx_requirement_options_course_id ON requirement_options(course_id);
CREATE INDEX IF NOT EXISTS idx_student_programs_program_id ON student_programs(program_id);
"""


def db_path() -> Path:
    """Path to the on-disk SQLite DB (creates the parent directory if needed)."""
    data_dir = Path(user_data_dir(APP_NAME))
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / DB_FILENAME


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open a connection with foreign keys enabled and sqlite3.Row as row factory."""
    resolved = str(path) if path is not None else str(db_path())
    conn = sqlite3.connect(resolved)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    log(f"Connected to {resolved}", "database")
    return conn


def initialize(conn: sqlite3.Connection) -> None:
    """Create tables if missing, run pending migrations, seed reference data.

    Safe to call repeatedly — tables use `IF NOT EXISTS`, the migration runner
    is a no-op when already at the latest version, and the seed uses
    `INSERT OR IGNORE`.

    Order is load-bearing: tables → bootstrap → migrations → indexes. The
    indexes can't run before migrations because `CREATE INDEX IF NOT EXISTS`
    only checks the index name, not the referenced column — and an upgrading
    DB's existing tables don't have the new columns yet.
    """
    conn.executescript(SCHEMA)
    # Bootstrap version row only on a truly fresh DB. On an existing v1 DB the
    # row (1) is already there, so we leave it alone — _run_migrations will
    # add (2) after the migration succeeds.
    has_any_version = conn.execute("SELECT 1 FROM schema_version LIMIT 1").fetchone()
    if not has_any_version:
        with conn:
            conn.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (CURRENT_SCHEMA_VERSION,),
            )
    _run_migrations(conn)
    conn.executescript(SCHEMA_INDEXES)
    with conn:
        _seed_default_grade_scale(conn)
    log(f"Schema initialized (version {CURRENT_SCHEMA_VERSION})", "database")


def _run_migrations(conn: sqlite3.Connection) -> None:
    """Apply pending schema migrations in order. No-op if already up to date."""
    current = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    if current is None or current >= CURRENT_SCHEMA_VERSION:
        return
    if current < 2:
        _migrate_v1_to_v2(conn)
    if current < 3:
        _migrate_v2_to_v3(conn)
    if current < 4:
        _migrate_v3_to_v4(conn)
    if current < 5:
        _migrate_v4_to_v5(conn)
    if current < 6:
        _migrate_v5_to_v6(conn)
    if current < 7:
        _migrate_v6_to_v7(conn)
    if current < 8:
        _migrate_v7_to_v8(conn)
    if current < 9:
        _migrate_v8_to_v9(conn)
    if current < 10:
        _migrate_v9_to_v10(conn)
    if current < 11:
        _migrate_v10_to_v11(conn)
    if current < 12:
        _migrate_v11_to_v12(conn)
    if current < 13:
        _migrate_v12_to_v13(conn)
    if current < 14:
        _migrate_v13_to_v14(conn)
    if current < 15:
        _migrate_v14_to_v15(conn)
    if current < 16:
        _migrate_v15_to_v16(conn)
    if current < 17:
        _migrate_v16_to_v17(conn)
    if current < 18:
        _migrate_v17_to_v18(conn)
    if current < 19:
        _migrate_v18_to_v19(conn)
    if current < 20:
        _migrate_v19_to_v20(conn)
    if current < 21:
        _migrate_v20_to_v21(conn)
    if current < 22:
        _migrate_v21_to_v22(conn)


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """Split the `weighted_categories` enum into `weighted_equal` + `weighted_points`.

    SQLite cannot ALTER a CHECK constraint in place, so the standard recipe is
    to rebuild the table. Foreign-key enforcement is disabled for the duration
    because dropping the original `classes` table would otherwise trip
    references from `assignments`/`categories`.

    Existing rows with the old `weighted_categories` value are mapped to
    `weighted_equal` (the more common syllabus model and a safe default).
    """
    log("Migrating schema v1 → v2: split weighted_categories enum", "database")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE classes_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    code TEXT NOT NULL,
                    name TEXT NOT NULL,
                    semester TEXT,
                    credits INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed', 'withdrawn', 'dropped')),
                    final_grade TEXT,
                    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_equal', 'weighted_points')),
                    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                    notes TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO classes_v2
                    (id, school_id, code, name, semester, credits, status,
                     final_grade, grading_mode, replaced_by_class_id, notes)
                SELECT id, school_id, code, name, semester, credits, status,
                       final_grade,
                       CASE grading_mode
                           WHEN 'weighted_categories' THEN 'weighted_equal'
                           ELSE grading_mode
                       END,
                       replaced_by_class_id, notes
                FROM classes
                """
            )
            conn.execute("DROP TABLE classes")
            conn.execute("ALTER TABLE classes_v2 RENAME TO classes")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_classes_school_id ON classes(school_id)"
            )
            conn.execute("INSERT INTO schema_version (version) VALUES (2)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v2 migration complete", "database")


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """Add nullable `instructor` column on classes. Additive — no rebuild."""
    log("Migrating schema v2 → v3: add instructor column on classes", "database")
    with conn:
        conn.execute("ALTER TABLE classes ADD COLUMN instructor TEXT")
        conn.execute("INSERT INTO schema_version (version) VALUES (3)")
    log("Schema v3 migration complete", "database")


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Add the `tasks` table. Additive — new table, no existing-table changes.

    Tasks are ungraded reminders with due dates. `class_id` is nullable so
    they can be standalone (e.g., FAFSA submission) or class-tied. Per ADR-023.

    `IF NOT EXISTS` everywhere because `initialize()` runs `executescript(SCHEMA)`
    BEFORE this migration, and the SCHEMA constant already includes the new
    table + indexes for fresh-install convenience. The migration's job in that
    case reduces to recording the version bump.
    """
    log("Migrating schema v3 → v4: add tasks table", "database")
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Not Started', 'Started', 'In-Progress', 'Finalizing', 'Finished')),
                due_date TEXT NOT NULL,
                notes TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_class_id ON tasks(class_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date)")
        conn.execute("INSERT INTO schema_version (version) VALUES (4)")
    log("Schema v4 migration complete", "database")


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    """Make `education_history.start_date` nullable.

    Per Eric: for completed degrees only the end date matters; for in-progress
    degrees the start date is nice-to-have but not required. SQLite can't
    ALTER a NOT NULL constraint in place — uses the standard table-rebuild
    recipe. No FK toggle needed because no other table references
    `education_history`.
    """
    log("Migrating schema v4 → v5: education_history.start_date becomes nullable", "database")
    with conn:
        conn.execute(
            """
            CREATE TABLE education_history_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                degree_title TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed'))
            )
            """
        )
        conn.execute(
            """
            INSERT INTO education_history_v2
                (id, school_id, degree_title, start_date, end_date, status)
            SELECT id, school_id, degree_title, start_date, end_date, status
            FROM education_history
            """
        )
        conn.execute("DROP TABLE education_history")
        conn.execute("ALTER TABLE education_history_v2 RENAME TO education_history")
        conn.execute("INSERT INTO schema_version (version) VALUES (5)")
    log("Schema v5 migration complete", "database")


_STATUS_REMAP_V6 = {
    "Not Started": "Not Started",
    "Started": "In Progress",
    "In-Progress": "In Progress",
    "Finalizing": "Drafted",
    "Finished": "Done",
}


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    """Rename assignment + task status enum values.

    Old: Not Started → Started → In-Progress → Finalizing → Finished
    New: Not Started → In Progress → Drafted → Submitted → Done

    Mapping (per ADR-025, supersedes the old enum referenced in ADR-003 / ADR-023):
      Started        → In Progress    (collapsed; "Started" and "In-Progress" were
                                       redundant, both meant work has begun)
      In-Progress    → In Progress    (rename, drops the hyphen)
      Finalizing     → Drafted        (closest semantic — "almost done, polish phase".
                                       Eric's stated use: "done writing, not yet
                                       submitted." There is no clean drop-in.)
      Finished       → Done           (renamed for consistency with the rest of
                                       the model where "completed" / "done" is the
                                       terminal state vs. the older "Finished".)

    SQLite cannot ALTER a CHECK constraint in place — uses the standard
    table-rebuild recipe. FK enforcement is toggled off because rebuilding
    `assignments` would otherwise trip its inbound references.
    """
    log("Migrating schema v5 → v6: rename status enum (assignments + tasks)", "database")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            # --- assignments rebuild --------------------------------------
            conn.execute(
                """
                CREATE TABLE assignments_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
                    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Drafted', 'Submitted', 'Done')),
                    due_date TEXT NOT NULL,
                    points_earned REAL,
                    points_possible REAL NOT NULL,
                    notes TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO assignments_v2
                    (id, class_id, category_id, name, status, due_date,
                     points_earned, points_possible, notes)
                SELECT id, class_id, category_id, name,
                       CASE status
                           WHEN 'Started'     THEN 'In Progress'
                           WHEN 'In-Progress' THEN 'In Progress'
                           WHEN 'Finalizing'  THEN 'Drafted'
                           WHEN 'Finished'    THEN 'Done'
                           ELSE status
                       END,
                       due_date, points_earned, points_possible, notes
                FROM assignments
                """
            )
            conn.execute("DROP TABLE assignments")
            conn.execute("ALTER TABLE assignments_v2 RENAME TO assignments")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assignments_class_id ON assignments(class_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_assignments_due_date ON assignments(due_date)")

            # --- tasks rebuild --------------------------------------------
            conn.execute(
                """
                CREATE TABLE tasks_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Drafted', 'Submitted', 'Done')),
                    due_date TEXT NOT NULL,
                    notes TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO tasks_v2 (id, class_id, name, status, due_date, notes)
                SELECT id, class_id, name,
                       CASE status
                           WHEN 'Started'     THEN 'In Progress'
                           WHEN 'In-Progress' THEN 'In Progress'
                           WHEN 'Finalizing'  THEN 'Drafted'
                           WHEN 'Finished'    THEN 'Done'
                           ELSE status
                       END,
                       due_date, notes
                FROM tasks
                """
            )
            conn.execute("DROP TABLE tasks")
            conn.execute("ALTER TABLE tasks_v2 RENAME TO tasks")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_class_id ON tasks(class_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date)")

            conn.execute("INSERT INTO schema_version (version) VALUES (6)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v6 migration complete", "database")


_TASK_STATUS_REMAP_V7 = {
    "Not Started": "Not Started",
    "In Progress": "In Progress",
    "Drafted": "In Progress",
    "Submitted": "Done",
    "Done": "Done",
}


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    """Tighten the `tasks` status enum to `Not Started | In Progress | Done`.

    Per ADR-028 (supersedes the "tasks share the assignment status enum"
    decision in ADR-023): tasks are todo-shaped, not assignment-shaped, so
    the assignment-vocabulary states `Drafted` (proofread / parking) and
    `Submitted` (handed in, awaiting acceptance) don't fit a task's
    lifecycle. The narrower 3-state enum matches how a task actually moves.

    Mapping for any legacy rows:
      Drafted    → In Progress  (still working on it; you parked the work
                                 mid-todo, it's not "done" yet)
      Submitted  → Done         (handed off / completed from your side; for
                                 a task, that's effectively terminal)
      Not Started, In Progress, Done — unchanged.

    Only the `tasks` table is touched. `assignments` keeps its full 5-state
    enum. SQLite cannot ALTER a CHECK in place — standard table-rebuild.
    No FK toggle required: nothing references `tasks`.
    """
    log("Migrating schema v6 → v7: tighten tasks status enum to 3 states", "database")
    with conn:
        conn.execute(
            """
            CREATE TABLE tasks_v2 (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Done')),
                due_date TEXT NOT NULL,
                notes TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO tasks_v2 (id, class_id, name, status, due_date, notes)
            SELECT id, class_id, name,
                   CASE status
                       WHEN 'Drafted'   THEN 'In Progress'
                       WHEN 'Submitted' THEN 'Done'
                       ELSE status
                   END,
                   due_date, notes
            FROM tasks
            """
        )
        conn.execute("DROP TABLE tasks")
        conn.execute("ALTER TABLE tasks_v2 RENAME TO tasks")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_class_id ON tasks(class_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date)")
        conn.execute("INSERT INTO schema_version (version) VALUES (7)")
    log("Schema v7 migration complete", "database")


def _migrate_v7_to_v8(conn: sqlite3.Connection) -> None:
    """Add `is_bonus` flag on `assignments`.

    Per ADR-029: bonus (extra-credit) assignments add to the numerator of the
    running grade without adding to the denominator. The flag is stored
    universally (so a class can be flipped between modes without losing the
    flag) but only `raw_points` and `weighted_points` actually use it for
    grade math in this commit. `weighted_equal` bonus handling is deferred
    until we have an LMS reference to anchor the math against — see ADR-029.

    Additive — uses ALTER TABLE ADD COLUMN with a default of 0. SQLite
    allows this when the default is a literal, so no table-rebuild is needed.
    Existing rows get is_bonus=0, which is the correct semantics: any
    assignment that pre-existed this migration was assumed non-bonus, which
    matches how the running grade was calculated for it.
    """
    log("Migrating schema v7 → v8: add is_bonus column on assignments", "database")
    with conn:
        conn.execute(
            "ALTER TABLE assignments ADD COLUMN is_bonus INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (8)")
    log("Schema v8 migration complete", "database")


def _migrate_v8_to_v9(conn: sqlite3.Connection) -> None:
    """Add `subjects` and `course_catalog` tables for the course planner.

    Per ADR-030: the course planner needs a per-school catalog of available
    courses (independent from `classes`, which represents enrollments). The
    catalog is the source of truth for what a school *offers*; classes are
    what the user has actually taken or is taking. The two will be linked
    by a FK on classes in a later commit.

    Both tables additive — `IF NOT EXISTS` everywhere so this is a no-op on
    a fresh DB where `executescript(SCHEMA)` already created them.

    `subjects` is per-school (FK + UNIQUE on (school_id, code)). `course_catalog`
    references `subjects` for the subject prefix and stores credits as a
    `(min, max)` range with `min == max` meaning fixed-credit. Prereqs and
    coreqs each have an `_json` (structured) and `_text` (free-text fallback)
    column with a CHECK enforcing they're mutually exclusive — see ADR-030
    for the JSON format and the rationale for course-id references.
    """
    log("Migrating schema v8 → v9: add subjects + course_catalog tables", "database")
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subjects (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                UNIQUE (school_id, code)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS course_catalog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                course_number TEXT NOT NULL,
                name TEXT NOT NULL,
                credits_min INTEGER NOT NULL,
                credits_max INTEGER NOT NULL,
                description TEXT,
                prereqs_json TEXT,
                prereqs_text TEXT,
                coreqs_json TEXT,
                coreqs_text TEXT,
                UNIQUE (school_id, subject_id, course_number),
                CHECK (credits_min <= credits_max),
                CHECK (credits_min >= 0),
                CHECK (prereqs_json IS NULL OR prereqs_text IS NULL),
                CHECK (coreqs_json IS NULL OR coreqs_text IS NULL)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_subjects_school_id ON subjects(school_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_course_catalog_school_id ON course_catalog(school_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_course_catalog_subject_id ON course_catalog(subject_id)")
        conn.execute("INSERT INTO schema_version (version) VALUES (9)")
    log("Schema v9 migration complete", "database")


def _migrate_v9_to_v10(conn: sqlite3.Connection) -> None:
    """Add `programs`, `requirement_groups`, `requirement_options` tables.

    Per ADR-031: programs are reusable requirement bundles (a GenEd goal,
    a major, a minor, etc.). Each program has any number of requirement
    groups; each group has a rule_kind ('all', 'choose_n_courses', or
    'choose_n_credits') plus options that point at courses in the catalog.

    All three tables additive — `IF NOT EXISTS` everywhere so this is a
    no-op on a fresh DB where `executescript(SCHEMA)` already created them.
    `requirement_options.course_id` cascades-delete with the catalog row;
    if a course is removed, options referencing it disappear too. The
    program/group itself stays — its other options can still satisfy the
    requirement, and the user can edit to add a replacement option.
    """
    log("Migrating schema v9 → v10: add programs + requirement_groups + requirement_options", "database")
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS programs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                description TEXT,
                total_credits INTEGER,
                UNIQUE (school_id, name)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS requirement_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
                name TEXT,
                display_order INTEGER NOT NULL DEFAULT 0,
                rule_kind TEXT NOT NULL CHECK (rule_kind IN ('all', 'choose_n_courses', 'choose_n_credits')),
                rule_n INTEGER,
                CHECK ((rule_kind = 'all' AND rule_n IS NULL) OR
                       (rule_kind != 'all' AND rule_n IS NOT NULL AND rule_n > 0))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS requirement_options (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL REFERENCES requirement_groups(id) ON DELETE CASCADE,
                course_id INTEGER NOT NULL REFERENCES course_catalog(id) ON DELETE CASCADE,
                notes TEXT,
                UNIQUE (group_id, course_id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_programs_school_id ON programs(school_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_requirement_groups_program_id ON requirement_groups(program_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_requirement_options_group_id ON requirement_options(group_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_requirement_options_course_id ON requirement_options(course_id)")
        conn.execute("INSERT INTO schema_version (version) VALUES (10)")
    log("Schema v10 migration complete", "database")


def _migrate_v10_to_v11(conn: sqlite3.Connection) -> None:
    """Restructure `classes` to link to `course_catalog`; drop `classes.code`.

    Per ADR-034: every class is now linked to a catalog course via
    `catalog_course_id`. The free-text `code` column is dropped — display
    queries JOIN through `course_catalog` + `subjects` to reconstruct the
    subject + course_number pair.

    Migration steps:
      1. Add `catalog_course_id` column to existing `classes` (NULL default).
      2. For each existing class: parse `code` → (subject_code, course_number).
         If parse succeeds, look up `(school_id, subject_code, course_number)`
         in `course_catalog`. If found, link. If not found, auto-create a
         catalog stub (subject auto-created if missing) using the class's
         `name` + `credits`. Description / prereqs / coreqs left NULL — user
         fleshes them out via Edit Course later.
         If parse fails, leave `catalog_course_id = NULL`. User reconciles via
         the new Reconcile flow under My Classes.
      3. Rebuild `classes` without the `code` column. Standard table-rebuild
         recipe with FK enforcement off (inbound refs from categories /
         assignments / tasks plus self-ref via replaced_by_class_id).

    Stubs created here have `credits_min == credits_max == classes.credits`,
    matching the enrollment record. If the user later edits the catalog
    course's credits range, that's fine — `classes.credits` stores the
    enrollment-specific choice.
    """
    log("Migrating schema v10 → v11: link classes to catalog + drop classes.code", "database")
    conn.row_factory = sqlite3.Row

    # Step 1: Add the column. Additive ALTER works in place.
    with conn:
        conn.execute(
            "ALTER TABLE classes ADD COLUMN catalog_course_id INTEGER "
            "REFERENCES course_catalog(id) ON DELETE SET NULL"
        )

    # Step 2: For each existing class, parse + resolve + auto-stub.
    rows = conn.execute(
        "SELECT id, school_id, code, name, credits FROM classes"
    ).fetchall()
    n_linked = 0
    n_stub_created = 0
    n_unparsed = 0
    for r in rows:
        parsed = _parse_class_code(r["code"])
        if parsed is None:
            log(
                f"  v11 migration: class id={r['id']} code={r['code']!r} "
                "— couldn't parse subject+number; leaving catalog_course_id NULL "
                "(user reconciles via My Classes > Reconcile).",
                "debug",
            )
            n_unparsed += 1
            continue
        subject_code, course_number = parsed
        # Find or create subject.
        subj_row = conn.execute(
            "SELECT id FROM subjects WHERE school_id = ? AND code = ?",
            (r["school_id"], subject_code),
        ).fetchone()
        if subj_row is None:
            with conn:
                cur = conn.execute(
                    "INSERT INTO subjects (school_id, code, name) VALUES (?, ?, ?)",
                    (r["school_id"], subject_code, subject_code),
                )
            subject_id = cur.lastrowid
            log(
                f"  v11 migration: auto-created subject {subject_code!r} "
                f"(school_id={r['school_id']}; user can rename via Manage Subjects).",
                "debug",
            )
        else:
            subject_id = subj_row["id"]
        # Find or create catalog course.
        cat_row = conn.execute(
            """
            SELECT id FROM course_catalog
            WHERE school_id = ? AND subject_id = ? AND course_number = ?
            """,
            (r["school_id"], subject_id, course_number),
        ).fetchone()
        if cat_row is None:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO course_catalog
                        (school_id, subject_id, course_number, name,
                         credits_min, credits_max)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["school_id"],
                        subject_id,
                        course_number,
                        r["name"],
                        r["credits"],
                        r["credits"],
                    ),
                )
            catalog_course_id = cur.lastrowid
            n_stub_created += 1
        else:
            catalog_course_id = cat_row["id"]
            n_linked += 1
        with conn:
            conn.execute(
                "UPDATE classes SET catalog_course_id = ? WHERE id = ?",
                (catalog_course_id, r["id"]),
            )
    log(
        f"  v11 migration: {n_linked} class(es) linked to existing catalog rows, "
        f"{n_stub_created} stub(s) auto-created, {n_unparsed} unparsed (need reconcile).",
        "database",
    )

    # Step 3: Rebuild `classes` without `code`. FK off because inbound refs
    # (categories.class_id, assignments.class_id, tasks.class_id) and the
    # self-ref (replaced_by_class_id) would block the DROP TABLE.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE classes_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    catalog_course_id INTEGER REFERENCES course_catalog(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    semester TEXT,
                    credits INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed', 'withdrawn', 'dropped')),
                    final_grade TEXT,
                    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_equal', 'weighted_points')),
                    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                    notes TEXT,
                    instructor TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO classes_v2
                    (id, school_id, catalog_course_id, name, semester, credits,
                     status, final_grade, grading_mode, replaced_by_class_id,
                     notes, instructor)
                SELECT id, school_id, catalog_course_id, name, semester, credits,
                       status, final_grade, grading_mode, replaced_by_class_id,
                       notes, instructor
                FROM classes
                """
            )
            conn.execute("DROP TABLE classes")
            conn.execute("ALTER TABLE classes_v2 RENAME TO classes")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_classes_school_id ON classes(school_id)"
            )
            conn.execute("INSERT INTO schema_version (version) VALUES (11)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v11 migration complete", "database")


def _migrate_v11_to_v12(conn: sqlite3.Connection) -> None:
    """Restructure `classes.semester` into `(semester_year, semester_season)`.

    Per ADR-035: drop the free-text `semester` column; add `semester_year`
    (INTEGER NULL) + `semester_season` (TEXT NULL with CHECK enum). Existing
    free-text values are parsed via `_parse_semester` — successes populate
    both new columns, failures (and pre-existing NULLs) leave both NULL. The
    user reconciles unparsed rows manually via Edit Class.

    Standard table-rebuild recipe with FK enforcement off (inbound refs from
    categories / assignments / tasks plus the self-ref via
    `replaced_by_class_id`).
    """
    log("Migrating schema v11 → v12: restructure semester into (year, season)", "database")
    conn.row_factory = sqlite3.Row

    # Step 1: Read existing rows + parse semesters before the rebuild so we
    # can carry the parsed values across.
    rows = conn.execute("SELECT id, semester FROM classes").fetchall()
    parsed: dict[int, tuple[int | None, str | None]] = {}
    n_parsed = 0
    n_null = 0
    n_unparsed = 0
    for r in rows:
        sem = r["semester"]
        if sem is None or not sem.strip():
            parsed[r["id"]] = (None, None)
            n_null += 1
            continue
        result = _parse_semester(sem)
        if result is None:
            log(
                f"  v12 migration: class id={r['id']} semester={sem!r} "
                "— couldn't parse year + season; leaving both NULL "
                "(user reconciles via Edit Class).",
                "debug",
            )
            parsed[r["id"]] = (None, None)
            n_unparsed += 1
        else:
            parsed[r["id"]] = result
            n_parsed += 1
    log(
        f"  v12 migration: {n_parsed} semester(s) parsed, {n_null} NULL, "
        f"{n_unparsed} unparsed (need manual reconcile via Edit Class).",
        "database",
    )

    # Step 2: Rebuild `classes` with the new columns. FK off because inbound
    # refs (categories.class_id, assignments.class_id, tasks.class_id) and
    # the self-ref (replaced_by_class_id) would block the DROP TABLE.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE classes_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    catalog_course_id INTEGER REFERENCES course_catalog(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    semester_year INTEGER,
                    semester_season TEXT CHECK (semester_season IN ('Spring', 'Summer', 'Fall', 'Winter')),
                    credits INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed', 'withdrawn', 'dropped')),
                    final_grade TEXT,
                    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_equal', 'weighted_points')),
                    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                    notes TEXT,
                    instructor TEXT
                )
                """
            )
            # Copy non-semester columns from old table; populate the new
            # semester columns from the parsed map row-by-row.
            conn.execute(
                """
                INSERT INTO classes_v2
                    (id, school_id, catalog_course_id, name, credits,
                     status, final_grade, grading_mode, replaced_by_class_id,
                     notes, instructor)
                SELECT id, school_id, catalog_course_id, name, credits,
                       status, final_grade, grading_mode, replaced_by_class_id,
                       notes, instructor
                FROM classes
                """
            )
            for class_id, (year, season) in parsed.items():
                if year is None and season is None:
                    continue
                conn.execute(
                    "UPDATE classes_v2 SET semester_year = ?, semester_season = ? "
                    "WHERE id = ?",
                    (year, season, class_id),
                )
            conn.execute("DROP TABLE classes")
            conn.execute("ALTER TABLE classes_v2 RENAME TO classes")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_classes_school_id ON classes(school_id)"
            )
            conn.execute("INSERT INTO schema_version (version) VALUES (12)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v12 migration complete", "database")


def _migrate_v12_to_v13(conn: sqlite3.Connection) -> None:
    """Extend the `classes.status` enum with `planned` + `registered`.

    Per ADR-036: two new statuses for future-semester classes. `planned`
    means "I intend to take this in semester X" — useful for course
    planning. `registered` means "I've signed up for this in semester X
    but it hasn't started yet" — useful for visibility on what's
    immediately upcoming. Together they enable prereq audits across
    future-semester plans (ADR-039).

    Schema changes:
      - status CHECK extends to include 'planned' and 'registered'.
      - New table-level CHECK requires `(semester_year, semester_season)`
        to both be NOT NULL when status is 'planned' or 'registered' —
        future-semester classes are meaningless without a semester.

    Standard table-rebuild recipe with FK enforcement off (inbound refs
    from categories / assignments / tasks plus the self-ref via
    `replaced_by_class_id` would block DROP TABLE).

    Existing rows are unaffected — every pre-v13 class has status in
    `('in_progress', 'completed', 'withdrawn', 'dropped')`, all of which
    remain valid; the new semester-NOT-NULL CHECK doesn't fire on those
    rows because it's gated on the new statuses.
    """
    log("Migrating schema v12 → v13: extend classes.status with planned + registered", "database")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE classes_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    catalog_course_id INTEGER REFERENCES course_catalog(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    semester_year INTEGER,
                    semester_season TEXT CHECK (semester_season IN ('Spring', 'Summer', 'Fall', 'Winter')),
                    credits INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('planned', 'registered', 'in_progress', 'completed', 'withdrawn', 'dropped')),
                    final_grade TEXT,
                    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_equal', 'weighted_points')),
                    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                    notes TEXT,
                    instructor TEXT,
                    CHECK (
                        status NOT IN ('planned', 'registered')
                        OR (semester_year IS NOT NULL AND semester_season IS NOT NULL)
                    )
                )
                """
            )
            conn.execute(
                """
                INSERT INTO classes_v2
                    (id, school_id, catalog_course_id, name, semester_year,
                     semester_season, credits, status, final_grade, grading_mode,
                     replaced_by_class_id, notes, instructor)
                SELECT id, school_id, catalog_course_id, name, semester_year,
                       semester_season, credits, status, final_grade, grading_mode,
                       replaced_by_class_id, notes, instructor
                FROM classes
                """
            )
            conn.execute("DROP TABLE classes")
            conn.execute("ALTER TABLE classes_v2 RENAME TO classes")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_classes_school_id ON classes(school_id)"
            )
            conn.execute("INSERT INTO schema_version (version) VALUES (13)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v13 migration complete", "database")


def _migrate_v13_to_v14(conn: sqlite3.Connection) -> None:
    """Add `passing_grade` column to `schools` for prereq-audit threshold.

    Per ADR-039: each school can specify a per-school minimum passing
    grade (a letter from its grade scale) used by the prereq audit when
    deciding whether a completed class actually satisfied a prereq. NULL
    means "any letter passes" — the conservative default for unconfigured
    schools or schools where the user doesn't care.

    Additive ALTER — no table rebuild. Existing rows get NULL.
    """
    log("Migrating schema v13 → v14: add schools.passing_grade column", "database")
    with conn:
        conn.execute("ALTER TABLE schools ADD COLUMN passing_grade TEXT")
        conn.execute("INSERT INTO schema_version (version) VALUES (14)")
    log("Schema v14 migration complete", "database")


def _migrate_v14_to_v15(conn: sqlite3.Connection) -> None:
    """Add `replace_lowest_*` columns + table-level CHECK to `classes`.

    Per ADR-041: optional "replace lowest" overlay rule. A class can have a
    single source assignment whose score replaces the lowest score in
    either a target category (weighted modes) or a specific target
    assignment (raw_points), conditionally — the rule is one-way (helps
    grade, never hurts).

    Schema changes:
      - Three nullable columns: `replace_lowest_source_assignment_id`,
        `replace_lowest_target_category_id`,
        `replace_lowest_target_assignment_id`. FKs with ON DELETE SET NULL
        so deleting an assignment or category referenced by the rule
        clears the rule rather than orphaning it.
      - New table-level CHECK ensures shape: either no rule (all three
        NULL) or source set + exactly one target type set.

    Table-rebuild recipe needed since SQLite can't add a CHECK constraint
    via ALTER. FK enforcement off so the inbound refs don't block the DROP.
    """
    log("Migrating schema v14 → v15: add classes.replace_lowest_* columns", "database")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE classes_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    catalog_course_id INTEGER REFERENCES course_catalog(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    semester_year INTEGER,
                    semester_season TEXT CHECK (semester_season IN ('Spring', 'Summer', 'Fall', 'Winter')),
                    credits INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('planned', 'registered', 'in_progress', 'completed', 'withdrawn', 'dropped')),
                    final_grade TEXT,
                    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_equal', 'weighted_points')),
                    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                    notes TEXT,
                    instructor TEXT,
                    replace_lowest_source_assignment_id INTEGER REFERENCES assignments(id) ON DELETE SET NULL,
                    replace_lowest_target_category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                    replace_lowest_target_assignment_id INTEGER REFERENCES assignments(id) ON DELETE SET NULL,
                    CHECK (
                        status NOT IN ('planned', 'registered')
                        OR (semester_year IS NOT NULL AND semester_season IS NOT NULL)
                    )
                    -- Per ADR-041: rule-shape CHECK omitted (see SCHEMA constant).
                )
                """
            )
            conn.execute(
                """
                INSERT INTO classes_v2
                    (id, school_id, catalog_course_id, name, semester_year,
                     semester_season, credits, status, final_grade, grading_mode,
                     replaced_by_class_id, notes, instructor)
                SELECT id, school_id, catalog_course_id, name, semester_year,
                       semester_season, credits, status, final_grade, grading_mode,
                       replaced_by_class_id, notes, instructor
                FROM classes
                """
            )
            conn.execute("DROP TABLE classes")
            conn.execute("ALTER TABLE classes_v2 RENAME TO classes")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_classes_school_id ON classes(school_id)"
            )
            # Triggers that keep the replace-lowest rule's shape consistent
            # when FK SET NULL fires from an assignment / category delete.
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_replace_lowest_clear_on_source_null
                AFTER UPDATE OF replace_lowest_source_assignment_id ON classes
                WHEN NEW.replace_lowest_source_assignment_id IS NULL
                  AND (NEW.replace_lowest_target_category_id IS NOT NULL
                       OR NEW.replace_lowest_target_assignment_id IS NOT NULL)
                BEGIN
                    UPDATE classes
                    SET replace_lowest_target_category_id = NULL,
                        replace_lowest_target_assignment_id = NULL
                    WHERE id = NEW.id;
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_replace_lowest_clear_on_target_cat_null
                AFTER UPDATE OF replace_lowest_target_category_id ON classes
                WHEN NEW.replace_lowest_target_category_id IS NULL
                  AND NEW.replace_lowest_target_assignment_id IS NULL
                  AND NEW.replace_lowest_source_assignment_id IS NOT NULL
                BEGIN
                    UPDATE classes
                    SET replace_lowest_source_assignment_id = NULL
                    WHERE id = NEW.id;
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_replace_lowest_clear_on_target_asn_null
                AFTER UPDATE OF replace_lowest_target_assignment_id ON classes
                WHEN NEW.replace_lowest_target_assignment_id IS NULL
                  AND NEW.replace_lowest_target_category_id IS NULL
                  AND NEW.replace_lowest_source_assignment_id IS NOT NULL
                BEGIN
                    UPDATE classes
                    SET replace_lowest_source_assignment_id = NULL
                    WHERE id = NEW.id;
                END;
                """
            )
            conn.execute("INSERT INTO schema_version (version) VALUES (15)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v15 migration complete", "database")


def _migrate_v16_to_v17(conn: sqlite3.Connection) -> None:
    """Make `grade_scale_entries.gpa_points` nullable + seed non-GPA codes
    (per ADR-043).

    NULL gpa_points = "this letter exists in the scale but doesn't
    contribute to GPA" — covers transcript codes like `CR` (credit by
    exam), `P` (pass), `I` (incomplete), `W` (withdrawn), `AU` (audit),
    `NC` (no credit). Stored letters are accepted as `final_grade` so
    classes can be entered with these codes; the GPA query already
    excludes NULL gpa_points rows correctly.

    Two-phase migration:
      1. Table-rebuild `grade_scale_entries` to drop the NOT NULL on
         `gpa_points`. SQLite can't ALTER a column's nullability in place.
      2. INSERT OR IGNORE the 6 non-GPA codes into every existing scale
         (default + any user-created scales). This way every school
         immediately gains the codes without per-school setup.
    """
    log("Migrating schema v16 → v17: gpa_points nullable + seed non-GPA codes", "database")
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE grade_scale_entries_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scale_id INTEGER NOT NULL REFERENCES grade_scales(id) ON DELETE CASCADE,
                    letter TEXT NOT NULL,
                    gpa_points REAL,
                    UNIQUE (scale_id, letter)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO grade_scale_entries_v2 (id, scale_id, letter, gpa_points)
                SELECT id, scale_id, letter, gpa_points FROM grade_scale_entries
                """
            )
            conn.execute("DROP TABLE grade_scale_entries")
            conn.execute(
                "ALTER TABLE grade_scale_entries_v2 RENAME TO grade_scale_entries"
            )
            # Seed non-GPA codes into every existing scale.
            scale_ids = [
                r["id"]
                for r in conn.execute("SELECT id FROM grade_scales").fetchall()
            ]
            for scale_id in scale_ids:
                for letter in _NON_GPA_CODES:
                    conn.execute(
                        "INSERT OR IGNORE INTO grade_scale_entries "
                        "(scale_id, letter, gpa_points) VALUES (?, ?, NULL)",
                        (scale_id, letter),
                    )
            conn.execute("INSERT INTO schema_version (version) VALUES (17)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v17 migration complete", "database")


def _migrate_v15_to_v16(conn: sqlite3.Connection) -> None:
    """Add `classes.transferred_to_school_id` column (per ADR-042).

    A class with `transferred_to_school_id = X` was earned at its
    `school_id` (origin) but accepted by school X as transfer credit.
    The class contributes to:
      - origin school's institutional GPA  (filter: school_id = origin)
      - origin school's career GPA          (same filter)
      - X's career GPA                      (filter: school_id = X
                                             OR transferred_to_school_id = X)
      - cumulative GPA                       (every completed class once)
    NULL = not transferred anywhere (the default for every existing row).

    Additive ALTER — no table rebuild. SQLite supports ALTER TABLE ADD
    COLUMN with a FK + ON DELETE clause as of 3.6+.
    """
    log("Migrating schema v15 → v16: add classes.transferred_to_school_id", "database")
    with conn:
        conn.execute(
            "ALTER TABLE classes "
            "ADD COLUMN transferred_to_school_id INTEGER "
            "REFERENCES schools(id) ON DELETE SET NULL"
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (16)")
    log("Schema v16 migration complete", "database")


def _migrate_v17_to_v18(conn: sqlite3.Connection) -> None:
    """Add `schools.archived_at` column (per ADR-044).

    A school with `archived_at IS NOT NULL` is treated as historical:
    omitted from "creating new associations" pickers (Add Class /
    Add Degree / Edit Info → Change current school), and rendered with
    an `[archived]` marker on every other listing site. The user toggles
    via My Info → My Schools → Archive School / Unarchive School.

    Additive ALTER — no table rebuild. Existing rows default to NULL
    (active). Storing the timestamp instead of a boolean lets the UI
    show "archived YYYY-MM-DD" with no extra plumbing.
    """
    log("Migrating schema v17 → v18: add schools.archived_at column", "database")
    # Guard against the column already existing — happens in test fixtures
    # that build a minimal pre-v18 DB without `schools` and rely on
    # initialize()'s SCHEMA pass to create the table at the current shape
    # before migrations run.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(schools)").fetchall()}
    with conn:
        if "archived_at" not in cols:
            conn.execute("ALTER TABLE schools ADD COLUMN archived_at TEXT")
        conn.execute("INSERT INTO schema_version (version) VALUES (18)")
    log("Schema v18 migration complete", "database")


def _migrate_v18_to_v19(conn: sqlite3.Connection) -> None:
    """Add `student_programs` junction table (per ADR-045).

    Student-level association between the student and the programs they
    are pursuing. UNIQUE on `program_id` alone (assigning the same
    program twice with different roles is meaningless even if the user
    tries). `student_id` always 1, mirroring the existing single-row
    CHECK on `student_info`. Populates the data the new Audit Program /
    What-If Program flows render against.

    Additive — new table only, no other schema changes. The SCHEMA
    string already includes the table, so on a fresh DB this migration
    is a no-op for table creation and only records the version bump.
    """
    log("Migrating schema v18 → v19: add student_programs table", "database")
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS student_programs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                student_id INTEGER NOT NULL DEFAULT 1 CHECK (student_id = 1)
                    REFERENCES student_info(id) ON DELETE CASCADE,
                program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK (role IN ('major', 'minor', 'gened', 'certificate', 'other')),
                UNIQUE (program_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_student_programs_program_id ON student_programs(program_id)"
        )
        conn.execute("INSERT INTO schema_version (version) VALUES (19)")
    log("Schema v19 migration complete", "database")


def _migrate_v19_to_v20(conn: sqlite3.Connection) -> None:
    """Per ADR-048: redesign program schema for type-at-program-level + cross-
    program sharing rules + specializations.

    Changes:
      - `programs` gains `type` (CHECK enum: major / minor / gen_ed /
        certification / specialization / other), `parent_program_id`
        (FK to programs, ON DELETE RESTRICT, required iff type = 'specialization'),
        and `requires_specialization` (INTEGER, default 0).
      - `requirement_groups` gains `shareable` (INTEGER, default 0).
      - `student_programs` loses `role` (type now lives on the program).

    `type` defaults to 'major' purely for test/dev ergonomics — production
    authoring (add_program_flow, post-ADR-048) always supplies the value
    explicitly. The default lets test inserts that don't care about type
    keep working without a forced rewrite.

    Per the ADR's "data wipe" decision: existing programs / requirement_groups /
    requirement_options / student_programs rows are DELETED before the
    rebuild. The 6 programs Eric authored pre-ADR-048 are known to need
    redesign anyway (which groups are shareable? which majors require a
    specialization? where do electives live now that 'No Specialization'
    is its own program?), so backfilling type from `student_programs.role`
    would just defer the rework. Eric re-enters programs post-migration.

    FK enforcement is toggled OFF for the rebuild because:
      - requirement_options.group_id → requirement_groups(id) is a parent ref
      - requirement_groups.program_id → programs(id) is a parent ref
      - student_programs.program_id → programs(id) is a parent ref
      - programs.parent_program_id is a self-ref (irrelevant for empty
        programs, but the rebuild pattern handles it generically)
      DROP TABLE programs would fail under FK enforcement even with empty
      child tables because SQLite's check is structural.
    """
    log(
        "Migrating schema v19 → v20: program type at program level + cross-program "
        "sharing + specializations (ADR-048; data wipe)",
        "database",
    )
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            # --- Wipe rows in FK-respecting order ---------------------------
            # student_programs first (FK → programs), then requirement_options
            # (FK → requirement_groups), then requirement_groups (FK →
            # programs), then programs.
            conn.execute("DELETE FROM student_programs")
            conn.execute("DELETE FROM requirement_options")
            conn.execute("DELETE FROM requirement_groups")
            conn.execute("DELETE FROM programs")

            # --- Rebuild `programs` ----------------------------------------
            conn.execute(
                """
                CREATE TABLE programs_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    description TEXT,
                    total_credits INTEGER,
                    type TEXT NOT NULL DEFAULT 'major'
                        CHECK (type IN ('major', 'minor', 'gen_ed', 'certification', 'specialization', 'other')),
                    parent_program_id INTEGER REFERENCES programs(id) ON DELETE RESTRICT,
                    requires_specialization INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (school_id, name),
                    CHECK ((type = 'specialization' AND parent_program_id IS NOT NULL)
                        OR (type != 'specialization' AND parent_program_id IS NULL))
                )
                """
            )
            # No INSERT — rows already wiped above.
            conn.execute("DROP TABLE programs")
            conn.execute("ALTER TABLE programs_v2 RENAME TO programs")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_programs_school_id ON programs(school_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_programs_parent_program_id "
                "ON programs(parent_program_id)"
            )

            # --- Rebuild `requirement_groups` -------------------------------
            conn.execute(
                """
                CREATE TABLE requirement_groups_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
                    name TEXT,
                    display_order INTEGER NOT NULL DEFAULT 0,
                    rule_kind TEXT NOT NULL CHECK (rule_kind IN ('all', 'choose_n_courses', 'choose_n_credits')),
                    rule_n INTEGER,
                    shareable INTEGER NOT NULL DEFAULT 0,
                    CHECK ((rule_kind = 'all' AND rule_n IS NULL) OR
                           (rule_kind != 'all' AND rule_n IS NOT NULL AND rule_n > 0))
                )
                """
            )
            conn.execute("DROP TABLE requirement_groups")
            conn.execute(
                "ALTER TABLE requirement_groups_v2 RENAME TO requirement_groups"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_requirement_groups_program_id "
                "ON requirement_groups(program_id)"
            )

            # --- Rebuild `student_programs` (drop `role`) -------------------
            conn.execute(
                """
                CREATE TABLE student_programs_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    student_id INTEGER NOT NULL DEFAULT 1 CHECK (student_id = 1)
                        REFERENCES student_info(id) ON DELETE CASCADE,
                    program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
                    UNIQUE (program_id)
                )
                """
            )
            conn.execute("DROP TABLE student_programs")
            conn.execute(
                "ALTER TABLE student_programs_v2 RENAME TO student_programs"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_student_programs_program_id "
                "ON student_programs(program_id)"
            )

            conn.execute("INSERT INTO schema_version (version) VALUES (20)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v20 migration complete", "database")


def _migrate_v20_to_v21(conn: sqlite3.Connection) -> None:
    """Per ADR-049: add `bonus_type` to `assignments` (refill | overflow).

    Adds the column plus two CHECK constraints:
      - `bonus_type IN ('refill', 'overflow') OR bonus_type IS NULL`
      - `is_bonus = 1 OR bonus_type IS NULL` (no stranded type on a non-bonus row)

    SQLite can't add a column with a CHECK in place — needs table rebuild.
    Existing `is_bonus = 1` rows are migrated to `bonus_type = 'refill'` per
    ADR-049's "the existing bug is what we're fixing" reasoning: Eric's only
    bonus row pre-migration was the CSC 260 quiz, the row that revealed this
    feature, and `refill` is the correct value for it. Existing `is_bonus = 0`
    rows get NULL.

    FK enforcement is toggled OFF for the rebuild because `assignments` has
    inbound FKs from `categories.id` (none — `categories` has no FK to
    `assignments`) — but `classes` has TWO FKs into `assignments`
    (`replace_lowest_source_assignment_id`, `replace_lowest_target_assignment_id`,
    both ON DELETE SET NULL per ADR-041). Disabling FKs lets us drop and
    recreate the table without those refs going to NULL during the rebuild.
    The post-rebuild table has the same `id` values, so no SET-NULL fires
    when FKs come back on.
    """
    log(
        "Migrating schema v20 → v21: add bonus_type column on assignments (ADR-049)",
        "database",
    )
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE assignments_v21 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
                    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('Not Started', 'In Progress', 'Drafted', 'Submitted', 'Done')),
                    due_date TEXT NOT NULL,
                    points_earned REAL,
                    points_possible REAL NOT NULL,
                    notes TEXT,
                    is_bonus INTEGER NOT NULL DEFAULT 0,
                    bonus_type TEXT,
                    CHECK (bonus_type IS NULL OR bonus_type IN ('refill', 'overflow')),
                    CHECK (is_bonus = 1 OR bonus_type IS NULL)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO assignments_v21 (
                    id, class_id, category_id, name, status, due_date,
                    points_earned, points_possible, notes, is_bonus, bonus_type
                )
                SELECT
                    id, class_id, category_id, name, status, due_date,
                    points_earned, points_possible, notes, is_bonus,
                    CASE WHEN is_bonus = 1 THEN 'refill' ELSE NULL END
                FROM assignments
                """
            )
            conn.execute("DROP TABLE assignments")
            conn.execute("ALTER TABLE assignments_v21 RENAME TO assignments")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assignments_class_id ON assignments(class_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_assignments_due_date ON assignments(due_date)"
            )

            conn.execute("INSERT INTO schema_version (version) VALUES (21)")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    log("Schema v21 migration complete", "database")


def _migrate_v21_to_v22(conn: sqlite3.Connection) -> None:
    """ADR-051: add `bonus_weight_override REAL` to assignments.

    LMS-discrepancy escape hatch for bonus rows. When the LMS shows a
    different earned weight for a bonus than the app computes (and we
    can't see the instructor's gradebook config to figure out why),
    the user can set this column to the literal percentage-points
    contribution. The math layer then uses this value directly
    instead of running the refill/overflow algorithm for that row.

    NULL = no override, use the algorithm. Non-NULL = use this value
    literally (in percentage points of the overall grade).

    Additive ALTER — no table rebuild needed. The CHECK constraint
    "must be NULL when is_bonus = 0" is enforced at the application
    layer (not schema) because adding a CHECK requires the standard
    rebuild recipe, and a NULL value is the harmless default that
    can't violate the rule anyway. The constraint matters at write
    time (add/edit flows), and those paths route through bonus-aware
    helpers that already gate on `is_bonus`.

    The idempotent PRAGMA guard catches the rare case where a fresh
    initialize ran the new SCHEMA (which already includes the column)
    before this migration fires.
    """
    log(
        "Migrating schema v21 → v22: add bonus_weight_override to assignments (ADR-051)",
        "database",
    )
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(assignments)").fetchall()]
    if "bonus_weight_override" not in cols:
        conn.execute("ALTER TABLE assignments ADD COLUMN bonus_weight_override REAL")
    with conn:
        conn.execute("INSERT INTO schema_version (version) VALUES (22)")
    log("Schema v22 migration complete", "database")


_SEASONS = ("Spring", "Summer", "Fall", "Winter")


def _parse_semester(semester: str) -> tuple[int, str] | None:
    """Parse a free-text semester string into `(year, season)`.

    Per ADR-035 § parse rules: tokenize on whitespace, accept either
    "Season Year" or "Year Season" order, season title-cased and matched
    against the enum, year as an integer. Returns None if either piece
    can't be resolved.

    Examples:
      "Fall 2024"     → (2024, "Fall")
      "fall 2024"     → (2024, "Fall")    (case-insensitive season match)
      "2024 Fall"     → (2024, "Fall")
      "Spring 2026"   → (2026, "Spring")
      "garbage"       → None
      "Fall"          → None
      "2024"          → None
    """
    parts = semester.strip().split()
    season: str | None = None
    year: int | None = None
    for p in parts:
        # Try season first (title-cased match).
        title = p.title()
        if title in _SEASONS and season is None:
            season = title
            continue
        # Then try year.
        try:
            n = int(p)
            if year is None:
                year = n
        except ValueError:
            pass
    if year is None or season is None:
        return None
    return year, season


def _parse_class_code(code: str) -> tuple[str, str] | None:
    """Parse a free-text class code into (subject_code, course_number).

    Per ADR-034 § parse rules: split on first whitespace run; uppercase the
    subject piece; keep the course_number piece verbatim. Returns None if the
    parse can't yield two non-empty tokens.

    Examples:
      "CSC 260"   → ("CSC", "260")
      "csc 260"   → ("CSC", "260")
      "CSC 260W"  → ("CSC", "260W")
      "CSC  260"  → ("CSC", "260")    (extra whitespace tolerated)
      "CSC260"    → None              (no whitespace)
      "CSC"       → None              (only one token)
      ""          → None
    """
    parts = code.strip().split()
    if len(parts) < 2:
        return None
    subject_code = parts[0].upper()
    course_number = parts[1]
    if not subject_code or not course_number:
        return None
    return subject_code, course_number


def _seed_default_grade_scale(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO grade_scales (name) VALUES (?)",
        (DEFAULT_GRADE_SCALE_NAME,),
    )
    row = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()
    scale_id = row["id"]
    for letter, points in _DEFAULT_GRADE_SCALE_ENTRIES:
        conn.execute(
            "INSERT OR IGNORE INTO grade_scale_entries (scale_id, letter, gpa_points) "
            "VALUES (?, ?, ?)",
            (scale_id, letter, points),
        )
    # Per ADR-043: also seed non-GPA codes into the default scale so a
    # fresh install has them. The migration handles existing DBs; this
    # branch is for a brand-new tracker.db.
    for letter in _NON_GPA_CODES:
        conn.execute(
            "INSERT OR IGNORE INTO grade_scale_entries (scale_id, letter, gpa_points) "
            "VALUES (?, ?, NULL)",
            (scale_id, letter),
        )

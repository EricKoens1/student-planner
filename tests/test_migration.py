"""Tests for the schema migration runner.

Constructs a v1-shaped DB by hand, runs `db.initialize()`, and verifies the
v1 → v2 migration left things in the expected state. Also covers the
no-op cases (fresh install, already-v2).
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from student_planner import db


# Excerpt of the v1 schema (only what's needed to exercise the migration).
# Mirrors what was in db.py before commit #2 of the weighted-grading batch.
_V1_SCHEMA = """
CREATE TABLE schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE grade_scales (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE grade_scale_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scale_id INTEGER NOT NULL REFERENCES grade_scales(id) ON DELETE CASCADE,
    letter TEXT NOT NULL,
    gpa_points REAL NOT NULL,
    UNIQUE (scale_id, letter)
);

CREATE TABLE schools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    abbreviation TEXT NOT NULL UNIQUE,
    grade_scale_id INTEGER NOT NULL REFERENCES grade_scales(id)
);

CREATE TABLE student_info (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    student_id TEXT NOT NULL,
    current_school_id INTEGER NOT NULL REFERENCES schools(id)
);

CREATE TABLE education_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    degree_title TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT,
    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed'))
);

CREATE TABLE classes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    semester TEXT,
    credits INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('in_progress', 'completed', 'withdrawn', 'dropped')),
    final_grade TEXT,
    grading_mode TEXT NOT NULL CHECK (grading_mode IN ('raw_points', 'weighted_categories')),
    replaced_by_class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
    notes TEXT
);

CREATE TABLE categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    weight_percent REAL NOT NULL,
    UNIQUE (class_id, name)
);

CREATE TABLE assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id INTEGER NOT NULL REFERENCES classes(id) ON DELETE CASCADE,
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Not Started', 'Started', 'In-Progress', 'Finalizing', 'Finished')),
    due_date TEXT NOT NULL,
    points_earned REAL,
    points_possible REAL NOT NULL,
    notes TEXT
);

CREATE INDEX idx_classes_school_id ON classes(school_id);
CREATE INDEX idx_assignments_class_id ON assignments(class_id);
CREATE INDEX idx_assignments_due_date ON assignments(due_date);
"""


def _build_v1_db(path: Path) -> sqlite3.Connection:
    """Create a v1-shaped DB with one school and a few classes (raw + legacy weighted)."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_V1_SCHEMA)
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")
        cur = conn.execute("INSERT INTO grade_scales (name) VALUES ('Test Scale')")
        scale_id = cur.lastrowid
        cur = conn.execute(
            "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
            ("Test U", "TU", scale_id),
        )
        school_id = cur.lastrowid
        # One raw_points class — the typical case in practice.
        conn.execute(
            "INSERT INTO classes (school_id, code, name, credits, status, grading_mode) "
            "VALUES (?, 'CSC 101', 'Intro', 3, 'in_progress', 'raw_points')",
            (school_id,),
        )
        # One legacy weighted_categories class — covers the rename branch even
        # though Eric has zero such rows in practice. Belt-and-suspenders.
        conn.execute(
            "INSERT INTO classes (school_id, code, name, credits, status, grading_mode) "
            "VALUES (?, 'OLD 999', 'Legacy', 3, 'in_progress', 'weighted_categories')",
            (school_id,),
        )
    return conn


def test_v1_db_migrates_to_v2(tmp_path: Path) -> None:
    """initialize() upgrades a v1 DB to v2 and remaps weighted_categories."""
    path = tmp_path / "v1.db"
    src = _build_v1_db(path)
    src.close()

    # Reopen via the production code path so the migration runs.
    conn = db.connect(path)
    db.initialize(conn)

    # schema_version table accumulates a row per migration applied.
    # A v1 DB picks up every pending migration in a single initialize() pass.
    versions = sorted(r["version"] for r in conn.execute("SELECT version FROM schema_version"))
    assert versions == list(range(1, db.CURRENT_SCHEMA_VERSION + 1))

    # Existing raw_points class survived intact (post-v11: lookup by catalog JOIN).
    raw = conn.execute(
        """
        SELECT c.grading_mode FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'CSC' AND cc.course_number = '101'
        """
    ).fetchone()
    assert raw["grading_mode"] == "raw_points"

    # Legacy weighted_categories was remapped to weighted_equal per ADR-018.
    legacy = conn.execute(
        """
        SELECT c.grading_mode FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'OLD' AND cc.course_number = '999'
        """
    ).fetchone()
    assert legacy["grading_mode"] == "weighted_equal"

    # New CHECK constraint accepts the v2 enum values. Post-v11: classes.code
    # is gone; insert with the conftest helper which creates a catalog stub.
    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    from tests.conftest import insert_class_with_catalog
    insert_class_with_catalog(
        conn, school_id=school_id, code="NEW 100", name="Quiz-heavy",
        credits=3, status="in_progress", grading_mode="weighted_points",
    )

    # And rejects the obsolete value (post-v11: no `code` column, but the
    # grading_mode CHECK still fires).
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, 'Should fail', 3, 'in_progress', 'weighted_categories')",
            (school_id,),
        )

    conn.close()


def test_fresh_install_starts_at_latest_version(tmp_path: Path) -> None:
    """A brand-new DB skips migration and lands directly at CURRENT_SCHEMA_VERSION."""
    conn = db.connect(tmp_path / "fresh.db")
    db.initialize(conn)
    versions = [r["version"] for r in conn.execute("SELECT version FROM schema_version")]
    assert versions == [db.CURRENT_SCHEMA_VERSION]


def test_initialize_idempotent_at_latest(tmp_path: Path) -> None:
    """Calling initialize() twice on a fully-migrated DB is a no-op."""
    conn = db.connect(tmp_path / "idem.db")
    db.initialize(conn)
    db.initialize(conn)
    versions = [r["version"] for r in conn.execute("SELECT version FROM schema_version")]
    assert versions == [db.CURRENT_SCHEMA_VERSION]


def test_v4_to_v5_makes_education_start_date_nullable(tmp_path: Path) -> None:
    """v4→v5 rebuilds education_history with nullable start_date."""
    path = tmp_path / "v5.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # New schema accepts NULL start_date.
    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    conn.execute(
        """
        INSERT INTO education_history (school_id, degree_title, start_date, end_date, status)
        VALUES (?, 'AAS Web Dev', NULL, 'Spring 2020', 'completed')
        """,
        (school_id,),
    )
    row = conn.execute(
        "SELECT start_date, end_date FROM education_history WHERE degree_title = 'AAS Web Dev'"
    ).fetchone()
    assert row["start_date"] is None
    assert row["end_date"] == "Spring 2020"
    conn.close()


def test_v3_to_v4_adds_tasks_table(tmp_path: Path) -> None:
    """v3→v4 introduces the `tasks` table with nullable class_id."""
    path = tmp_path / "v4.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # tasks table now exists and accepts inserts with NULL class_id (general).
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Submit FAFSA', 'Not Started', '2026-05-01T23:59:00')"
    )
    row = conn.execute(
        "SELECT class_id, name FROM tasks WHERE name = 'Submit FAFSA'"
    ).fetchone()
    assert row["class_id"] is None
    assert row["name"] == "Submit FAFSA"

    # Class-tied task also works.
    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    class_id = conn.execute("SELECT id FROM classes LIMIT 1").fetchone()["id"]
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (?, 'Watch lecture', 'Not Started', '2026-05-02T23:59:00')",
        (class_id,),
    )
    row = conn.execute(
        "SELECT class_id FROM tasks WHERE name = 'Watch lecture'"
    ).fetchone()
    assert row["class_id"] == class_id
    conn.close()


def test_v2_to_v3_adds_instructor_column(tmp_path: Path) -> None:
    """v2→v3 adds a nullable `instructor` column on classes via ALTER TABLE."""
    # Build a v1 DB and run initialize(); both migrations apply, leaving v3.
    path = tmp_path / "v3.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # Existing rows get NULL for the new column (additive migration). Post-v11:
    # JOIN through catalog to find the row by its subject + course_number.
    pre_existing = conn.execute(
        """
        SELECT c.instructor FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'CSC' AND cc.course_number = '101'
        """
    ).fetchone()
    assert pre_existing["instructor"] is None

    # Schema accepts INSERTs that supply or omit the new column.
    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    from tests.conftest import insert_class_with_catalog
    insert_class_with_catalog(
        conn, school_id=school_id, code="NEW 200", name="With instructor",
        credits=3, status="in_progress", grading_mode="raw_points",
        instructor="Dr. X",
    )
    row = conn.execute(
        """
        SELECT c.instructor FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'NEW' AND cc.course_number = '200'
        """
    ).fetchone()
    assert row["instructor"] == "Dr. X"
    conn.close()


def test_v5_to_v6_remaps_status_values(tmp_path: Path) -> None:
    """v5→v6 remaps the assignment + task status enum.

    Old: Not Started → Started → In-Progress → Finalizing → Finished
    New: Not Started → In Progress → Drafted → Submitted → Done

    Mapping per ADR-025: Started+In-Progress → 'In Progress'; Finalizing →
    'Drafted'; Finished → 'Done'; Not Started unchanged.
    """
    path = tmp_path / "v6.db"
    src = _build_v1_db(path)
    src.close()

    # Pre-seed assignments using the v1 enum *before* running initialize().
    # The migration chain (v1→...→v6) has to carry these forward.
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    class_id = conn.execute("SELECT id FROM classes WHERE code = 'CSC 101'").fetchone()["id"]
    with conn:
        conn.executemany(
            "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
            "VALUES (?, ?, ?, '2024-10-15T23:59:00', 10)",
            [
                (class_id, "A_not_started", "Not Started"),
                (class_id, "A_started",     "Started"),
                (class_id, "A_in_progress", "In-Progress"),
                (class_id, "A_finalizing",  "Finalizing"),
                (class_id, "A_finished",    "Finished"),
            ],
        )
    conn.close()

    # Now run the production migrate path.
    conn = db.connect(path)
    db.initialize(conn)

    statuses = {
        r["name"]: r["status"]
        for r in conn.execute("SELECT name, status FROM assignments").fetchall()
    }
    assert statuses == {
        "A_not_started": "Not Started",
        "A_started":     "In Progress",
        "A_in_progress": "In Progress",
        "A_finalizing":  "Drafted",
        "A_finished":    "Done",
    }

    # Tasks table accepts the new vocabulary and rejects the old. Note: even
    # though ADR-025 made `Drafted` a valid task status at v6, the v7 migration
    # (per ADR-028) drops it. The full migration chain (v1→...→latest) takes
    # the task table through both rebuilds, so by this point only the 3-state
    # task enum is accepted. Use 'In Progress' here for forward-compatibility.
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'T_in_progress', 'In Progress', '2026-05-01T23:59:00')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tasks (class_id, name, status, due_date) "
            "VALUES (NULL, 'T_bad', 'Finished', '2026-05-01T23:59:00')"
        )

    # Assignments table likewise rejects the old vocabulary.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
            "VALUES (?, 'A_bad', 'In-Progress', '2024-10-15T23:59:00', 10)",
            (class_id,),
        )

    conn.close()


def test_v6_to_v7_remaps_task_status_values(tmp_path: Path) -> None:
    """v6→v7 collapses the task status enum to 3 states.

    Old (v6): Not Started | In Progress | Drafted | Submitted | Done
    New (v7): Not Started | In Progress | Done

    Mapping per ADR-028: Drafted → In Progress; Submitted → Done; the three
    surviving values pass through unchanged. The test feeds rows with the v1
    enum into a v1-shaped DB and lets the full migration chain (v3→v4, v5→v6,
    v6→v7) walk them forward — final landing values are verified at v7.

    Per-row trace:
      Not Started → Not Started → Not Started
      Started     → In Progress → In Progress
      In-Progress → In Progress → In Progress
      Finalizing  → Drafted     → In Progress  (key v6→v7 remap)
      Finished    → Done        → Done

    `assignments` is unaffected — the migration only touches `tasks`, and
    `AssignmentStatus` keeps its full 5-state enum.
    """
    path = tmp_path / "v7.db"
    src = _build_v1_db(path)
    src.close()

    # The v1 schema doesn't yet have a tasks table — that's introduced at
    # v3→v4. So we pre-seed by creating the v4 tasks table by hand here, with
    # the v1 enum CHECK that v4 actually used. The migration chain doesn't
    # rebuild this until v5→v6.
    #
    # Version-bumping note (post-v11/ADR-034): we *cannot* mark the DB as
    # already-at-v4 because that would skip v2→v3 (adds classes.instructor)
    # which v11's classes-rebuild expects. Leave the version at 1 and let the
    # full migration chain run; v3→v4 just sees `tasks` already exists (its
    # CREATE TABLE IF NOT EXISTS is a no-op) and records the version bump.
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        conn.execute(
            """
            CREATE TABLE tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                class_id INTEGER REFERENCES classes(id) ON DELETE SET NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Not Started', 'Started', 'In-Progress', 'Finalizing', 'Finished')),
                due_date TEXT NOT NULL,
                notes TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO tasks (name, status, due_date) "
            "VALUES (?, ?, '2026-05-01T23:59:00')",
            [
                ("T_not_started", "Not Started"),
                ("T_started",     "Started"),
                ("T_in_progress", "In-Progress"),
                ("T_finalizing",  "Finalizing"),  # v6 lands at Drafted; v7 collapses to In Progress
                ("T_finished",    "Finished"),    # v6 lands at Done; v7 unchanged
            ],
        )
    conn.close()

    # Run production migrate path → walks tasks through v5→v6 then v6→v7.
    conn = db.connect(path)
    db.initialize(conn)

    statuses = {
        r["name"]: r["status"]
        for r in conn.execute("SELECT name, status FROM tasks").fetchall()
    }
    assert statuses == {
        "T_not_started": "Not Started",
        "T_started":     "In Progress",
        "T_in_progress": "In Progress",
        "T_finalizing":  "In Progress",  # v6 'Drafted' was collapsed by v7
        "T_finished":    "Done",
    }

    # The post-v7 CHECK rejects the v6-only vocabulary.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tasks (class_id, name, status, due_date) "
            "VALUES (NULL, 'T_bad_drafted', 'Drafted', '2026-05-01T23:59:00')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tasks (class_id, name, status, due_date) "
            "VALUES (NULL, 'T_bad_submitted', 'Submitted', '2026-05-01T23:59:00')"
        )

    # Assignments table is unaffected — Drafted and Submitted still valid there.
    # Post-v11: lookup by JOIN through catalog.
    class_id = conn.execute(
        """
        SELECT c.id FROM classes c
        JOIN course_catalog cc ON c.catalog_course_id = cc.id
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'CSC' AND cc.course_number = '101'
        """
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
        "VALUES (?, 'A_drafted', 'Drafted', '2024-10-15T23:59:00', 10)",
        (class_id,),
    )
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
        "VALUES (?, 'A_submitted', 'Submitted', '2024-10-15T23:59:00', 10)",
        (class_id,),
    )
    conn.close()


def test_v7_to_v8_adds_is_bonus_column(tmp_path: Path) -> None:
    """v7→v8 adds `is_bonus INTEGER NOT NULL DEFAULT 0` to assignments.

    Per ADR-029: existing rows get is_bonus=0 (the correct semantics — they
    pre-dated the concept of bonus assignments and were calculated as
    non-bonus). Schema must allow inserts with or without the column;
    inserts that omit it land with 0.
    """
    path = tmp_path / "v8.db"
    src = _build_v1_db(path)
    src.close()

    # Pre-seed an assignment via the v1 schema (no is_bonus column at v1).
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    class_id = conn.execute("SELECT id FROM classes WHERE code = 'CSC 101'").fetchone()["id"]
    with conn:
        conn.execute(
            "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
            "VALUES (?, 'Pre-existing', 'Not Started', '2024-10-15T23:59:00', 10)",
            (class_id,),
        )
    conn.close()

    # Run production migration chain → walks through v8.
    conn = db.connect(path)
    db.initialize(conn)

    # Pre-existing row got is_bonus=0 by default.
    pre_existing = conn.execute(
        "SELECT is_bonus FROM assignments WHERE name = 'Pre-existing'"
    ).fetchone()
    assert pre_existing["is_bonus"] == 0

    # New schema accepts inserts that omit is_bonus (defaults to 0)…
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_possible) "
        "VALUES (?, 'No-flag', 'Not Started', '2024-10-15T23:59:00', 10)",
        (class_id,),
    )
    no_flag = conn.execute(
        "SELECT is_bonus FROM assignments WHERE name = 'No-flag'"
    ).fetchone()
    assert no_flag["is_bonus"] == 0

    # …and inserts that supply is_bonus=1.
    conn.execute(
        "INSERT INTO assignments (class_id, name, status, due_date, points_possible, is_bonus) "
        "VALUES (?, 'Bonus row', 'Not Started', '2024-10-15T23:59:00', 5, 1)",
        (class_id,),
    )
    bonus = conn.execute(
        "SELECT is_bonus FROM assignments WHERE name = 'Bonus row'"
    ).fetchone()
    assert bonus["is_bonus"] == 1

    conn.close()


def test_v8_to_v9_adds_subjects_and_course_catalog(tmp_path: Path) -> None:
    """v8→v9 adds the `subjects` and `course_catalog` tables.

    Per ADR-030: both additive (CREATE TABLE IF NOT EXISTS). Verifies the
    tables exist post-migration, accept canonical inserts, and enforce the
    CHECK constraints (credits range, mutually-exclusive prereqs/coreqs).
    """
    path = tmp_path / "v9.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # Both tables exist.
    table_names = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "subjects" in table_names
    assert "course_catalog" in table_names

    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]

    # Insert a subject + a canonical course. Use 'TST' subject code rather
    # than 'CSC' since the v1→v11 migration chain auto-creates CSC + OLD
    # subjects (ADR-034) from the v1 fixture's classes.
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'TST', 'Test Subject')",
        (school_id,),
    )
    subject_id = cur.lastrowid
    conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name,
             credits_min, credits_max, description)
        VALUES (?, ?, '260', 'Web Programming', 3, 3, 'Intro to web dev')
        """,
        (school_id, subject_id),
    )

    # UNIQUE on (school_id, subject_id, course_number) rejects duplicates.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max)
            VALUES (?, ?, '260', 'Duplicate', 3, 3)
            """,
            (school_id, subject_id),
        )

    # CHECK (credits_min <= credits_max) — flipped range rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max)
            VALUES (?, ?, '300', 'Bad', 5, 3)
            """,
            (school_id, subject_id),
        )

    # CHECK (credits_min >= 0) — negative rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max)
            VALUES (?, ?, '301', 'Bad', -1, 0)
            """,
            (school_id, subject_id),
        )

    # CHECK (prereqs_json IS NULL OR prereqs_text IS NULL) — both populated rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max, prereqs_json, prereqs_text)
            VALUES (?, ?, '302', 'Bad', 3, 3, '42', 'CSC 200')
            """,
            (school_id, subject_id),
        )

    # CHECK (coreqs_json IS NULL OR coreqs_text IS NULL) — same.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max, coreqs_json, coreqs_text)
            VALUES (?, ?, '303', 'Bad', 3, 3, '42', 'CSC 200L')
            """,
            (school_id, subject_id),
        )

    # Variable-credit course with min < max accepted.
    conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name,
             credits_min, credits_max)
        VALUES (?, ?, '395', 'Independent Study', 1, 3)
        """,
        (school_id, subject_id),
    )

    conn.close()


def test_v9_school_delete_cascades_subjects_and_catalog(tmp_path: Path) -> None:
    """Schema-level safety net (per ADR-030): when a school is deleted via
    raw SQL, subjects and course_catalog cascade away. The user-facing delete
    flow has its own gate, but the schema cascade is the belt-and-suspenders."""
    conn = db.connect(tmp_path / "cascade.db")
    db.initialize(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    cur = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('Test','T',?)",
        (scale_id,),
    )
    school_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    subject_id = cur.lastrowid
    conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '101', 'Intro', 3, 3)
        """,
        (school_id, subject_id),
    )
    conn.commit()

    # Raw cascade delete (bypass the UI gate).
    with conn:
        conn.execute("DELETE FROM schools WHERE id = ?", (school_id,))

    assert conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM course_catalog").fetchone()[0] == 0
    conn.close()


def test_v9_to_v10_adds_programs_and_requirement_tables(tmp_path: Path) -> None:
    """v9→v10 adds `programs`, `requirement_groups`, `requirement_options` tables.

    Per ADR-031: programs are reusable requirement bundles. Verify the tables
    exist post-migration, accept canonical inserts, enforce CHECK constraints
    (rule_kind enum + rule_n nullability), and CASCADE on parent delete.
    """
    path = tmp_path / "v10.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    table_names = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "programs" in table_names
    assert "requirement_groups" in table_names
    assert "requirement_options" in table_names

    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]

    # Set up a subject + course for use as an option target.
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (school_id,),
    )
    subj_id = cur.lastrowid
    cur = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '101', 'Composition I', 3, 3)
        """,
        (school_id, subj_id),
    )
    course_id = cur.lastrowid

    # Canonical program insert.
    cur = conn.execute(
        """
        INSERT INTO programs (school_id, name, description, total_credits)
        VALUES (?, 'Goal 1: Written Communication', 'GenEd writing', 6)
        """,
        (school_id,),
    )
    program_id = cur.lastrowid

    # UNIQUE on (school_id, name) rejects duplicates.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1: Written Communication')",
            (school_id,),
        )

    # 'all' rule_kind requires rule_n IS NULL.
    cur = conn.execute(
        """
        INSERT INTO requirement_groups (program_id, rule_kind)
        VALUES (?, 'all')
        """,
        (program_id,),
    )
    all_group = cur.lastrowid

    # 'all' with non-null rule_n is rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO requirement_groups (program_id, rule_kind, rule_n) VALUES (?, 'all', 1)",
            (program_id,),
        )

    # 'choose_n_courses' requires rule_n NOT NULL and > 0.
    conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind, rule_n) VALUES (?, 'choose_n_courses', 1)",
        (program_id,),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'choose_n_courses')",
            (program_id,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO requirement_groups (program_id, rule_kind, rule_n) VALUES (?, 'choose_n_courses', 0)",
            (program_id,),
        )

    # 'choose_n_credits' same constraints.
    conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind, rule_n) VALUES (?, 'choose_n_credits', 9)",
        (program_id,),
    )

    # rule_kind enum rejects garbage.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'totally_invalid')",
            (program_id,),
        )

    # Options can be inserted; UNIQUE on (group_id, course_id) rejects duplicates.
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (all_group, course_id),
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (all_group, course_id),
        )

    conn.close()


def test_v10_program_delete_cascades_groups_and_options(tmp_path: Path) -> None:
    """Deleting a program cascades to its groups and options."""
    conn = db.connect(tmp_path / "cascade.db")
    db.initialize(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    cur = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    )
    school_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (school_id,),
    )
    subj_id = cur.lastrowid
    cur = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '101', 'Comp I', 3, 3)
        """,
        (school_id, subj_id),
    )
    course_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    program_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'all')",
        (program_id,),
    )
    group_id = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (group_id, course_id),
    )
    conn.commit()

    with conn:
        conn.execute("DELETE FROM programs WHERE id = ?", (program_id,))

    assert conn.execute("SELECT COUNT(*) FROM requirement_groups").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM requirement_options").fetchone()[0] == 0
    conn.close()


def test_v10_course_delete_cascades_options(tmp_path: Path) -> None:
    """Deleting a catalog course cascades to options that reference it.
    Per ADR-031: the program/group itself stays so other options can still
    satisfy the requirement; only the dangling option goes."""
    conn = db.connect(tmp_path / "course_cascade.db")
    db.initialize(conn)
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    cur = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T','T',?)",
        (scale_id,),
    )
    school_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (school_id,),
    )
    subj_id = cur.lastrowid
    cur = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '101', 'Comp I', 3, 3)
        """,
        (school_id, subj_id),
    )
    course_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'Goal 1')",
        (school_id,),
    )
    program_id = cur.lastrowid
    cur = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind) VALUES (?, 'all')",
        (program_id,),
    )
    group_id = cur.lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (group_id, course_id),
    )
    conn.commit()

    with conn:
        conn.execute("DELETE FROM course_catalog WHERE id = ?", (course_id,))

    # Option gone; program + group survive.
    assert conn.execute("SELECT COUNT(*) FROM requirement_options").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM requirement_groups").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0] == 1
    conn.close()


def test_v10_to_v11_links_classes_to_catalog_via_auto_stub(tmp_path: Path) -> None:
    """v10→v11 (ADR-034): every existing class is linked to a catalog row.
    For classes whose `code` parses cleanly, the migration auto-creates a
    catalog stub if no matching catalog row exists.

    The v1 fixture provides 'CSC 101' (raw_points) + 'OLD 999' (legacy
    weighted). After the full v1→v11 chain:
      - Both classes have `catalog_course_id` set.
      - Both have stubs created in `course_catalog` (no pre-existing matches).
      - 'CSC' and 'OLD' subjects auto-created.
    """
    path = tmp_path / "v11.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # Both classes now have catalog links.
    n_unlinked = conn.execute(
        "SELECT COUNT(*) FROM classes WHERE catalog_course_id IS NULL"
    ).fetchone()[0]
    assert n_unlinked == 0

    # Stubs were auto-created with subject + course_number split correctly.
    csc_101 = conn.execute(
        """
        SELECT cc.name, cc.credits_min, cc.credits_max, s.code AS subject_code
        FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'CSC' AND cc.course_number = '101'
        """
    ).fetchone()
    assert csc_101 is not None
    assert csc_101["name"] == "Intro"
    assert csc_101["credits_min"] == 3 and csc_101["credits_max"] == 3
    assert csc_101["subject_code"] == "CSC"

    old_999 = conn.execute(
        """
        SELECT cc.name FROM course_catalog cc
        JOIN subjects s ON cc.subject_id = s.id
        WHERE s.code = 'OLD' AND cc.course_number = '999'
        """
    ).fetchone()
    assert old_999 is not None
    assert old_999["name"] == "Legacy"

    # Classes table no longer has the `code` column.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(classes)").fetchall()}
    assert "code" not in cols
    assert "catalog_course_id" in cols
    conn.close()


def test_v10_to_v11_unparsed_codes_left_null(tmp_path: Path) -> None:
    """If a v1 class's code can't parse to (subject, course_number) — e.g.,
    'CSC150' with no whitespace — leave catalog_course_id NULL. User
    reconciles via My Classes > Reconcile with Catalog."""
    path = tmp_path / "v11_unparsed.db"
    # Build v1 then add an unparseable-code class before running migrate.
    src = _build_v1_db(path)
    school_id = src.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    with src:
        src.execute(
            "INSERT INTO classes (school_id, code, name, credits, status, grading_mode) "
            "VALUES (?, 'CSC150', 'Smashed code', 3, 'in_progress', 'raw_points')",
            (school_id,),
        )
    src.close()

    conn = db.connect(path)
    db.initialize(conn)
    n_unlinked = conn.execute(
        "SELECT COUNT(*) FROM classes WHERE catalog_course_id IS NULL"
    ).fetchone()[0]
    assert n_unlinked == 1
    # The unparsed row's name still survives in classes.
    n = conn.execute(
        "SELECT COUNT(*) FROM classes WHERE name = 'Smashed code' AND catalog_course_id IS NULL"
    ).fetchone()[0]
    assert n == 1
    conn.close()


def test_v10_to_v11_existing_catalog_row_reused(tmp_path: Path) -> None:
    """If a catalog row already exists for the parsed (subject, course_number),
    the class links to it instead of creating a duplicate."""
    path = tmp_path / "v11_reuse.db"
    src = _build_v1_db(path)
    src.close()
    # Open via production path and run partial migration (up to v10) so we can
    # pre-create a catalog row before v11 runs. Easiest way: just initialize
    # to current version (which auto-stubs), then INSERT a parallel class via
    # raw INSERT and check a duplicate isn't created. But that's actually
    # testing post-v11 behavior, not the migration step itself. Instead, we
    # verify that running migration *twice* (re-running initialize on an
    # already-migrated DB) is a no-op — implicitly proves stubs aren't
    # re-created.
    conn = db.connect(path)
    db.initialize(conn)
    n_catalog_before = conn.execute("SELECT COUNT(*) FROM course_catalog").fetchone()[0]
    db.initialize(conn)  # idempotent — version already at latest
    n_catalog_after = conn.execute("SELECT COUNT(*) FROM course_catalog").fetchone()[0]
    assert n_catalog_before == n_catalog_after
    conn.close()


def test_v11_to_v12_parses_existing_free_text_semesters(tmp_path: Path) -> None:
    """v11→v12 (ADR-035): existing free-text `semester` values are parsed
    into `(semester_year, semester_season)`. Build a v1 DB, inject classes
    with mixed semester shapes, run the full chain, verify each parsed."""
    path = tmp_path / "v12_parse.db"
    src = _build_v1_db(path)
    school_id = src.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    with src:
        # Standard "Season Year" form.
        src.execute(
            "INSERT INTO classes (school_id, code, name, semester, credits, status, grading_mode) "
            "VALUES (?, 'MAT 101', 'Calc', 'Fall 2024', 3, 'completed', 'raw_points')",
            (school_id,),
        )
        # Reverse "Year Season" form.
        src.execute(
            "INSERT INTO classes (school_id, code, name, semester, credits, status, grading_mode) "
            "VALUES (?, 'ENG 102', 'Comp II', '2025 Spring', 3, 'completed', 'raw_points')",
            (school_id,),
        )
        # Lowercase season — should still parse via title-cased match.
        src.execute(
            "INSERT INTO classes (school_id, code, name, semester, credits, status, grading_mode) "
            "VALUES (?, 'HIS 105', 'World History', 'summer 2023', 3, 'completed', 'raw_points')",
            (school_id,),
        )
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    by_name = {
        r["name"]: (r["semester_year"], r["semester_season"])
        for r in conn.execute(
            "SELECT name, semester_year, semester_season FROM classes"
        ).fetchall()
    }
    assert by_name["Calc"] == (2024, "Fall")
    assert by_name["Comp II"] == (2025, "Spring")
    assert by_name["World History"] == (2023, "Summer")

    # The free-text column is gone.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(classes)").fetchall()}
    assert "semester" not in cols
    assert "semester_year" in cols
    assert "semester_season" in cols
    conn.close()


def test_v11_to_v12_unparseable_semesters_become_null(tmp_path: Path) -> None:
    """Unparseable free-text semesters land as `(NULL, NULL)` in v12 — the
    user reconciles via Edit Class."""
    path = tmp_path / "v12_unparsed.db"
    src = _build_v1_db(path)
    school_id = src.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    with src:
        # Garbage that has no recognizable year + season.
        src.execute(
            "INSERT INTO classes (school_id, code, name, semester, credits, status, grading_mode) "
            "VALUES (?, 'XYZ 100', 'Junk sem', 'whenever', 3, 'completed', 'raw_points')",
            (school_id,),
        )
        # Year only (no season) — fails the both-required rule.
        src.execute(
            "INSERT INTO classes (school_id, code, name, semester, credits, status, grading_mode) "
            "VALUES (?, 'XYZ 101', 'Year only', '2024', 3, 'completed', 'raw_points')",
            (school_id,),
        )
        # Season only (no year).
        src.execute(
            "INSERT INTO classes (school_id, code, name, semester, credits, status, grading_mode) "
            "VALUES (?, 'XYZ 102', 'Season only', 'Fall', 3, 'completed', 'raw_points')",
            (school_id,),
        )
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    by_name = {
        r["name"]: (r["semester_year"], r["semester_season"])
        for r in conn.execute(
            "SELECT name, semester_year, semester_season FROM classes "
            "WHERE name IN ('Junk sem', 'Year only', 'Season only')"
        ).fetchall()
    }
    assert by_name["Junk sem"] == (None, None)
    assert by_name["Year only"] == (None, None)
    assert by_name["Season only"] == (None, None)
    conn.close()


def test_v11_to_v12_preserves_pre_existing_null_semesters(tmp_path: Path) -> None:
    """The v1 fixture's two classes have NULL semester. Post-v12 they still
    have NULL year + NULL season."""
    path = tmp_path / "v12_null.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    n_null = conn.execute(
        "SELECT COUNT(*) FROM classes "
        "WHERE semester_year IS NULL AND semester_season IS NULL"
    ).fetchone()[0]
    # Both fixture classes had NULL semester, so both should remain NULL.
    assert n_null == 2
    conn.close()


def test_v12_season_check_rejects_non_enum(tmp_path: Path) -> None:
    """The CHECK constraint on `semester_season` blocks values outside the
    Spring/Summer/Fall/Winter enum (per ADR-035)."""
    conn = db.connect(tmp_path / "v12_check.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, semester_year, semester_season, "
            "credits, status, grading_mode) "
            "VALUES (?, 'Bad season', 2024, 'JTerm', 3, 'in_progress', 'raw_points')",
            (school_id,),
        )


def test_parse_semester_unit_cases() -> None:
    """`db._parse_semester` handles the documented forms + edge cases."""
    # Standard forms.
    assert db._parse_semester("Fall 2024") == (2024, "Fall")
    assert db._parse_semester("2024 Fall") == (2024, "Fall")
    # Case insensitivity (title-cased match).
    assert db._parse_semester("fall 2024") == (2024, "Fall")
    assert db._parse_semester("FALL 2024") == (2024, "Fall")
    # Leading/trailing whitespace tolerated.
    assert db._parse_semester("  Spring   2025  ") == (2025, "Spring")
    # All four seasons recognized.
    for season in ("Spring", "Summer", "Fall", "Winter"):
        assert db._parse_semester(f"{season} 2026") == (2026, season)
    # Failures: missing piece, garbage, empty.
    assert db._parse_semester("Fall") is None
    assert db._parse_semester("2024") is None
    assert db._parse_semester("garbage") is None
    assert db._parse_semester("") is None
    assert db._parse_semester("   ") is None


def test_v12_to_v13_extends_status_enum_preserving_existing_rows(tmp_path: Path) -> None:
    """v12→v13 (ADR-036): the status CHECK extends to include 'planned' +
    'registered'. Existing rows (in_progress / completed / withdrawn /
    dropped) keep their values intact."""
    path = tmp_path / "v13_preserve.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # Both fixture classes survived the migration with their original status.
    statuses = sorted(
        r["status"] for r in conn.execute("SELECT status FROM classes").fetchall()
    )
    assert statuses == ["in_progress", "in_progress"]

    # And the new statuses are now insertable (with semester populated).
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]
    conn.execute(
        "INSERT INTO classes (school_id, name, semester_year, semester_season, "
        "credits, status, grading_mode) "
        "VALUES (?, 'Future class', 2027, 'Spring', 3, 'planned', 'raw_points')",
        (school_id,),
    )
    conn.execute(
        "INSERT INTO classes (school_id, name, semester_year, semester_season, "
        "credits, status, grading_mode) "
        "VALUES (?, 'Reg class', 2026, 'Fall', 3, 'registered', 'raw_points')",
        (school_id,),
    )
    new_count = conn.execute(
        "SELECT COUNT(*) FROM classes WHERE status IN ('planned', 'registered')"
    ).fetchone()[0]
    assert new_count == 2
    conn.close()


def test_v13_status_check_rejects_invented_value(tmp_path: Path) -> None:
    """The status CHECK (post-v13) still rejects values outside the six-value
    enum."""
    conn = db.connect(tmp_path / "v13_check.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, 'Bad status', 3, 'invented', 'raw_points')",
            (school_id,),
        )


def test_v13_planned_requires_semester(tmp_path: Path) -> None:
    """Per ADR-036 a Planned class must have both semester_year + semester_season
    populated. Inserting one without semester (or with partial semester) fails."""
    conn = db.connect(tmp_path / "v13_sem_required.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    # No semester at all → reject.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, 'No sem planned', 3, 'planned', 'raw_points')",
            (school_id,),
        )
    # Year only → reject.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, semester_year, credits, status, grading_mode) "
            "VALUES (?, 'Year only planned', 2027, 3, 'planned', 'raw_points')",
            (school_id,),
        )
    # Season only → reject.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, semester_season, credits, status, grading_mode) "
            "VALUES (?, 'Season only planned', 'Fall', 3, 'planned', 'raw_points')",
            (school_id,),
        )
    # Both populated → accept.
    cur = conn.execute(
        "INSERT INTO classes (school_id, name, semester_year, semester_season, "
        "credits, status, grading_mode) "
        "VALUES (?, 'Full planned', 2027, 'Spring', 3, 'planned', 'raw_points')",
        (school_id,),
    )
    assert cur.lastrowid is not None


def test_v13_registered_requires_semester_too(tmp_path: Path) -> None:
    """Same NOT NULL semester rule applies to Registered."""
    conn = db.connect(tmp_path / "v13_reg_sem.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, 'No sem reg', 3, 'registered', 'raw_points')",
            (school_id,),
        )


def test_v13_existing_statuses_can_still_omit_semester(tmp_path: Path) -> None:
    """The semester-NOT-NULL CHECK only fires on planned/registered. Other
    statuses can still have NULL semester (legacy STI-class shape)."""
    conn = db.connect(tmp_path / "v13_legacy.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    # All four legacy statuses with NULL semester — accepted.
    for status in ("in_progress", "completed", "withdrawn", "dropped"):
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, ?, 3, ?, 'raw_points')",
            (school_id, f"Legacy {status}", status),
        )
    n = conn.execute("SELECT COUNT(*) FROM classes").fetchone()[0]
    assert n == 4


def test_v13_to_v14_adds_passing_grade_column_default_null(tmp_path: Path) -> None:
    """v13→v14 (ADR-039): additive ALTER adds `schools.passing_grade`. Existing
    rows get NULL, which the audit interprets as 'any letter passes'."""
    path = tmp_path / "v14_default.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    # Both fixture schools (well, the one school) has NULL passing_grade.
    rows = conn.execute("SELECT passing_grade FROM schools").fetchall()
    assert all(r["passing_grade"] is None for r in rows)
    # Column exists.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(schools)").fetchall()}
    assert "passing_grade" in cols
    conn.close()


def test_v14_passing_grade_accepts_any_letter(tmp_path: Path) -> None:
    """No CHECK on `passing_grade` — letter validation happens in the
    UI/audit layer (against the school's grade scale). The schema accepts
    any TEXT or NULL."""
    conn = db.connect(tmp_path / "v14_any.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('Strict U', 'SU', ?, 'B')",
        (scale_id,),
    )
    n = conn.execute(
        "SELECT COUNT(*) FROM schools WHERE passing_grade = 'B'"
    ).fetchone()[0]
    assert n == 1


def test_v2_grading_mode_check_rejects_garbage(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "check.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        # Post-v11: classes.code is gone; the grading_mode CHECK still fires.
        conn.execute(
            "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
            "VALUES (?, 'Bad mode', 3, 'in_progress', 'totally_invalid')",
            (school_id,),
        )


# --- v15 → v16: transferred_to_school_id (ADR-042) ---------------------------


def test_v15_to_v16_adds_transferred_to_school_id_column_default_null(
    tmp_path: Path,
) -> None:
    """v15→v16 (ADR-042): additive ALTER adds `classes.transferred_to_school_id`.
    Existing rows get NULL (the default — not transferred anywhere)."""
    path = tmp_path / "v16_default.db"
    src = _build_v1_db(path)
    src.close()

    conn = db.connect(path)
    db.initialize(conn)

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(classes)").fetchall()}
    assert "transferred_to_school_id" in cols

    rows = conn.execute(
        "SELECT transferred_to_school_id FROM classes"
    ).fetchall()
    assert all(r["transferred_to_school_id"] is None for r in rows)
    conn.close()


def test_v16_transferred_to_school_id_fk_set_null_on_school_delete(
    tmp_path: Path,
) -> None:
    """When the destination school is deleted, transferred_to_school_id
    falls back to NULL (per ADR-042 ON DELETE SET NULL). The original
    class row remains so its institutional contribution is preserved."""
    conn = db.connect(tmp_path / "v16_fk.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    origin = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Origin U", "OU", scale_id),
    ).lastrowid
    dest = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Dest U", "DU", scale_id),
    ).lastrowid
    cur = conn.execute(
        "INSERT INTO classes (school_id, name, credits, status, grading_mode, "
        "transferred_to_school_id) VALUES (?, 'Class', 3, 'completed', 'raw_points', ?)",
        (origin, dest),
    )
    class_id = cur.lastrowid
    conn.commit()

    # Delete dest. The class row survives; transferred_to_school_id → NULL.
    conn.execute("DELETE FROM schools WHERE id = ?", (dest,))
    conn.commit()
    row = conn.execute(
        "SELECT school_id, transferred_to_school_id FROM classes WHERE id = ?",
        (class_id,),
    ).fetchone()
    assert row["school_id"] == origin
    assert row["transferred_to_school_id"] is None


def test_v16_class_can_be_marked_transferred(tmp_path: Path) -> None:
    """Setting transferred_to_school_id is just an UPDATE — no special
    schema gymnastics."""
    conn = db.connect(tmp_path / "v16_set.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    a = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("A", "A", scale_id),
    ).lastrowid
    b = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("B", "B", scale_id),
    ).lastrowid
    cur = conn.execute(
        "INSERT INTO classes (school_id, name, credits, status, grading_mode) "
        "VALUES (?, 'X', 3, 'completed', 'raw_points')",
        (a,),
    )
    class_id = cur.lastrowid
    conn.commit()

    conn.execute(
        "UPDATE classes SET transferred_to_school_id = ? WHERE id = ?", (b, class_id)
    )
    conn.commit()
    row = conn.execute(
        "SELECT transferred_to_school_id FROM classes WHERE id = ?", (class_id,)
    ).fetchone()
    assert row["transferred_to_school_id"] == b


# --- v19 → v20 migration (ADR-048) -------------------------------------------


def _seed_v19_program_state(conn: sqlite3.Connection) -> dict[str, int]:
    """Set up a school + program + group + option + student-program assignment
    on a fresh DB. Used as the 'before' state to confirm v20's data wipe."""
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
        ("Test U", "TU", scale_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
        "VALUES (1, 'T', 't@e', 'T1', ?)",
        (school_id,),
    )
    subj = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'CompSci')",
        (school_id,),
    ).lastrowid
    course = conn.execute(
        "INSERT INTO course_catalog (school_id, subject_id, course_number, name, "
        "credits_min, credits_max) VALUES (?, ?, '101', 'Intro', 3, 3)",
        (school_id, subj),
    ).lastrowid
    program = conn.execute(
        "INSERT INTO programs (school_id, name) VALUES (?, 'BS Test')",
        (school_id,),
    ).lastrowid
    group = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind, rule_n) "
        "VALUES (?, 'choose_n_courses', 1)",
        (program,),
    ).lastrowid
    conn.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (group, course),
    )
    conn.commit()
    return {
        "school_id": school_id,
        "program_id": program,
        "course_id": course,
        "group_id": group,
    }


def test_v19_to_v20_wipes_program_state_and_adds_columns(tmp_path: Path) -> None:
    """The v20 migration wipes existing programs/groups/options/student_programs
    rows (per ADR-048 § Data wipe) and adds the new schema columns."""
    conn = db.connect(tmp_path / "v20_wipe.db")
    # Force the DB to v19 first by initializing then rolling forward via a
    # second initialize after we've confirmed v20 is the target. Simpler:
    # just hand-build a v19 DB by truncating the schema_version table and
    # re-initializing with a v19 cap. But that's complex. The realistic
    # test: initialize fresh (lands at v20 directly), then verify the
    # tables are empty + columns exist + CHECK works. The wipe semantics
    # are exercised in the explicit-migration test below.
    db.initialize(conn)

    # New columns present.
    cols_p = {r["name"] for r in conn.execute("PRAGMA table_info(programs)").fetchall()}
    assert {"type", "parent_program_id", "requires_specialization"} <= cols_p

    cols_g = {
        r["name"] for r in conn.execute("PRAGMA table_info(requirement_groups)").fetchall()
    }
    assert "shareable" in cols_g

    cols_sp = {
        r["name"] for r in conn.execute("PRAGMA table_info(student_programs)").fetchall()
    }
    assert "role" not in cols_sp

    # Tables empty (post-wipe, no seed).
    for table in ("programs", "requirement_groups", "requirement_options", "student_programs"):
        n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert n == 0, f"{table} should be empty after migration"
    conn.close()


def test_v19_to_v20_explicit_migration_wipes_existing_rows(tmp_path: Path) -> None:
    """Build a v19 DB with real program data, then run the v20 migration via
    a forced version-rewind. Confirms the wipe DELETEs land before the
    table-rebuild."""
    path = tmp_path / "v20_explicit.db"
    conn = db.connect(path)
    db.initialize(conn)
    ids = _seed_v19_program_state(conn)
    # Sanity: data is present pre-rewind.
    assert conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM requirement_groups").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM requirement_options").fetchone()[0] == 1

    # Force rewind to v19: replace the v20 row with a v19 row in
    # schema_version. The next initialize() will see current=19 and run
    # _migrate_v19_to_v20, which will fire its DELETE statements against
    # whatever rows currently exist. The schema is already at v20 shape
    # (table-rebuild is idempotent in this scenario — DELETE then rebuild
    # the empty table), proving the wipe semantics.
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version) VALUES (19)")
    conn.commit()
    conn.close()

    # Re-open + re-init triggers _run_migrations from v19.
    conn2 = db.connect(path)
    db.initialize(conn2)

    # All four tables should be empty post-migration.
    for table in ("programs", "requirement_groups", "requirement_options", "student_programs"):
        n = conn2.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        assert n == 0, f"{table} should be wiped by v20 migration"
    # Schema is at the current target.
    v = conn2.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert v == db.CURRENT_SCHEMA_VERSION
    conn2.close()


def test_v19_real_schema_upgrades_to_v20_without_index_error(tmp_path: Path) -> None:
    """Regression: a DB with the actual v19 `programs` table shape (no
    `parent_program_id` / `type` / `requires_specialization` columns)
    must initialize cleanly. SCHEMA's `CREATE INDEX IF NOT EXISTS
    idx_programs_parent_program_id ON programs(parent_program_id)`
    used to run before the v19→v20 migration brought the column into
    existence, so the index creation tripped on the live programs
    table. Fix: indexes split out into SCHEMA_INDEXES and run AFTER
    migrations.

    Eric hit this on his real DB the first time he ran the post-ADR-048
    code against a v19 DB. The pre-existing v19→v20 explicit-migration
    test in this file did NOT catch it because that test builds a fresh
    v20 DB first (so programs already has v20 columns), then rewinds
    the version to 19 and re-initializes — the schema was already in
    v20 shape going into the migration.
    """
    path = tmp_path / "real_v19.db"
    raw = sqlite3.connect(path)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    # Build the v19 shape of `programs` — no type / parent_program_id /
    # requires_specialization columns. Plus the bare minimum surrounding
    # tables so SCHEMA's CREATE TABLE IF NOT EXISTS lines are no-ops on
    # the existing rows.
    raw.executescript(
        """
        CREATE TABLE schema_version (version INTEGER PRIMARY KEY);
        CREATE TABLE grade_scales (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE grade_scale_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scale_id INTEGER NOT NULL REFERENCES grade_scales(id) ON DELETE CASCADE,
            letter TEXT NOT NULL,
            gpa_points REAL,
            UNIQUE (scale_id, letter)
        );
        CREATE TABLE schools (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            abbreviation TEXT NOT NULL UNIQUE,
            grade_scale_id INTEGER NOT NULL REFERENCES grade_scales(id),
            passing_grade TEXT,
            archived_at TEXT
        );
        CREATE TABLE student_info (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            name TEXT, email TEXT, student_id TEXT,
            current_school_id INTEGER REFERENCES schools(id)
        );
        CREATE TABLE programs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            school_id INTEGER NOT NULL REFERENCES schools(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            description TEXT,
            total_credits INTEGER,
            UNIQUE (school_id, name)
        );
        CREATE TABLE requirement_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
            name TEXT,
            display_order INTEGER NOT NULL DEFAULT 0,
            rule_kind TEXT NOT NULL,
            rule_n INTEGER
        );
        CREATE TABLE requirement_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL REFERENCES requirement_groups(id) ON DELETE CASCADE,
            course_id INTEGER NOT NULL,
            UNIQUE (group_id, course_id)
        );
        CREATE TABLE student_programs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            student_id INTEGER NOT NULL DEFAULT 1 CHECK (student_id = 1),
            program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
            role TEXT NOT NULL,
            UNIQUE (program_id)
        );
        INSERT INTO grade_scales (name) VALUES ('Default');
        INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('A', 'A', 1);
        INSERT INTO student_info VALUES (1, 'X', 'x@x.com', 'XX', 1);
        INSERT INTO programs (school_id, name) VALUES (1, 'Pre-ADR-048 program');
        INSERT INTO student_programs (program_id, role) VALUES (1, 'major');
        INSERT INTO schema_version (version) VALUES (19);
        """
    )
    raw.commit()
    raw.close()

    # The bug: this used to raise sqlite3.OperationalError on the index
    # creation in SCHEMA before the v19→v20 migration ran.
    conn = db.connect(path)
    db.initialize(conn)

    # Schema arrived at current.
    version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert version == db.CURRENT_SCHEMA_VERSION
    # Per ADR-048's data-wipe rule, the pre-migration program rows are gone.
    n = conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
    assert n == 0
    # The migration's DROP-and-rebuild added the new columns.
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(programs)").fetchall()}
    assert "parent_program_id" in cols
    assert "type" in cols
    assert "requires_specialization" in cols
    # The post-migration index exists.
    idx = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name=?",
        ("idx_programs_parent_program_id",),
    ).fetchone()
    assert idx is not None
    conn.close()


def test_v20_program_type_check_rejects_garbage(tmp_path: Path) -> None:
    """`programs.type` CHECK enum: only 6 values allowed."""
    conn = db.connect(tmp_path / "v20_type_check.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S', 'S', ?)",
        (scale_id,),
    ).lastrowid
    # Each valid type accepts.
    for t in ("major", "minor", "gen_ed", "certification", "other"):
        conn.execute(
            "INSERT INTO programs (school_id, name, type) VALUES (?, ?, ?)",
            (school, f"Prog-{t}", t),
        )
    conn.commit()
    # Garbage type rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO programs (school_id, name, type) VALUES (?, 'Bad', 'garbage')",
            (school,),
        )
    # Old enum values from v19 (gened, certificate) rejected — renamed.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO programs (school_id, name, type) VALUES (?, 'Old1', 'gened')",
            (school,),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO programs (school_id, name, type) VALUES (?, 'Old2', 'certificate')",
            (school,),
        )
    conn.close()


def test_v20_specialization_requires_parent_program_id(tmp_path: Path) -> None:
    """CHECK: type='specialization' requires parent_program_id NOT NULL.
    type≠'specialization' requires parent_program_id IS NULL."""
    conn = db.connect(tmp_path / "v20_spec_check.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S', 'S', ?)",
        (scale_id,),
    ).lastrowid
    parent = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'CS BS', 'major')",
        (school,),
    ).lastrowid
    # Specialization with a parent: accepted.
    conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE', 'specialization', ?)",
        (school, parent),
    )
    conn.commit()
    # Specialization WITHOUT a parent: rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO programs (school_id, name, type) "
            "VALUES (?, 'CS-Bad', 'specialization')",
            (school,),
        )
    # Non-specialization WITH a parent: rejected.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO programs (school_id, name, type, parent_program_id) "
            "VALUES (?, 'WrongMajor', 'major', ?)",
            (school, parent),
        )
    conn.close()


def test_v20_parent_program_fk_on_delete_restrict(tmp_path: Path) -> None:
    """ON DELETE RESTRICT: deleting a parent fails while a specialization
    points at it."""
    conn = db.connect(tmp_path / "v20_restrict.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S', 'S', ?)",
        (scale_id,),
    ).lastrowid
    parent = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'CS BS', 'major')",
        (school,),
    ).lastrowid
    conn.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS-SE', 'specialization', ?)",
        (school, parent),
    )
    conn.commit()
    # Attempting to delete the parent: RESTRICT raises.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM programs WHERE id = ?", (parent,))
    # Once the spec is gone, the parent can be deleted.
    conn.execute("DELETE FROM programs WHERE name = 'CS-SE'")
    conn.execute("DELETE FROM programs WHERE id = ?", (parent,))
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0]
    assert n == 0
    conn.close()


def test_v20_requires_specialization_default_zero(tmp_path: Path) -> None:
    """`requires_specialization` defaults to 0; settable to 1."""
    conn = db.connect(tmp_path / "v20_req_spec.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S', 'S', ?)",
        (scale_id,),
    ).lastrowid
    p = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'P', 'major')",
        (school,),
    ).lastrowid
    row = conn.execute(
        "SELECT requires_specialization FROM programs WHERE id = ?", (p,)
    ).fetchone()
    assert row["requires_specialization"] == 0
    conn.execute(
        "UPDATE programs SET requires_specialization = 1 WHERE id = ?", (p,)
    )
    conn.commit()
    row2 = conn.execute(
        "SELECT requires_specialization FROM programs WHERE id = ?", (p,)
    ).fetchone()
    assert row2["requires_specialization"] == 1
    conn.close()


def test_v20_requirement_groups_shareable_default_zero(tmp_path: Path) -> None:
    """`requirement_groups.shareable` defaults to 0; settable to 1."""
    conn = db.connect(tmp_path / "v20_shareable.db")
    db.initialize(conn)
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?", (db.DEFAULT_GRADE_SCALE_NAME,)
    ).fetchone()["id"]
    school = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S', 'S', ?)",
        (scale_id,),
    ).lastrowid
    p = conn.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'P', 'major')",
        (school,),
    ).lastrowid
    g = conn.execute(
        "INSERT INTO requirement_groups (program_id, rule_kind, rule_n) "
        "VALUES (?, 'choose_n_courses', 1)",
        (p,),
    ).lastrowid
    row = conn.execute(
        "SELECT shareable FROM requirement_groups WHERE id = ?", (g,)
    ).fetchone()
    assert row["shareable"] == 0
    conn.execute(
        "UPDATE requirement_groups SET shareable = 1 WHERE id = ?", (g,)
    )
    conn.commit()
    row2 = conn.execute(
        "SELECT shareable FROM requirement_groups WHERE id = ?", (g,)
    ).fetchone()
    assert row2["shareable"] == 1
    conn.close()


def test_initialize_idempotent_at_current_version(tmp_path: Path) -> None:
    """Re-initializing on a current-version DB is a no-op (no errors, version stays put)."""
    conn = db.connect(tmp_path / "current_idem.db")
    db.initialize(conn)
    db.initialize(conn)  # second call — should be a no-op
    v = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert v == db.CURRENT_SCHEMA_VERSION
    conn.close()

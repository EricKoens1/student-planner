"""Tests for ADR-051 — per-row bonus weight override.

Schema v22 adds `assignments.bonus_weight_override REAL` (nullable). When
set on a bonus row in a weighted_points class, the math layer uses the
literal percentage-points value instead of running the refill/overflow
algorithm. Escape hatch for LMS-discrepancy cases where the platform
(typically D2L with a hidden category Max-Points config) computes a
different earned weight for a bonus than the standard algorithm produces.

Covered here:
- Schema migration v21 → v22 adds the column nullable, preserves data.
- Math: `_weighted_points_sum` uses override when set; bypasses
  refill/overflow accumulators for that row.
- Math: override does not contribute when the category has no other
  graded regulars (no cat_avg defined → category skipped entirely).
- Math: override is ignored in weighted_equal (bonus rows excluded
  altogether per ADR-029 deferral); the override is stored but inert.
- Display: `_per_row_contributions` returns the literal value with the
  "manual" tag; `_view_weighted` renders `→ 0.72 (manual)`.
- Add flow: weighted_points class, bonus 'y', type pick, override 'y',
  enter value → row stored with bonus_weight_override set.
- Edit flow: existing bonus row in a weighted_points class, keep bonus
  flag, edit just the override.
- Edit flow: toggle bonus OFF clears the override to NULL.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import assignments, db, grades
from tests.conftest import insert_class_with_catalog


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


def _seed_weighted_points_class(
    conn: sqlite3.Connection, mode: str = "weighted_points",
) -> tuple[int, int]:
    """Return (class_id, assignments_cat_id) for a class mirroring CSC 260."""
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('S','S',?)",
        (scale_id,),
    ).lastrowid
    class_id = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 260", name="OOD",
        credits=3, status="in_progress", grading_mode=mode,
    )
    cat_id = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, 'Assignments', 45)",
        (class_id,),
    ).lastrowid
    conn.commit()
    return class_id, cat_id


def _add_regular(
    conn: sqlite3.Connection, class_id: int, cat_id: int,
    name: str, earned: float, possible: float,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible)
        VALUES (?, ?, ?, 'Done', '2024-10-15T23:59:00', ?, ?)
        """,
        (class_id, cat_id, name, earned, possible),
    )
    conn.commit()
    return cur.lastrowid  # type: ignore[return-value]


def _add_bonus(
    conn: sqlite3.Connection, class_id: int, cat_id: int,
    name: str, earned: float, possible: float,
    bonus_type: str = "overflow",
    override: float | None = None,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus, bonus_type,
             bonus_weight_override)
        VALUES (?, ?, ?, 'Done', '2024-10-15T23:59:00', ?, ?, 1, ?, ?)
        """,
        (class_id, cat_id, name, earned, possible, bonus_type, override),
    )
    conn.commit()
    return cur.lastrowid  # type: ignore[return-value]


# --- schema migration -------------------------------------------------------


def test_v22_schema_has_bonus_weight_override_column(conn: sqlite3.Connection) -> None:
    """Fresh initialize lands at v22 with the new column nullable."""
    cols = {r["name"]: r for r in conn.execute("PRAGMA table_info(assignments)").fetchall()}
    assert "bonus_weight_override" in cols
    assert cols["bonus_weight_override"]["type"] == "REAL"
    # Nullable (notnull=0)
    assert cols["bonus_weight_override"]["notnull"] == 0
    v = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert v == 22


def test_v21_to_v22_preserves_existing_rows(tmp_path: Path) -> None:
    """Build a v21-shape DB with a bonus row, run initialize, verify the
    column is added and the row's data survives with NULL override.

    Build order: full v22 initialize first (so the FK web is complete),
    seed the bonus row, THEN rebuild the assignments table to v21 shape
    (no `bonus_weight_override` column) and rewind schema_version to 21.
    Now `db.initialize` sees v21 and must apply the v21→v22 migration.
    """
    p = tmp_path / "m.db"
    conn = db.connect(p)
    db.initialize(conn)
    class_id, cat_id = _seed_weighted_points_class(conn)
    _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
               bonus_type="overflow")
    # Now rewind to v21 shape by rebuilding `assignments` without the
    # override column and resetting schema_version.
    conn.execute("PRAGMA foreign_keys = OFF")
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
        INSERT INTO assignments_v21
            (id, class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus, bonus_type)
        SELECT id, class_id, category_id, name, status, due_date,
               points_earned, points_possible, is_bonus, bonus_type
        FROM assignments
        """
    )
    conn.execute("DROP TABLE assignments")
    conn.execute("ALTER TABLE assignments_v21 RENAME TO assignments")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("UPDATE schema_version SET version = 21 WHERE version = 22")
    conn.commit()
    # Sanity: column doesn't exist yet.
    cols_before = {r["name"] for r in conn.execute("PRAGMA table_info(assignments)").fetchall()}
    assert "bonus_weight_override" not in cols_before
    # Now run the v21 → v22 migration.
    db.initialize(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type, bonus_weight_override FROM assignments WHERE name = 'EC'"
    ).fetchone()
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "overflow"
    assert row["bonus_weight_override"] is None
    v = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert v == 22
    conn.close()


# --- math integration -------------------------------------------------------


def test_override_replaces_overflow_contribution(conn: sqlite3.Connection) -> None:
    """A weighted_points bonus with an override contributes exactly that
    many percentage points to the overall grade, bypassing the
    `pe * cat_weight / regular_possible` formula."""
    class_id, cat_id = _seed_weighted_points_class(conn)
    # One regular at 80/100 → cat_avg without bonus = 0.80, weighted = 36.00.
    _add_regular(conn, class_id, cat_id, "A1", earned=80, possible=100)
    # No-override bonus 5/5 overflow → +5*45/100 = +2.25, total = 38.25.
    bonus_id = _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
                          bonus_type="overflow")
    pts = grades._weighted_points_sum(conn, class_id, equal_share=False)
    assert pts is not None
    earned_no_override, possible = pts
    assert earned_no_override == pytest.approx(38.25)
    # Now set override to 0.72 → bonus contributes exactly 0.72 instead of 2.25.
    conn.execute(
        "UPDATE assignments SET bonus_weight_override = ? WHERE id = ?",
        (0.72, bonus_id),
    )
    conn.commit()
    pts2 = grades._weighted_points_sum(conn, class_id, equal_share=False)
    assert pts2 is not None
    earned_override, _ = pts2
    assert earned_override == pytest.approx(36.00 + 0.72)


def test_override_replaces_refill_contribution(conn: sqlite3.Connection) -> None:
    """Same as overflow case: override bypasses the refill cap math too.
    Useful when the LMS treats a refill-style bonus differently than ours."""
    class_id, cat_id = _seed_weighted_points_class(conn)
    _add_regular(conn, class_id, cat_id, "A1", earned=80, possible=100)
    # Refill bonus 5/5 → gap = 20, so refill contributes 5 → cat_avg = 85/100,
    # weighted = 38.25.
    bonus_id = _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
                          bonus_type="refill")
    pts = grades._weighted_points_sum(conn, class_id, equal_share=False)
    assert pts is not None
    assert pts[0] == pytest.approx(38.25)
    # Override the refill to 1.00.
    conn.execute(
        "UPDATE assignments SET bonus_weight_override = 1.00 WHERE id = ?",
        (bonus_id,),
    )
    conn.commit()
    pts2 = grades._weighted_points_sum(conn, class_id, equal_share=False)
    assert pts2 is not None
    assert pts2[0] == pytest.approx(36.00 + 1.00)


def test_override_does_not_contribute_without_regulars(conn: sqlite3.Connection) -> None:
    """A category whose only graded item is an overridden bonus is still
    skipped (no cat_avg defined). Matches the existing 'bonus alone has
    no defined cat_avg' rule — the override doesn't bypass that gate.
    """
    class_id, cat_id = _seed_weighted_points_class(conn)
    _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
               bonus_type="overflow", override=0.72)
    pts = grades._weighted_points_sum(conn, class_id, equal_share=False)
    assert pts is None  # category skipped entirely


def test_override_inert_in_weighted_equal(conn: sqlite3.Connection) -> None:
    """weighted_equal bonus rows are excluded from grade math per ADR-029
    deferral, regardless of bonus_type or override. The override is
    stored but doesn't affect the running grade."""
    class_id, cat_id = _seed_weighted_points_class(conn, mode="weighted_equal")
    _add_regular(conn, class_id, cat_id, "A1", earned=80, possible=100)
    _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
               bonus_type="overflow", override=10.0)  # huge override
    pts = grades._weighted_points_sum(conn, class_id, equal_share=True)
    assert pts is not None
    earned, possible = pts
    # Cat avg = (80/100) = 0.80 → weighted = 36.00. Override ignored.
    assert earned == pytest.approx(36.00)


# --- display integration ----------------------------------------------------


def test_view_assignments_shows_manual_tag(
    conn: sqlite3.Connection,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-row contribution column for an overridden bonus shows the
    literal value with a `(manual)` tag instead of the `earned/possible`
    fraction used for algorithmic contributions."""
    class_id, cat_id = _seed_weighted_points_class(conn)
    _add_regular(conn, class_id, cat_id, "A1", earned=80, possible=100)
    _add_bonus(conn, class_id, cat_id, "Student Opinion Survey",
               earned=5, possible=5, bonus_type="overflow", override=0.72)
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assignments.view_assignments_flow(conn)
    out = capsys.readouterr().out
    # Regular row gets the standard contribution
    assert "→ 36.00/45.00" in out
    # Bonus row uses the manual tag
    assert "→ 0.72 (manual)" in out


# --- add / edit flow integration -------------------------------------------


def test_add_assignment_with_manual_override(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Walk add_assignment_flow with a bonus + manual override answer."""
    class_id, cat_id = _seed_weighted_points_class(conn)
    # name, due, pp, bonus 'y', bonus_type pick '1' (refill),
    # ADR-051 override 'y', override value '0.72',
    # pe blank, status pick '1', category pick '1', notes blank.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(
            ["EC", "2024-10-15 23:59", "5", "y", "1", "y", "0.72",
             "", "1", "1", ""]
        ),
    )
    assignments.add_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type, bonus_weight_override FROM assignments WHERE name = 'EC'"
    ).fetchone()
    assert row["is_bonus"] == 1
    assert row["bonus_type"] == "refill"
    assert row["bonus_weight_override"] == pytest.approx(0.72)


def test_edit_assignment_set_override_on_existing_bonus(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User keeps the bonus flag but adds a manual override on a row that
    didn't have one. Triggers the 'Set a manual weight override?' prompt."""
    class_id, cat_id = _seed_weighted_points_class(conn)
    # Add a regular so the picker has 2 rows (we pick the bonus by index).
    _add_regular(conn, class_id, cat_id, "A1", earned=80, possible=100)
    bonus_id = _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
                          bonus_type="overflow")
    # Inputs for edit_assignment_flow: class pick '1', assignment pick (find
    # the bonus row by name in the picker — it's ordered by due_date so
    # both rows share the same due_date here; the bonus inserts second so
    # it's option 2). Then: name keep, due keep, pp keep, pe keep,
    # change-status 'n', change-bonus-flag 'n', set-override 'y',
    # override value '0.72', notes keep.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(
            ["2",          # assignment pick (EC is the 2nd row)
             "",           # name keep
             "",           # due keep
             "",           # pp keep
             "",           # pe keep
             "n",          # change status?
             "n",          # change bonus flag?
             "y",          # set manual override?
             "0.72",       # override value
             ""],          # notes keep
        ),
    )
    assignments.edit_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type, bonus_weight_override FROM assignments WHERE id = ?",
        (bonus_id,),
    ).fetchone()
    assert row["bonus_weight_override"] == pytest.approx(0.72)


def test_edit_assignment_toggle_off_clears_override(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggling bonus OFF must clear bonus_weight_override to NULL (the
    app-layer enforcement of the 'override IS NULL when is_bonus=0' rule
    that ADR-051 documents)."""
    class_id, cat_id = _seed_weighted_points_class(conn)
    bonus_id = _add_bonus(conn, class_id, cat_id, "EC", earned=5, possible=5,
                          bonus_type="overflow", override=0.72)
    # Inputs: assignment pick '1', name keep, due keep, pp keep, pe keep,
    # change status? 'n', change bonus flag? 'y', is_bonus 'n', notes keep.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "", "", "", "", "n", "y", "n", ""]),
    )
    assignments.edit_assignment_flow(conn)
    row = conn.execute(
        "SELECT is_bonus, bonus_type, bonus_weight_override FROM assignments WHERE id = ?",
        (bonus_id,),
    ).fetchone()
    assert row["is_bonus"] == 0
    assert row["bonus_type"] is None
    assert row["bonus_weight_override"] is None

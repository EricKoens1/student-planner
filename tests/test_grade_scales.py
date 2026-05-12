"""Tests for grade-scale CRUD: add / edit (rename + entry CRUD) / delete."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, grade_scales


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


# --- add_grade_scale_flow ----------------------------------------------------

def test_add_scale_with_entries(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Happy path: name + several letter/points pairs + blank to exit.

    Per ADR-043: new scales are pre-seeded with non-GPA codes (CR / P /
    I / W / AU / NC, all NULL points). The user-entered numeric letters
    land alongside them.
    """
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(
            ["A-F with +/- (4.0)", "A+", "4.0", "A", "4.0", "A-", "3.7", ""]
        ),
    )
    grade_scales.add_grade_scale_flow(conn)
    rows = conn.execute(
        """
        SELECT e.letter, e.gpa_points
        FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = 'A-F with +/- (4.0)'
        ORDER BY e.gpa_points IS NULL, e.gpa_points DESC, e.letter
        """
    ).fetchall()
    by_letter = {r["letter"]: r["gpa_points"] for r in rows}
    # User-entered letters.
    assert by_letter["A+"] == 4.0
    assert by_letter["A"] == 4.0
    assert by_letter["A-"] == 3.7
    # Pre-seeded non-GPA codes (per ADR-043).
    for code in ("CR", "P", "I", "W", "AU", "NC"):
        assert by_letter.get(code) is None and code in by_letter


def test_add_scale_duplicate_name_warns(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default seed scale name is already taken — adding it again should warn."""
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([db.DEFAULT_GRADE_SCALE_NAME]),
    )
    grade_scales.add_grade_scale_flow(conn)
    n = conn.execute(
        "SELECT COUNT(*) FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()[0]
    assert n == 1  # still only the seeded one


def test_add_scale_duplicate_letter_warns_and_continues(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate letter in the same scale → warn, don't crash, accept next entry."""
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Test Scale", "A", "4.0", "A", "3.5", "B", "3.0", ""]),
    )
    grade_scales.add_grade_scale_flow(conn)
    # Filter to just the user-entered numeric letters; non-GPA codes are
    # pre-seeded by ADR-043 and tested separately.
    rows = conn.execute(
        """
        SELECT e.letter, e.gpa_points
        FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = 'Test Scale' AND e.gpa_points IS NOT NULL
        ORDER BY e.gpa_points DESC
        """
    ).fetchall()
    # First A (4.0) accepted; second A (3.5) rejected; B accepted.
    assert [(r["letter"], r["gpa_points"]) for r in rows] == [("A", 4.0), ("B", 3.0)]


def test_add_scale_blank_letter_exits_immediately(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Define a scale with no user-entered numeric entries.

    Per ADR-043: new scales still get the 6 non-GPA codes pre-seeded.
    Blank-letter on the first prompt skips ALL user-entered entries but
    leaves the seed intact.
    """
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["Empty Scale", ""]),
    )
    grade_scales.add_grade_scale_flow(conn)
    n_user_entries = conn.execute(
        """
        SELECT COUNT(*) FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = 'Empty Scale' AND e.gpa_points IS NOT NULL
        """
    ).fetchone()[0]
    assert n_user_entries == 0
    n_seed = conn.execute(
        """
        SELECT COUNT(*) FROM grade_scale_entries e
        JOIN grade_scales s ON e.scale_id = s.id
        WHERE s.name = 'Empty Scale' AND e.gpa_points IS NULL
        """
    ).fetchone()[0]
    assert n_seed == 6  # CR / P / I / W / AU / NC


# --- edit_grade_scale_flow ---------------------------------------------------

def _seed_scale(conn: sqlite3.Connection, name: str, entries: list[tuple[str, float]]) -> int:
    # NB: scale picker is alphabetical by name. The default seed is
    # "Straight Letters …" (S), so test names with leading "Z" reliably sort
    # after it — picking "2" always lands on the seeded test scale.
    cur = conn.execute("INSERT INTO grade_scales (name) VALUES (?)", (name,))
    scale_id = cur.lastrowid
    for letter, points in entries:
        conn.execute(
            "INSERT INTO grade_scale_entries (scale_id, letter, gpa_points) VALUES (?, ?, ?)",
            (scale_id, letter, points),
        )
    conn.commit()
    return scale_id


def test_edit_scale_rename(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    scale_id = _seed_scale(conn, "Z Old Name", [("A", 4.0), ("F", 0.0)])
    # 2 scales now: "Straight Letters" (1), "Z Old Name" (2). Pick 2 → rename → done.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "1", "New Name", "0"]),
    )
    grade_scales.edit_grade_scale_flow(conn)
    row = conn.execute(
        "SELECT name FROM grade_scales WHERE id = ?", (scale_id,)
    ).fetchone()
    assert row["name"] == "New Name"


def test_edit_scale_add_entry(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    scale_id = _seed_scale(conn, "Z Plus Minus", [("A", 4.0), ("F", 0.0)])
    # pick scale 2, "2" add entry, letter "A+", points "4.0", "0" back.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "2", "A+", "4.0", "0"]),
    )
    grade_scales.edit_grade_scale_flow(conn)
    row = conn.execute(
        "SELECT gpa_points FROM grade_scale_entries WHERE scale_id = ? AND letter = 'A+'",
        (scale_id,),
    ).fetchone()
    assert row is not None
    assert row["gpa_points"] == 4.0


def test_edit_scale_edit_entry_changes_points(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    scale_id = _seed_scale(conn, "Z X", [("A", 4.0), ("B", 3.0)])
    # pick scale 2, "3" edit entry, pick "1" (highest = A), new points "4.3", "0" back.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "3", "1", "4.3", "0"]),
    )
    grade_scales.edit_grade_scale_flow(conn)
    row = conn.execute(
        "SELECT gpa_points FROM grade_scale_entries WHERE scale_id = ? AND letter = 'A'",
        (scale_id,),
    ).fetchone()
    assert row["gpa_points"] == 4.3


def test_edit_scale_delete_entry(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    scale_id = _seed_scale(conn, "Z X", [("A", 4.0), ("B", 3.0)])
    # pick 2, "4" delete entry, pick "1" (A), confirm "y", "0" back.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "4", "1", "y", "0"]),
    )
    grade_scales.edit_grade_scale_flow(conn)
    n = conn.execute(
        "SELECT COUNT(*) FROM grade_scale_entries WHERE scale_id = ?", (scale_id,)
    ).fetchone()[0]
    assert n == 1  # only B remains


# --- delete_grade_scale_flow -------------------------------------------------

def test_delete_scale_when_unused(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    scale_id = _seed_scale(conn, "Z Unused", [("A", 4.0)])
    # pick scale 2 (seeded is 1, alphabetically), confirm "y".
    monkeypatch.setattr("builtins.input", _scripted_input(["2", "y"]))
    grade_scales.delete_grade_scale_flow(conn)
    row = conn.execute(
        "SELECT 1 FROM grade_scales WHERE id = ?", (scale_id,)
    ).fetchone()
    assert row is None


def test_delete_scale_blocked_when_in_use(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default scale is referenced by … nothing initially. Add a school that
    uses it and try to delete: should refuse with a friendly message."""
    scale_id = conn.execute(
        "SELECT id FROM grade_scales WHERE name = ?",
        (db.DEFAULT_GRADE_SCALE_NAME,),
    ).fetchone()["id"]
    conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) "
        "VALUES ('Foo', 'FOO', ?)",
        (scale_id,),
    )
    conn.commit()
    # Single scale → picker auto-skip. Confirm should never be reached.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    grade_scales.delete_grade_scale_flow(conn)
    # Scale still exists.
    row = conn.execute(
        "SELECT 1 FROM grade_scales WHERE id = ?", (scale_id,)
    ).fetchone()
    assert row is not None

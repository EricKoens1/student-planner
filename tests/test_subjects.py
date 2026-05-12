"""Tests for subjects CRUD + the inline auto-add helper."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, subjects


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int]]:
    """Connection seeded with one school."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    cur = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('Test','T',?)",
        (scale_id,),
    )
    school_id = cur.lastrowid
    c.commit()
    yield c, school_id
    c.close()


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


# --- get_or_create_subject ---------------------------------------------------

def test_get_or_create_returns_existing_id(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the subject already exists, no prompt fires; just returns the id."""
    conn, school_id = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    existing_id = cur.lastrowid
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))  # no prompts allowed
    assert subjects.get_or_create_subject(conn, school_id, "CSC") == existing_id


def test_get_or_create_creates_when_missing(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown code → user confirms inline-add → subject is inserted."""
    conn, school_id = ctx
    # Inputs: "" (default yes for "Add 'CSC'?"), then the full name.
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["", "Computer Science"])
    )
    new_id = subjects.get_or_create_subject(conn, school_id, "CSC")
    assert new_id is not None
    row = conn.execute(
        "SELECT code, name FROM subjects WHERE id = ?", (new_id,)
    ).fetchone()
    assert row["code"] == "CSC"
    assert row["name"] == "Computer Science"


def test_get_or_create_returns_none_when_user_declines(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown code → user says no to add → returns None, no row inserted."""
    conn, school_id = ctx
    monkeypatch.setattr("builtins.input", _scripted_input(["n"]))
    assert subjects.get_or_create_subject(conn, school_id, "CSC") is None
    assert conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 0


# --- pick_subject ------------------------------------------------------------

def test_pick_subject_empty_returns_none(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, school_id = ctx
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    assert subjects.pick_subject(conn, school_id) is None


def test_pick_subject_picks_one(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, school_id = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    csc_id = cur.lastrowid
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    assert subjects.pick_subject(conn, school_id) == csc_id


# --- manage_subjects_flow CRUD ----------------------------------------------

def test_add_subject_creates_row(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, school_id = ctx
    # Inputs: 1 (Add) → code → name → 0 (Back).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "MATH", "Mathematics", "0"]),
    )
    subjects.manage_subjects_flow(conn, school_id)
    row = conn.execute(
        "SELECT code, name FROM subjects WHERE school_id = ?", (school_id,)
    ).fetchone()
    assert row["code"] == "MATH"
    assert row["name"] == "Mathematics"


def test_add_duplicate_subject_warns(
    ctx: tuple[sqlite3.Connection, int],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding a duplicate code at the same school is rejected with a warning."""
    conn, school_id = ctx
    conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    conn.commit()
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "CSC", "Should Fail", "0"]),
    )
    subjects.manage_subjects_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "already exists" in out
    n = conn.execute(
        "SELECT COUNT(*) FROM subjects WHERE school_id = ?", (school_id,)
    ).fetchone()[0]
    assert n == 1


def test_edit_subject_renames(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, school_id = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    csc_id = cur.lastrowid
    conn.commit()
    # Inputs: 2 (Edit) → pick "1" (only subject) → new code blank (keep CSC) → new name "Comp. Sci." → 0.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "1", "", "Comp. Sci.", "0"]),
    )
    subjects.manage_subjects_flow(conn, school_id)
    row = conn.execute("SELECT code, name FROM subjects WHERE id = ?", (csc_id,)).fetchone()
    assert row["code"] == "CSC"
    assert row["name"] == "Comp. Sci."


def test_delete_subject_with_courses_refuses(
    ctx: tuple[sqlite3.Connection, int],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per the subjects flow: refuse to delete a subject that has courses."""
    conn, school_id = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    csc_id = cur.lastrowid
    conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '101', 'Intro', 3, 3)
        """,
        (school_id, csc_id),
    )
    conn.commit()
    # Inputs: 3 (Delete) → pick "1" (only subject) → 0 (Back).
    monkeypatch.setattr("builtins.input", _scripted_input(["3", "1", "0"]))
    subjects.manage_subjects_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "Cannot delete" in out
    # Subject still there.
    assert conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 1


def test_delete_empty_subject_succeeds(
    ctx: tuple[sqlite3.Connection, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, school_id = ctx
    conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'MATH', 'Mathematics')",
        (school_id,),
    )
    conn.commit()
    # Inputs: 3 (Delete) → "1" (only subject) → "y" (confirm) → 0 (Back).
    monkeypatch.setattr("builtins.input", _scripted_input(["3", "1", "y", "0"]))
    subjects.manage_subjects_flow(conn, school_id)
    assert conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0] == 0

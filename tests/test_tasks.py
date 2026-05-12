"""Tests for the tasks module: CRUD flows + home-screen integration."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from student_planner import db, home_screen, tasks


FIXED_NOW = datetime(2024, 10, 15, 12, 0, 0)


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


def _seed_school_and_class(conn: sqlite3.Connection) -> int:
    from tests.conftest import insert_class_with_catalog
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    school_id = conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('T', 'T', ?)",
        (scale_id,),
    ).lastrowid
    return insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 300", name="Data Structures",
        credits=3, status="in_progress", grading_mode="raw_points",
    )


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


# --- add_task_flow -----------------------------------------------------------

def test_add_general_task(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Class picker has the (general) option appended."""
    _seed_school_and_class(conn)
    conn.commit()
    # Class options: 1=[T/CSC 300] DS, 2=(general). Pick "2" for general.
    # Then name, due, status pick "1" (Not Started), notes blank.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "Submit FAFSA", "2026-05-01", "1", ""]),
    )
    tasks.add_task_flow(conn)
    row = conn.execute("SELECT class_id, name, status FROM tasks").fetchone()
    assert row["class_id"] is None
    assert row["name"] == "Submit FAFSA"
    assert row["status"] == "Not Started"


def test_add_class_tied_task(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    class_id = _seed_school_and_class(conn)
    conn.commit()
    # Pick "1" (the class), then name, due, status, notes.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "Watch lecture 3", "2024-10-20 23:59", "1", ""]),
    )
    tasks.add_task_flow(conn)
    row = conn.execute("SELECT class_id FROM tasks WHERE name = 'Watch lecture 3'").fetchone()
    assert row["class_id"] == class_id


# --- mark_task_status_flow ---------------------------------------------------

def test_mark_task_status_updates(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'X', 'Not Started', '2026-05-01T23:59:00')"
    )
    conn.commit()
    # Pick "1" (the only task), then status pick "3" (Done — per ADR-028 the
    # task picker is 3 options: Not Started / In Progress / Done).
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "3"]))
    tasks.mark_task_status_flow(conn)
    row = conn.execute("SELECT status FROM tasks WHERE name = 'X'").fetchone()
    assert row["status"] == "Done"


def test_mark_task_status_empty(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No outstanding tasks → flow exits without prompting."""
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    tasks.mark_task_status_flow(conn)


# --- edit_task_flow ----------------------------------------------------------

def test_edit_task_keeps_blank_fields(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    cur = conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Original', 'Not Started', '2026-05-01T23:59:00')"
    )
    task_id = cur.lastrowid
    conn.commit()
    # Pick "1" (only task), name blank (keep), due blank (keep), reassign "n",
    # change status "n", notes blank.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "", "", "n", "n", ""]),
    )
    tasks.edit_task_flow(conn)
    row = conn.execute(
        "SELECT name, status, class_id FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    assert row["name"] == "Original"
    assert row["status"] == "Not Started"
    assert row["class_id"] is None


def test_edit_task_reassigns_class(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    class_id = _seed_school_and_class(conn)
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'X', 'Not Started', '2026-05-01T23:59:00')"
    )
    conn.commit()
    # Pick "1" (only task), name keep, due keep, reassign "y" → pick "1" (class),
    # status keep, notes keep.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "", "", "y", "1", "n", ""]),
    )
    tasks.edit_task_flow(conn)
    row = conn.execute("SELECT class_id FROM tasks WHERE name = 'X'").fetchone()
    assert row["class_id"] == class_id


# --- delete_task_flow --------------------------------------------------------

def test_delete_task_with_confirm(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Doomed', 'Not Started', '2026-05-01T23:59:00')"
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "y"]))
    tasks.delete_task_flow(conn)
    n = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    assert n == 0


def test_delete_task_cancel(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Spared', 'Not Started', '2026-05-01T23:59:00')"
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "n"]))
    tasks.delete_task_flow(conn)
    n = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    assert n == 1


# --- delete-class cascade ---------------------------------------------------

def test_delete_class_sets_task_class_id_to_null(conn: sqlite3.Connection) -> None:
    """Schema's ON DELETE SET NULL means class deletion turns its tasks into general."""
    class_id = _seed_school_and_class(conn)
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (?, 'Lecture', 'Not Started', '2026-05-01T23:59:00')",
        (class_id,),
    )
    conn.commit()
    conn.execute("DELETE FROM classes WHERE id = ?", (class_id,))
    conn.commit()
    row = conn.execute(
        "SELECT class_id FROM tasks WHERE name = 'Lecture'"
    ).fetchone()
    assert row["class_id"] is None


# --- home screen integration ------------------------------------------------

def _add_task(conn: sqlite3.Connection, name: str, due_offset_hours: float, class_id: int | None = None) -> None:
    due = (FIXED_NOW + timedelta(hours=due_offset_hours)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) VALUES (?, ?, 'Not Started', ?)",
        (class_id, name, due),
    )
    conn.commit()


def test_home_screen_shows_overdue_general_task(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    _add_task(conn, "Late FAFSA", -24)  # general, overdue
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Overdue" in out
    assert "[task]" in out
    assert "Late FAFSA" in out


def test_home_screen_shows_class_tied_task_marker(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    class_id = _seed_school_and_class(conn)
    _add_task(conn, "Watch lecture", 12, class_id=class_id)  # ≤ 1 day bucket
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "[task | CSC 300]" in out
    assert "Watch lecture" in out


def test_home_screen_excludes_finished_tasks(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    due = (FIXED_NOW + timedelta(hours=12)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Done already', 'Done', ?)",
        (due,),
    )
    conn.commit()
    home_screen.render(conn, now=FIXED_NOW)
    out = capsys.readouterr().out
    assert "Done already" not in out
    assert "Nothing due" in out


# --- view_all_tasks ----------------------------------------------------------

def test_view_all_tasks_empty_state(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    tasks.view_all_tasks(conn)
    out = capsys.readouterr().out
    assert "No tasks yet" in out


def test_view_all_tasks_groups_by_status(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tasks across the three statuses (per ADR-028: Not Started / In Progress /
    Done) should appear under their status header."""
    conn.executemany(
        "INSERT INTO tasks (class_id, name, status, due_date) VALUES (NULL, ?, ?, ?)",
        [
            ("Plan break",   "Not Started", "2026-05-01T23:59:00"),
            ("FAFSA prep",   "In Progress", "2026-05-02T23:59:00"),
            ("Sent already", "Done",        "2026-04-15T23:59:00"),
        ],
    )
    conn.commit()
    tasks.view_all_tasks(conn)
    out = capsys.readouterr().out
    # Each status header appears.
    for header in ("Not Started", "In Progress", "Done"):
        assert header in out
    # Every task name appears (Done tasks ARE shown here, unlike Upcoming).
    for name in ("Plan break", "FAFSA prep", "Sent already"):
        assert name in out


def test_view_all_tasks_done_does_not_overdue_mark(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Done task in the past must not be flagged !OVERDUE!."""
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Old wrap', 'Done', '2000-01-01T00:00:00')"
    )
    conn.commit()
    tasks.view_all_tasks(conn)
    out = capsys.readouterr().out
    assert "Old wrap" in out
    assert "OVERDUE" not in out


def test_view_all_tasks_surfaces_notes(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """A task with non-empty notes should render an indented Notes line
    under the per-task row in `view_all_tasks`."""
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date, notes) "
        "VALUES (NULL, 'Renew library card', 'Not Started', "
        "'2026-05-01T23:59:00', 'Bring photo ID')"
    )
    conn.commit()
    tasks.view_all_tasks(conn)
    out = capsys.readouterr().out
    assert "Notes:" in out
    assert "Bring photo ID" in out


def test_view_all_tasks_omits_notes_when_empty(
    conn: sqlite3.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    """A task with NULL notes should not render a Notes line."""
    conn.execute(
        "INSERT INTO tasks (class_id, name, status, due_date) "
        "VALUES (NULL, 'Plain task', 'Not Started', '2026-05-01T23:59:00')"
    )
    conn.commit()
    tasks.view_all_tasks(conn)
    out = capsys.readouterr().out
    assert "Notes:" not in out

"""Tests for What-If grades (per ADR-050).

Coverage:
  - `class_what_if(overrides=None)` matches `class_running_grade` exactly
    across all 3 grading modes (parity).
  - Overrides drive worst / middle / best correctly in raw_points,
    weighted_equal (Eric's MATH 120 case), and weighted_points modes.
  - Replace-lowest rule re-evaluates against the override (a winning
    override on the source activates the swap; a losing override keeps
    the rule inert).
  - Override on an ungraded row promotes it to graded.
  - UI flow: refusal when no current classes / no ungraded assignments;
    happy path renders 3 scenarios + custom-score branch.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db, grades, what_if_grades
from tests.conftest import insert_class_with_catalog


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


def _seed_school(conn: sqlite3.Connection) -> int:
    scale_id = conn.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    return conn.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) "
        "VALUES ('DSU', 'DSU', ?)",
        (scale_id,),
    ).lastrowid


def _add_assignment(
    conn: sqlite3.Connection,
    *,
    class_id: int,
    name: str,
    earned: float | None,
    possible: float,
    category_id: int | None = None,
    is_bonus: int = 0,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO assignments
            (class_id, category_id, name, status, due_date,
             points_earned, points_possible, is_bonus)
        VALUES (?, ?, ?, 'Done', '2026-01-01', ?, ?, ?)
        """,
        (class_id, category_id, name, earned, possible, is_bonus),
    )
    conn.commit()
    return cur.lastrowid


def _add_category(
    conn: sqlite3.Connection, *, class_id: int, name: str, weight_percent: float
) -> int:
    cur = conn.execute(
        "INSERT INTO categories (class_id, name, weight_percent) VALUES (?, ?, ?)",
        (class_id, name, weight_percent),
    )
    conn.commit()
    return cur.lastrowid


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    yield c
    c.close()


@pytest.fixture
def school_id(conn: sqlite3.Connection) -> int:
    return _seed_school(conn)


# --- parity: empty overrides == class_running_grade --------------------------

def test_parity_raw_points(conn: sqlite3.Connection, school_id: int) -> None:
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=cid, name="A1", earned=8.0, possible=10)
    _add_assignment(conn, class_id=cid, name="A2", earned=15.0, possible=20)
    _add_assignment(conn, class_id=cid, name="A3", earned=None, possible=10)
    expected = grades.class_running_grade(conn, cid)
    assert grades.class_what_if(conn, cid, overrides=None) == expected
    assert grades.class_what_if(conn, cid, overrides={}) == expected


def test_parity_weighted_equal(conn: sqlite3.Connection, school_id: int) -> None:
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="Trig",
        grading_mode="weighted_equal",
    )
    cat = _add_category(conn, class_id=cid, name="Asn", weight_percent=100)
    _add_assignment(
        conn, class_id=cid, name="A1", earned=20.0, possible=20, category_id=cat
    )
    expected = grades.class_running_grade(conn, cid)
    assert grades.class_what_if(conn, cid, overrides=None) == expected


def test_parity_weighted_points(conn: sqlite3.Connection, school_id: int) -> None:
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 260", name="Web",
        grading_mode="weighted_points",
    )
    cat = _add_category(conn, class_id=cid, name="Asn", weight_percent=100)
    _add_assignment(
        conn, class_id=cid, name="A1", earned=18.0, possible=20, category_id=cat
    )
    expected = grades.class_running_grade(conn, cid)
    assert grades.class_what_if(conn, cid, overrides=None) == expected


# --- override math -----------------------------------------------------------

def test_override_promotes_ungraded_to_graded_raw(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """In raw_points: overriding an ungraded row should pull it into the math."""
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=cid, name="A1", earned=10.0, possible=10)
    a2 = _add_assignment(
        conn, class_id=cid, name="A2", earned=None, possible=10
    )
    # No override → only A1 counts → 100%.
    assert grades.class_what_if(conn, cid) == 1.0
    # Override A2 = 5 → (10+5)/(10+10) = 75%.
    assert grades.class_what_if(conn, cid, overrides={a2: 5.0}) == 0.75
    # Override A2 = 0 → 10/20 = 50%.
    assert grades.class_what_if(conn, cid, overrides={a2: 0.0}) == 0.5
    # Override A2 = 10 → 20/20 = 100%.
    assert grades.class_what_if(conn, cid, overrides={a2: 10.0}) == 1.0


def test_math120_three_scenarios_weighted_equal(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """Eric's actual MATH 120 case (no replace-lowest rule).

    Cats: Assignments 30%, Exams 50%, Final 20%. Mostly-perfect Assignments,
    mid-range Exams, Final ungraded. Verify the worst/middle/best cascade.
    """
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="Trig",
        grading_mode="weighted_equal",
    )
    cat_a = _add_category(
        conn, class_id=cid, name="Assignments", weight_percent=30
    )
    cat_e = _add_category(conn, class_id=cid, name="Exams", weight_percent=50)
    cat_f = _add_category(conn, class_id=cid, name="Final", weight_percent=20)
    # Assignments: two perfect 10/10 → cat_avg = 1.0 → contrib 30
    _add_assignment(
        conn, class_id=cid, name="A1", earned=10.0, possible=10, category_id=cat_a
    )
    _add_assignment(
        conn, class_id=cid, name="A2", earned=10.0, possible=10, category_id=cat_a
    )
    # Exams: 80/100 + 90/100 → cat_avg = 0.85 → contrib 42.5
    _add_assignment(
        conn, class_id=cid, name="E1", earned=80.0, possible=100, category_id=cat_e
    )
    _add_assignment(
        conn, class_id=cid, name="E2", earned=90.0, possible=100, category_id=cat_e
    )
    # Final: ungraded (the what-if target)
    final = _add_assignment(
        conn, class_id=cid, name="Final Exam", earned=None, possible=100,
        category_id=cat_f,
    )
    # Worst: Final = 0 → contrib 0 → total 30 + 42.5 + 0 = 72.5
    worst = grades.class_what_if(conn, cid, overrides={final: 0.0})
    assert worst is not None and abs(worst - 0.725) < 1e-9
    # Middle: Final = 80 → contrib 16 → total 30 + 42.5 + 16 = 88.5
    middle = grades.class_what_if(conn, cid, overrides={final: 80.0})
    assert middle is not None and abs(middle - 0.885) < 1e-9
    # Best: Final = 100 → contrib 20 → total 30 + 42.5 + 20 = 92.5
    best = grades.class_what_if(conn, cid, overrides={final: 100.0})
    assert best is not None and abs(best - 0.925) < 1e-9


def test_three_scenarios_weighted_points(
    conn: sqlite3.Connection, school_id: int
) -> None:
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="CSC 260", name="Web",
        grading_mode="weighted_points",
    )
    cat = _add_category(conn, class_id=cid, name="Asn", weight_percent=100)
    a1 = _add_assignment(
        conn, class_id=cid, name="A1", earned=20.0, possible=20, category_id=cat
    )
    a2 = _add_assignment(
        conn, class_id=cid, name="A2", earned=None, possible=20, category_id=cat
    )
    # Worst: 20/40 = 50%
    assert grades.class_what_if(conn, cid, overrides={a2: 0.0}) == 0.5
    # Middle (80% of 20 = 16): 36/40 = 90%
    assert grades.class_what_if(conn, cid, overrides={a2: 16.0}) == 0.9
    # Best: 40/40 = 100%
    assert grades.class_what_if(conn, cid, overrides={a2: 20.0}) == 1.0


# --- replace-lowest interaction ---------------------------------------------

def test_replace_lowest_rule_fires_under_override_weighted(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """The math instructor pattern: rule is "Final replaces lowest Exam."
    What-if on the Final should activate the swap when the override beats
    the current lowest exam, and stay inert when it doesn't.
    """
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="MATH 120", name="Trig",
        grading_mode="weighted_equal",
    )
    cat_e = _add_category(conn, class_id=cid, name="Exams", weight_percent=50)
    cat_f = _add_category(conn, class_id=cid, name="Final", weight_percent=50)
    # Two exams: 60% (the lowest) and 90%.
    _add_assignment(
        conn, class_id=cid, name="Exam 1", earned=60.0, possible=100,
        category_id=cat_e,
    )
    _add_assignment(
        conn, class_id=cid, name="Exam 2", earned=90.0, possible=100,
        category_id=cat_e,
    )
    final = _add_assignment(
        conn, class_id=cid, name="Final", earned=None, possible=100,
        category_id=cat_f,
    )
    # Wire the rule: source = Final, target = Exams category.
    conn.execute(
        """
        UPDATE classes SET
          replace_lowest_source_assignment_id = ?,
          replace_lowest_target_category_id = ?
        WHERE id = ?
        """,
        (final, cat_e, cid),
    )
    conn.commit()

    # Override Final = 0%: rule inert (0 ≤ 60). Exams cat_avg = (0.6+0.9)/2 = 0.75.
    # Final cat_avg = 0.0. Total = 0.5 * 0.75 + 0.5 * 0.0 = 0.375.
    worst = grades.class_what_if(conn, cid, overrides={final: 0.0})
    assert worst is not None and abs(worst - 0.375) < 1e-9

    # Override Final = 80%: rule active (80 > 60). Lowest exam (60) replaced
    # by 80. Exams cat_avg = (0.8 + 0.9) / 2 = 0.85. Final cat_avg = 0.8.
    # Total = 0.5 * 0.85 + 0.5 * 0.8 = 0.825.
    middle = grades.class_what_if(conn, cid, overrides={final: 80.0})
    assert middle is not None and abs(middle - 0.825) < 1e-9

    # Override Final = 100%: rule active. Exams = (1.0 + 0.9) / 2 = 0.95.
    # Final = 1.0. Total = 0.5 * 0.95 + 0.5 * 1.0 = 0.975.
    best = grades.class_what_if(conn, cid, overrides={final: 100.0})
    assert best is not None and abs(best - 0.975) < 1e-9


def test_replace_lowest_rule_fires_under_override_raw_points(
    conn: sqlite3.Connection, school_id: int
) -> None:
    """raw_points form: rule names a specific target assignment."""
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    target = _add_assignment(
        conn, class_id=cid, name="Quiz 1", earned=5.0, possible=10
    )
    source = _add_assignment(
        conn, class_id=cid, name="Final", earned=None, possible=10
    )
    conn.execute(
        """
        UPDATE classes SET
          replace_lowest_source_assignment_id = ?,
          replace_lowest_target_assignment_id = ?
        WHERE id = ?
        """,
        (source, target, cid),
    )
    conn.commit()

    # Override source = 0: source% (0) <= target% (50), rule inert.
    # earned = 5 (target keeps original) + 0 (source) = 5; possible = 20.
    assert grades.class_what_if(conn, cid, overrides={source: 0.0}) == 0.25
    # Override source = 10 (100%): rule active. Target's earned becomes 10.
    # Total = 10 (target swap) + 10 (source) = 20; possible = 20.
    assert grades.class_what_if(conn, cid, overrides={source: 10.0}) == 1.0


# --- UI flow tests -----------------------------------------------------------

def test_flow_refuses_when_no_current_classes(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No current classes → flow returns silently after pick_class fires."""
    # No `script` needed; pick_class's no-rows path returns None without
    # prompting. The flow should print "(No current classes.)" via pick_class
    # implementation and return.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    what_if_grades.what_if_grades_flow(conn)


def test_flow_refuses_when_no_ungraded_assignments(
    conn: sqlite3.Connection,
    school_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=cid, name="A1", earned=10.0, possible=10)
    # Only one current class → pick_class auto-skips. No more input needed.
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    what_if_grades.what_if_grades_flow(conn)


def test_flow_happy_path_renders_three_scenarios(
    conn: sqlite3.Connection,
    school_id: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """Pick the only ungraded assignment, then back out via 'back'."""
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=cid, name="A1", earned=8.0, possible=10)
    _add_assignment(conn, class_id=cid, name="Final", earned=None, possible=10)
    # Inputs: pick assignment "1" (first option), then "3" (Back) on the
    # custom/another/back menu. Class auto-picks (only one).
    monkeypatch.setattr("builtins.input", _scripted_input(["1", "3"]))
    what_if_grades.what_if_grades_flow(conn)
    out = capsys.readouterr().out
    assert "Worst" in out
    assert "Middle" in out
    assert "Best" in out
    # Worst = (8 + 0) / 20 = 40%; Best = (8 + 10) / 20 = 90%.
    assert "40.0%" in out
    assert "90.0%" in out


def test_flow_custom_score_branch(
    conn: sqlite3.Connection,
    school_id: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """After the table renders, pick 'custom', supply a score, then back."""
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=cid, name="A1", earned=8.0, possible=10)
    _add_assignment(conn, class_id=cid, name="Final", earned=None, possible=10)
    # Inputs: pick assignment "1", then "1" (custom), score "5", then "3" (back).
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "1", "5", "3"])
    )
    what_if_grades.what_if_grades_flow(conn)
    out = capsys.readouterr().out
    assert "Custom" in out
    # Custom = (8 + 5) / 20 = 65%.
    assert "65.0%" in out


def test_flow_try_another_assignment_loops_back(
    conn: sqlite3.Connection,
    school_id: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """After table 1, pick 'another' → loop back to pick another assignment.

    With two ungraded assignments, the second pass picks a different one;
    backing out from the second table ends the flow.
    """
    cid = insert_class_with_catalog(
        conn, school_id=school_id, code="HIST 101", name="Hist",
        grading_mode="raw_points",
    )
    _add_assignment(conn, class_id=cid, name="A1", earned=8.0, possible=10)
    _add_assignment(conn, class_id=cid, name="A2", earned=None, possible=10)
    _add_assignment(conn, class_id=cid, name="A3", earned=None, possible=20)
    # Inputs: pick assignment "1", then "2" (another),
    # then pick assignment "2" (the second ungraded), then "3" (back).
    monkeypatch.setattr(
        "builtins.input", _scripted_input(["1", "2", "2", "3"])
    )
    what_if_grades.what_if_grades_flow(conn)
    out = capsys.readouterr().out
    # We expect the table header to render twice (once per assignment).
    assert out.count("What if") == 2

"""Tests for the course catalog: CRUD flows + prereq/coreq tree builder.

The catalog flow is heavily interactive — these tests drive it via scripted
input and verify the resulting database state plus the JSON shapes for
prereq/coreq trees.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import course_catalog, db


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, int, dict[str, int]]]:
    """Connection seeded with one school + a few subjects + a few courses
    so prereq/coreq pickers have things to choose from."""
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    cur = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES ('DSU','DSU',?)",
        (scale_id,),
    )
    school_id = cur.lastrowid

    course_ids: dict[str, int] = {}
    cur = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'CSC', 'Computer Science')",
        (school_id,),
    )
    csc_id = cur.lastrowid
    cur = c.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'MATH', 'Mathematics')",
        (school_id,),
    )
    math_id = cur.lastrowid
    for subject_id, number, name in [
        (csc_id, "150", "Computer Science I"),
        (csc_id, "250", "Computer Science II"),
        (csc_id, "300", "Data Structures"),
        (math_id, "201", "Calculus I"),
        (math_id, "202", "Calculus II"),
    ]:
        cur = c.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name,
                 credits_min, credits_max)
            VALUES (?, ?, ?, ?, 3, 3)
            """,
            (school_id, subject_id, number, name),
        )
        course_ids[f"{('CSC' if subject_id == csc_id else 'MATH')} {number}"] = cur.lastrowid
    c.commit()
    yield c, school_id, course_ids
    c.close()


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


# --- list_catalog (browse flow per ADR-032) ---------------------------------

def test_list_catalog_empty_state(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No courses → empty-state message, no input prompts."""
    conn, school_id, _ = ctx
    conn.execute("DELETE FROM course_catalog")
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    assert "(No courses in this catalog yet.)" in out


def test_list_catalog_subject_menu_shows_only_populated(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Subject menu shows only subjects with courses. Empty subjects are hidden.
    Inputs: '0' to back out immediately."""
    conn, school_id, _ = ctx
    # Add an empty subject — should NOT appear in the browse subject menu.
    conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'PHIL', 'Philosophy')",
        (school_id,),
    )
    conn.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["0"]))
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    # CSC + MATH have courses (from the fixture); PHIL doesn't.
    assert "CSC" in out
    assert "MATH" in out
    assert "PHIL" not in out
    # Course count appears in label.
    assert "3 courses" in out  # CSC has 3 fixture courses
    assert "2 courses" in out  # MATH has 2


def test_list_catalog_navigates_subject_to_range_to_courses(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full happy-path navigation: subject → range → course list → back out."""
    conn, school_id, _ = ctx
    # Inputs: 1 (CSC) → 1 (only one populated bucket: 100-Level for CSC 150) ...
    # Wait — fixture has CSC 150, 250, 300 → buckets 100, 200, 300.
    # Pick CSC (1) → 200-Level (which is the second bucket since 100 < 200 < 300).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # subject: CSC
            "2",  # range: 200-Level (second bucket, after 100)
            "0",  # back from course list
            "0",  # back from range menu (now at subject menu)
            "0",  # back from subject menu
        ]),
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    # Range menu showed all three buckets present in CSC.
    assert "100-Level" in out
    assert "200-Level" in out
    assert "300-Level" in out
    # Course list (after picking 200-Level) showed CSC 250.
    assert "CSC 250" in out
    # And NOT CSC 150 (different bucket) or CSC 300 (different bucket).
    # Since "CSC 150" appears only once in the output (in the range-menu count
    # line — actually no, the range menu just shows bucket counts, not course
    # codes), we can assert specifically:
    csc250_pos = out.find("CSC 250")
    csc150_appears = "CSC 150" in out
    assert csc250_pos != -1
    # CSC 150 should NOT appear because we navigated to the 200-Level bucket only.
    assert not csc150_appears


def test_list_catalog_range_menu_only_shows_populated_buckets(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ENGL fixture (added inline) has only 101 + 201 + 283 + 284 → 100 + 200
    buckets present. 300/400/etc. should NOT appear."""
    conn, school_id, ids = ctx
    # Fixture's CSC has 150/250/300; let's add an ENGL subject + courses.
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ENGL', 'English')",
        (school_id,),
    )
    engl_id = cur.lastrowid
    for num in ("101", "201", "283", "284"):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, 'X', 3, 3)
            """,
            (school_id, engl_id, num),
        )
    conn.commit()

    # Subject menu order alphabetical: CSC, ENGL, MATH. ENGL is choice "2".
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["2", "0", "0"]),  # ENGL → back → back
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    # After picking ENGL we see its range menu.
    assert "100-Level" in out  # ENGL 101
    assert "200-Level" in out  # ENGL 201, 283, 284
    # Empty buckets not shown.
    assert "300-Level" not in out
    assert "400-Level" not in out


def test_list_catalog_letter_suffix_bucketed_correctly(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Course numbers like '101L' (lab suffix) bucket at the 100-level.
    Per ADR-032 the leading-digits-as-int parse strips suffixes."""
    conn, school_id, _ = ctx
    # Add PHYS subject + 185 lecture + 185L lab.
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'PHYS', 'Physics')",
        (school_id,),
    )
    phys_id = cur.lastrowid
    for num in ("185", "185L"):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, 'X', 3, 3)
            """,
            (school_id, phys_id, num),
        )
    conn.commit()

    # Subject menu order: CSC, MATH, PHYS. PHYS is choice 3.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "3",  # PHYS
            "1",  # only one bucket: 100-Level
            "0",  # back from course list
            "0",  # back from range menu
            "0",  # back from subject menu
        ]),
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    # Both 185 and 185L appear in the same bucket.
    assert "100-Level" in out
    # Both course codes show up in the leaf list.
    assert "PHYS 185" in out
    assert "PHYS 185L" in out


def test_list_catalog_four_digit_numbers_use_thousands_buckets(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """4-digit course numbers (1010 / 2200) bucket at 1000 and 2200 respectively.
    Per ADR-032 the math is `(n // 100) * 100` regardless of digit count."""
    conn, school_id, _ = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'BIO', 'Biology')",
        (school_id,),
    )
    bio_id = cur.lastrowid
    for num in ("1010", "2200"):
        conn.execute(
            """
            INSERT INTO course_catalog
                (school_id, subject_id, course_number, name, credits_min, credits_max)
            VALUES (?, ?, ?, 'X', 3, 3)
            """,
            (school_id, bio_id, num),
        )
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "0", "0"]),  # BIO is alphabetically first → back → back
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    # 1010 → 1000-Level; 2200 → 2200-Level.
    assert "1000-Level" in out
    assert "2200-Level" in out


def test_list_catalog_non_numeric_course_number_in_other_bucket(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A course_number with no leading digit (e.g., 'DEV90') appears in the
    'Other (non-numeric)' bucket so it remains reachable for repair via Edit
    Course / Delete Course. (Pre-2026-05-02 these rows were silently invisible.)"""
    conn, school_id, _ = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'TEST', 'Test')",
        (school_id,),
    )
    test_id = cur.lastrowid
    conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, 'DEV90', 'Bad number', 3, 3)
        """,
        (school_id, test_id),
    )
    conn.commit()

    # TEST is alphabetically last (CSC, MATH, TEST). Pick it, then back out.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["3", "0", "0"]),  # TEST → back from range → back from subjects
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    # The Other bucket appears at the range level instead of an empty-state warning.
    assert "Other (non-numeric)" in out
    assert "No courses with numeric course numbers" not in out


def test_list_catalog_detail_view_renders(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking a course at the leaf shows detail: name, credits, prereqs (rendered tree)."""
    import json
    conn, school_id, ids = ctx
    # Wire CSC 250 to require CSC 150 as prereq so the detail view exercises
    # the tree-render path.
    conn.execute(
        "UPDATE course_catalog SET prereqs_json = ?, description = 'Second-semester intro CS' WHERE id = ?",
        (json.dumps(ids["CSC 150"]), ids["CSC 250"]),
    )
    conn.commit()

    # Inputs: 1 (CSC) → 2 (200-Level, the second bucket) → 1 (CSC 250 — only
    # course in 200-Level) → "" (Enter past detail) → 0 (back) → 0 → 0.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "2", "1", "", "0", "0", "0"]),
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    assert "CSC 250: Computer Science II" in out
    assert "Description: Second-semester intro CS" in out
    # Prereq tree rendered using subject + course_number.
    assert "Prerequisites: CSC 150" in out
    # Coreqs none.
    assert "Corequisites: (none)" in out


def test_list_catalog_invalid_input_reprompts(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-numeric / out-of-range input at any level reprompts without crashing."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["x", "99", "0"]),  # bad → bad → back
    )
    course_catalog.list_catalog(conn, school_id)
    out = capsys.readouterr().out
    assert "(enter a number)" in out
    assert "(out of range)" in out


# --- add_course_flow with each prereq option --------------------------------

def test_add_course_no_prereqs_no_coreqs(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option 1 (None) for both prereqs and coreqs."""
    conn, school_id, _ = ctx
    # Inputs: subject "CSC" (exists, no prompt) → number "100" → name → credits "3"
    # → description blank → prereqs "1" (None) → coreqs "1" (None).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "100", "Computers and Society", "3", "",
            "1",  # prereqs: None
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json, prereqs_text, coreqs_json, coreqs_text "
        "FROM course_catalog WHERE course_number = '100'"
    ).fetchone()
    assert row is not None
    assert row["prereqs_json"] is None
    assert row["prereqs_text"] is None
    assert row["coreqs_json"] is None
    assert row["coreqs_text"] is None


def test_add_course_single_prereq(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option 2 (single course required). Stored as a bare integer id."""
    conn, school_id, ids = ctx
    csc_300 = ids["CSC 300"]
    # Inputs: CSC, "310", name, "3", "", prereqs "2" (single) →
    #   subject "1" (CSC); range "3" (300-Level — CSC has 100/200/300 buckets);
    #   course "1" (CSC 300, only course in the 300-Level bucket).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "310", "Advanced Data Structures", "3", "",
            "2",  # prereq: single course
            "1",  # subject pick: CSC
            "3",  # range pick: 300-Level
            "1",  # course pick: CSC 300 (only course in 300-Level bucket)
            "n",  # concurrent? no (per ADR-038 — bare-int form preserved)
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json FROM course_catalog WHERE course_number = '310'"
    ).fetchone()
    assert row is not None
    parsed = json.loads(row["prereqs_json"])
    assert parsed == csc_300


def test_add_course_and_group_prereq(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option 3 (multiple AND). Stored as {"and": [id, id, ...]}."""
    conn, school_id, ids = ctx
    csc_150 = ids["CSC 150"]
    csc_250 = ids["CSC 250"]
    # Inputs: CSC, "350", name, "3", "", prereqs "3" (AND group) →
    #   pick CSC 150 (subject "1" CSC, range "1" 100-Level, course "1")
    #   pick CSC 250 (subject "1" CSC, range "2" 200-Level, course "1")
    #   done (subject menu has CSC + MATH + done + cancel = 4 options; "(done)" = "3")
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "350", "Algorithms", "3", "",
            "3",  # prereqs: AND group
            "1",  # subject: CSC
            "1",  # range: 100-Level
            "1",  # course: CSC 150 (only course in 100-Level)
            "n",  # concurrent? no (per ADR-038)
            "1",  # subject: CSC again
            "2",  # range: 200-Level
            "1",  # course: CSC 250 (only course in 200-Level)
            "n",  # concurrent? no
            "3",  # done
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json FROM course_catalog WHERE course_number = '350'"
    ).fetchone()
    assert row is not None
    parsed = json.loads(row["prereqs_json"])
    assert parsed == {"and": [csc_150, csc_250]}


def test_add_course_or_group_prereq(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option 4 (multiple OR). Stored as {"or": [id, id, ...]}."""
    conn, school_id, ids = ctx
    math_201 = ids["MATH 201"]
    math_202 = ids["MATH 202"]
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "360", "Math-Heavy CS", "3", "",
            "4",  # prereqs: OR group
            "2",  # subject: MATH
            "1",  # range: 200-Level (MATH only has 200-Level)
            "1",  # course: MATH 201 (first in 200-Level bucket)
            "n",  # concurrent? no (per ADR-038)
            "2",  # subject: MATH again
            "1",  # range: 200-Level
            "1",  # course: MATH 202 (MATH 201 excluded)
            "n",  # concurrent? no
            "3",  # done
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json FROM course_catalog WHERE course_number = '360'"
    ).fetchone()
    assert row is not None
    parsed = json.loads(row["prereqs_json"])
    assert parsed == {"or": [math_201, math_202]}


def test_add_course_complex_prereq(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option 5 (complex tree). Two-level: top AND with a single course + an OR sub-group."""
    conn, school_id, ids = ctx
    csc_300 = ids["CSC 300"]
    math_201 = ids["MATH 201"]
    math_202 = ids["MATH 202"]
    # Build: CSC 300 AND (MATH 201 OR MATH 202)
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "470", "Algorithms II", "3", "",
            "5",          # prereqs: complex
            "1",          # top-level operator: AND (option 1 in pick)
            "1",          # add child: single course
            "1",          # subject: CSC
            "3",          # range: 300-Level
            "1",          # course: CSC 300 (only course in 300-Level)
            "n",          # concurrent? no (per ADR-038)
            "2",          # add child: sub-group (OR — opposite of top AND)
            "2",          # subject: MATH
            "1",          # range: 200-Level
            "1",          # course: MATH 201
            "n",          # concurrent? no
            "2",          # subject: MATH
            "1",          # range: 200-Level
            "1",          # course: MATH 202 (201 excluded)
            "n",          # concurrent? no
            "3",          # done with sub-group
            "3",          # done with top-level group
            "1",          # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json FROM course_catalog WHERE course_number = '470'"
    ).fetchone()
    assert row is not None
    parsed = json.loads(row["prereqs_json"])
    assert parsed == {
        "and": [csc_300, {"or": [math_201, math_202]}]
    }


def test_add_course_freetext_prereq(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Option 6 (free text). Stored in prereqs_text, json stays NULL."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "499", "Capstone", "3", "",
            "6",  # prereqs: free text
            "Senior standing and instructor approval",
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json, prereqs_text FROM course_catalog WHERE course_number = '499'"
    ).fetchone()
    assert row is not None
    assert row["prereqs_json"] is None
    assert row["prereqs_text"] == "Senior standing and instructor approval"


# --- concurrent prereq flag (per ADR-038) -----------------------------------

def test_add_course_single_prereq_concurrent_yes_emits_object_leaf(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per ADR-038: answering 'y' to 'concurrent OK?' produces the
    object-leaf form `{"course": id, "concurrent": true}` instead of a bare int."""
    conn, school_id, ids = ctx
    csc_300 = ids["CSC 300"]
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "311", "Concurrent OK Class", "3", "",
            "2",  # prereq: single course
            "1",  # subject: CSC
            "3",  # range: 300-Level
            "1",  # course: CSC 300 (only course in 300-Level)
            "y",  # concurrent? yes
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT prereqs_json FROM course_catalog WHERE course_number = '311'"
    ).fetchone()
    parsed = json.loads(row["prereqs_json"])
    assert parsed == {"course": csc_300, "concurrent": True}


def test_collect_ids_handles_concurrent_leaf_shape() -> None:
    """`_collect_ids` returns the course id from both bare-int and
    object-leaf forms (per ADR-038)."""
    assert course_catalog._collect_ids(42) == {42}
    assert course_catalog._collect_ids({"course": 42, "concurrent": True}) == {42}
    assert course_catalog._collect_ids({"course": 42, "concurrent": False}) == {42}
    # Mixed group: one bare int + one concurrent leaf.
    mixed = {"and": [10, {"course": 20, "concurrent": True}]}
    assert course_catalog._collect_ids(mixed) == {10, 20}


def test_render_tree_marks_concurrent_leaves(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """`_render_tree` annotates concurrent leaves with '(concurrent OK)'
    so the user can see the flag in the prereq display string."""
    conn, _, ids = ctx
    csc_300 = ids["CSC 300"]
    # Bare int — no annotation.
    assert "concurrent" not in course_catalog._render_tree(conn, csc_300)
    # Object leaf with concurrent=true → annotated.
    rendered = course_catalog._render_tree(
        conn, {"course": csc_300, "concurrent": True}
    )
    assert "(concurrent OK)" in rendered
    # Object leaf with concurrent=false → no annotation (canonical form).
    rendered_false = course_catalog._render_tree(
        conn, {"course": csc_300, "concurrent": False}
    )
    assert "(concurrent OK)" not in rendered_false


def test_add_course_variable_credits(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Variable-credit course '1-3' stored as min=1, max=3."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "CSC", "395", "Independent Study", "1-3", "",
            "1",  # prereqs: None
            "1",  # coreqs: None
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    row = conn.execute(
        "SELECT credits_min, credits_max FROM course_catalog WHERE course_number = '395'"
    ).fetchone()
    assert row["credits_min"] == 1
    assert row["credits_max"] == 3


def test_add_duplicate_course_rejected(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding (CSC, 150) again is rejected with a clear message before the
    rest of the flow walks."""
    conn, school_id, _ = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["CSC", "150"]),  # only the early prompts; flow exits.
    )
    course_catalog.add_course_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "already exists" in out


# --- coreq symmetric reverse-link -------------------------------------------

def test_coreq_reverse_link_set_on_yes(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding a single-course coreq prompts to set the reverse coreq on the
    other course; user says yes → other course gets coreqs_json pointing back."""
    conn, school_id, ids = ctx
    # Add PHYS 185 first (no coreq), then PHYS 185L with coreq pointing at 185.
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'PHYS', 'Physics')",
        (school_id,),
    )
    phys_id = cur.lastrowid
    cur = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '185', 'Astronomy', 3, 3)
        """,
        (school_id, phys_id),
    )
    phys_185 = cur.lastrowid
    conn.commit()

    # Now add PHYS 185L with PHYS 185 as coreq, then say YES to reverse-link.
    # Subject menu order: CSC (3 courses), MATH (2), PHYS (1) — alphabetical.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "PHYS", "185L", "Astronomy Lab", "1", "",
            "1",  # prereqs: None
            "2",  # coreqs: single course
            "3",  # subject: PHYS (third alphabetically: CSC, MATH, PHYS)
            "1",  # range: 100-Level (PHYS only has 100-Level)
            "1",  # course: PHYS 185 (only one in 100-Level)
            "",   # default yes for reverse-link prompt
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    new_row = conn.execute(
        "SELECT id, coreqs_json FROM course_catalog WHERE course_number = '185L'"
    ).fetchone()
    new_id = new_row["id"]
    assert json.loads(new_row["coreqs_json"]) == phys_185

    # Reverse link: PHYS 185's coreqs_json now points at the lab.
    phys_row = conn.execute(
        "SELECT coreqs_json FROM course_catalog WHERE id = ?", (phys_185,)
    ).fetchone()
    assert json.loads(phys_row["coreqs_json"]) == new_id


def test_coreq_reverse_link_skipped_on_no(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """User declines reverse-link → only the new course's coreq is set."""
    conn, school_id, ids = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'PHYS', 'Physics')",
        (school_id,),
    )
    phys_id = cur.lastrowid
    cur = conn.execute(
        """
        INSERT INTO course_catalog
            (school_id, subject_id, course_number, name, credits_min, credits_max)
        VALUES (?, ?, '185', 'Astronomy', 3, 3)
        """,
        (school_id, phys_id),
    )
    phys_185 = cur.lastrowid
    conn.commit()

    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "PHYS", "185L", "Astronomy Lab", "1", "",
            "1",  # prereqs: None
            "2",  # coreqs: single course
            "3",  # subject: PHYS (third alphabetically)
            "1",  # range: 100-Level (only bucket for PHYS)
            "1",  # course: PHYS 185 (only one in 100-Level)
            "n",  # decline reverse-link
        ]),
    )
    course_catalog.add_course_flow(conn, school_id)
    phys_row = conn.execute(
        "SELECT coreqs_json FROM course_catalog WHERE id = ?", (phys_185,)
    ).fetchone()
    assert phys_row["coreqs_json"] is None


# --- delete_course_flow -----------------------------------------------------

def test_delete_course_warns_about_referencers(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delete a course referenced as a prereq → warning lists the referencer."""
    conn, school_id, ids = ctx
    csc_150 = ids["CSC 150"]
    csc_250 = ids["CSC 250"]
    # Set CSC 250's prereq to CSC 150 directly.
    conn.execute(
        "UPDATE course_catalog SET prereqs_json = ? WHERE id = ?",
        (json.dumps(csc_150), csc_250),
    )
    conn.commit()

    # Delete CSC 150 — should warn that CSC 250 references it.
    # Subject "1" (CSC), range "1" (100-Level), course "1" (CSC 150 only one in 100-Level), "n" cancels.
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "1", "n"]),
    )
    course_catalog.delete_course_flow(conn, school_id)
    out = capsys.readouterr().out
    assert "1 other course(s) reference" in out
    assert "CSC 250" in out
    # Cancelled — CSC 150 still there.
    assert conn.execute(
        "SELECT COUNT(*) FROM course_catalog WHERE id = ?", (csc_150,)
    ).fetchone()[0] == 1


def test_delete_course_succeeds(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delete an unreferenced course — succeeds with confirmation."""
    conn, school_id, ids = ctx
    csc_150 = ids["CSC 150"]
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input(["1", "1", "1", "y"]),  # subject CSC, range 100-Level, course CSC 150, confirm yes
    )
    course_catalog.delete_course_flow(conn, school_id)
    assert conn.execute(
        "SELECT COUNT(*) FROM course_catalog WHERE id = ?", (csc_150,)
    ).fetchone()[0] == 0


# --- _pick_course_for_requirement: Subject → Range → Course step (ADR-032 mirror) ---

def test_pick_course_for_requirement_renders_range_menu(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The picker shows a Range menu between Subject and Course, mirroring
    `list_catalog`. CSC has 100/200/300 buckets in the fixture; all three
    must appear with their counts."""
    conn, school_id, ids = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # subject: CSC
            "1",  # range: 100-Level
            "1",  # course: CSC 150 (only course in 100-Level)
        ]),
    )
    result = course_catalog._pick_course_for_requirement(
        conn, school_id, exclude_course_id=None
    )
    assert result == ids["CSC 150"]
    out = capsys.readouterr().out
    # Range menu rendered with all three populated buckets.
    assert "CSC — Range" in out
    assert "100-Level" in out
    assert "200-Level" in out
    assert "300-Level" in out


def test_pick_course_for_requirement_back_from_range_returns_to_subject(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Picking (back) from the range menu returns the user to the subject
    menu so they can pick a different subject."""
    conn, school_id, ids = ctx
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # subject: CSC (3 buckets — 100/200/300, then "(back)" = 4)
            "4",  # back from range menu
            "2",  # subject: MATH (only 200-Level bucket)
            "1",  # range: 200-Level
            "1",  # course: MATH 201 (first in 200-Level)
        ]),
    )
    result = course_catalog._pick_course_for_requirement(
        conn, school_id, exclude_course_id=None
    )
    assert result == ids["MATH 201"]


def test_pick_course_for_requirement_empty_bucket_loops_back_to_range(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If every course in a bucket is already-picked, the picker warns and
    loops back to the range menu so the user can try a different bucket."""
    conn, school_id, ids = ctx
    # Already-pick CSC 150 (the only course in CSC's 100-Level bucket).
    monkeypatch.setattr(
        "builtins.input",
        _scripted_input([
            "1",  # subject: CSC
            "1",  # range: 100-Level (now empty after exclusion)
            "2",  # range: 200-Level (after warning + loop back)
            "1",  # course: CSC 250 (only course in 200-Level)
        ]),
    )
    result = course_catalog._pick_course_for_requirement(
        conn, school_id, exclude_course_id=None,
        already_picked=[ids["CSC 150"]],
    )
    assert result == ids["CSC 250"]
    out = capsys.readouterr().out
    assert "No courses available in that range" in out


# --- ADR-050 (course-number validation + Other bucket) ---------------------

def test_looks_like_course_number_accepts_normal() -> None:
    assert course_catalog._looks_like_course_number("101")
    assert course_catalog._looks_like_course_number("101L")
    assert course_catalog._looks_like_course_number("260W")
    assert course_catalog._looks_like_course_number("1010")
    assert course_catalog._looks_like_course_number("431")


def test_looks_like_course_number_rejects_no_digits() -> None:
    # The CSC 260 / ACCT 431 bug: typed the course name into the number prompt.
    assert not course_catalog._looks_like_course_number("Advanced Income Tax")
    assert not course_catalog._looks_like_course_number("Calculus")


def test_looks_like_course_number_rejects_too_long() -> None:
    # Even with digits, a >6-char input is almost certainly the user typing
    # something that isn't a course number.
    assert not course_catalog._looks_like_course_number("CSC 101 - Intro")
    assert not course_catalog._looks_like_course_number("100Lab1A")  # 8 chars


def test_looks_like_course_number_edge_lengths() -> None:
    # Boundary: 6 chars accepted, 7 rejected.
    assert course_catalog._looks_like_course_number("123456")
    assert not course_catalog._looks_like_course_number("1234567")


def test_prompt_course_number_accepts_good_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A normal-looking course number passes through without a confirmation prompt."""
    inputs = iter(["431"])
    monkeypatch.setattr("builtins.input", lambda *_: next(inputs))
    result = course_catalog.prompt_course_number()
    assert result == "431"


def test_prompt_course_number_warns_then_accepts_on_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Suspicious input triggers the warn-and-confirm gate; user types 'y' to override."""
    inputs = iter(["DEV-90", "y"])
    monkeypatch.setattr("builtins.input", lambda *_: next(inputs))
    # 'DEV-90' has digits but is 6 chars — actually passes! Use an 8-char with digits instead.
    inputs = iter(["LONG123456", "y"])
    monkeypatch.setattr("builtins.input", lambda *_: next(inputs))
    result = course_catalog.prompt_course_number()
    assert result == "LONG123456"


def test_prompt_course_number_warns_then_re_prompts_on_decline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Suspicious input → user declines → re-prompted → next input accepted."""
    inputs = iter(["Advanced Income Tax", "n", "431"])
    monkeypatch.setattr("builtins.input", lambda *_: next(inputs))
    result = course_catalog.prompt_course_number()
    assert result == "431"


def test_fetch_populated_ranges_includes_other_bucket(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """A subject with a non-numeric course_number gets an Other bucket."""
    conn, school_id, _ = ctx
    # Insert a deliberately-broken row mirroring Eric's ACCT mistake.
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ACCT', 'Accounting')",
        (school_id,),
    )
    acct_id = cur.lastrowid
    conn.execute(
        """INSERT INTO course_catalog
           (school_id, subject_id, course_number, name, credits_min, credits_max)
           VALUES (?, ?, '210', 'Principles of Accounting I', 3, 3)""",
        (school_id, acct_id),
    )
    conn.execute(
        """INSERT INTO course_catalog
           (school_id, subject_id, course_number, name, credits_min, credits_max)
           VALUES (?, ?, 'Advanced Income Tax', 'Advanced Income Tax', 3, 3)""",
        (school_id, acct_id),
    )
    conn.commit()

    buckets = course_catalog._fetch_populated_ranges(conn, acct_id)
    bucket_values = [b["bucket"] for b in buckets]
    # Numeric bucket comes first, OTHER appended last.
    assert bucket_values == [200, course_catalog.OTHER_BUCKET]
    other = next(b for b in buckets if b["bucket"] == course_catalog.OTHER_BUCKET)
    assert other["n"] == 1


def test_fetch_courses_in_range_with_other_bucket(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """Querying with OTHER_BUCKET returns only the non-numeric rows."""
    conn, school_id, _ = ctx
    cur = conn.execute(
        "INSERT INTO subjects (school_id, code, name) VALUES (?, 'ACCT', 'Accounting')",
        (school_id,),
    )
    acct_id = cur.lastrowid
    conn.execute(
        """INSERT INTO course_catalog
           (school_id, subject_id, course_number, name, credits_min, credits_max)
           VALUES (?, ?, '210', 'Principles of Accounting I', 3, 3)""",
        (school_id, acct_id),
    )
    conn.execute(
        """INSERT INTO course_catalog
           (school_id, subject_id, course_number, name, credits_min, credits_max)
           VALUES (?, ?, 'Advanced Income Tax', 'Advanced Income Tax', 3, 3)""",
        (school_id, acct_id),
    )
    conn.execute(
        """INSERT INTO course_catalog
           (school_id, subject_id, course_number, name, credits_min, credits_max)
           VALUES (?, ?, 'Bad Name', 'Bad Name', 3, 3)""",
        (school_id, acct_id),
    )
    conn.commit()

    rows = course_catalog._fetch_courses_in_range(
        conn, acct_id, course_catalog.OTHER_BUCKET
    )
    course_numbers = [r["course_number"] for r in rows]
    # Both broken rows surfaced, sorted alphabetically by course_number.
    assert course_numbers == ["Advanced Income Tax", "Bad Name"]


def test_fetch_courses_in_range_numeric_unaffected_by_other_bucket(
    ctx: tuple[sqlite3.Connection, int, dict[str, int]],
) -> None:
    """A numeric-bucket query still returns only the numeric rows in that bucket,
    even when non-numeric rows exist alongside."""
    conn, school_id, course_ids = ctx
    # Add a non-numeric row to CSC alongside the existing 150/250/300.
    cur = conn.execute(
        "SELECT id FROM subjects WHERE school_id = ? AND code = 'CSC'",
        (school_id,),
    )
    csc_id = cur.fetchone()["id"]
    conn.execute(
        """INSERT INTO course_catalog
           (school_id, subject_id, course_number, name, credits_min, credits_max)
           VALUES (?, ?, 'Some Typo', 'Some Typo', 3, 3)""",
        (school_id, csc_id),
    )
    conn.commit()

    # 200-bucket should only have CSC 250 (numeric); not the typo row.
    rows = course_catalog._fetch_courses_in_range(conn, csc_id, 200)
    assert [r["course_number"] for r in rows] == ["250"]


def test_format_bucket_label() -> None:
    assert course_catalog._format_bucket_label(100) == "100-Level"
    assert course_catalog._format_bucket_label(200) == "200-Level"
    assert (
        course_catalog._format_bucket_label(course_catalog.OTHER_BUCKET)
        == "Other (non-numeric)"
    )

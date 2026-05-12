"""Tests for the program audit view flows (per ADR-045 + ADR-048).

Coverage of:
  - `audit_assigned_programs_view` refusal-when-empty + happy-path
    rendering with mixed-status classes; "additional courses needed"
    dedup footer.
  - Type-based grouping (major / specialization / minor / certification
    / gen_ed / other) in picker labels and the all-combined section
    headers, per ADR-048 § Locked answers Q1.
  - Specialization-requirement rendering for majors with
    `requires_specialization=1` (missing / unsatisfied / satisfied).
  - `whatif_program_view` filters program picker to current school
    only; cross-program "also satisfies" annotation appears for an
    assigned-program overlap; deduplicated unsatisfied courses footer.
  - What-if respects the consumption set from currently-assigned
    programs (per ADR-048 Q4) and surfaces a header note.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from student_planner import db
from student_planner.audit import (
    audit_assigned_programs_view,
    whatif_program_view,
)
from tests.conftest import insert_class_with_catalog


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


@pytest.fixture
def ctx(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, dict[str, int]]]:
    """Two schools + three programs at DSU + one program at STC.

    DSU current school. BS-CS at DSU has CSC 100 + CSC 200 as required
    (type=major); Networking Minor at DSU also requires CSC 100
    (cross-program overlap; type=minor). STC has its own welding cert
    (type=certification), only visible to what-if when current school
    changes (it shouldn't appear under DSU's what-if picker).

    Per ADR-048: every program declares its `type` explicitly.
    """
    c = db.connect(tmp_path / "t.db")
    db.initialize(c)
    scale_id = c.execute("SELECT id FROM grade_scales LIMIT 1").fetchone()["id"]
    dsu = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('DSU', 'DSU', ?, 'C')",
        (scale_id,),
    ).lastrowid
    stc = c.execute(
        "INSERT INTO schools (name, abbreviation, grade_scale_id, passing_grade) "
        "VALUES ('STC', 'STC', ?, 'C')",
        (scale_id,),
    ).lastrowid
    c.execute(
        """
        INSERT INTO student_info (id, name, email, student_id, current_school_id)
        VALUES (1, 'Eric', 'e@e.com', 'EE', ?)
        """,
        (dsu,),
    )

    def add_course(school_id: int, subj_code: str, num: str, name: str,
                   cmin: int = 3, cmax: int = 3) -> int:
        subj = c.execute(
            "SELECT id FROM subjects WHERE school_id = ? AND code = ?",
            (school_id, subj_code),
        ).fetchone()
        if subj is None:
            sid = c.execute(
                "INSERT INTO subjects (school_id, code, name) VALUES (?, ?, ?)",
                (school_id, subj_code, subj_code),
            ).lastrowid
        else:
            sid = subj["id"]
        return c.execute(
            "INSERT INTO course_catalog "
            "(school_id, subject_id, course_number, name, credits_min, credits_max) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (school_id, sid, num, name, cmin, cmax),
        ).lastrowid

    csc100 = add_course(dsu, "CSC", "100", "Intro CS")
    csc200 = add_course(dsu, "CSC", "200", "CS II")
    csc320 = add_course(dsu, "CSC", "320", "Networking")
    welding = add_course(stc, "WCAE", "1002", "Welding Basics", cmin=2, cmax=2)

    bscs = c.execute(
        "INSERT INTO programs (school_id, name, type) VALUES (?, 'BS-CS', 'major')",
        (dsu,),
    ).lastrowid
    g_core = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'Core', 1, 'all')",
        (bscs,),
    ).lastrowid
    for cid in (csc100, csc200):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_core, cid),
        )

    networking = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'Networking Minor', 'minor')",
        (dsu,),
    ).lastrowid
    g_net = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'Net Core', 1, 'all')",
        (networking,),
    ).lastrowid
    for cid in (csc100, csc320):
        c.execute(
            "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
            (g_net, cid),
        )

    welding_cert = c.execute(
        "INSERT INTO programs (school_id, name, type) "
        "VALUES (?, 'Welding Cert', 'certification')",
        (stc,),
    ).lastrowid
    g_w = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'Welding Core', 1, 'all')",
        (welding_cert,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_w, welding),
    )

    c.commit()
    yield c, {
        "dsu": dsu,
        "stc": stc,
        "bscs": bscs,
        "networking": networking,
        "welding_cert": welding_cert,
        "csc100": csc100,
        "csc200": csc200,
        "csc320": csc320,
        "welding": welding,
    }
    c.close()


# --- audit_assigned_programs_view -------------------------------------------


def test_audit_assigned_view_refuses_when_empty(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    c, _ = ctx
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "No programs assigned" in out
    assert "Manage Assigned Programs" in out


def test_audit_assigned_view_renders_single_program_skips_picker(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """With exactly one assigned program, the picker is skipped and the
    audit is rendered directly. Mixed-status classes show appropriate
    markers (per ADR-045 user ruling #3)."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 200", name="CS II",
        status="in_progress",
        semester_year=2025, semester_season="Spring",
    )
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "BS-CS" in out
    assert "(in progress)" in out
    assert "grade A" in out
    # Single program → no picker prompt fired.
    assert "Program to audit" not in out
    # Both options satisfied → no additional-courses footer.
    assert "Additional courses needed" not in out
    # Per ADR-048: program header surfaces type label.
    assert "[Major]" in out


def test_audit_assigned_view_additional_courses_footer_dedup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Both BS-CS and Networking require CSC 100; with neither taken,
    the combined footer should list it once. With 2+ programs assigned,
    the picker fires — pick option 1 ('All assigned programs')."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["networking"],),
    )
    c.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "Additional courses needed across assigned programs" in out
    # CSC 100 should appear in the footer exactly once even though it's
    # missing from both programs.
    footer_index = out.find("Additional courses needed across assigned programs")
    footer = out[footer_index:]
    assert footer.count("CSC 100") == 1


def test_audit_assigned_view_satisfied_group_hides_alternatives(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When a group is satisfied, only the satisfying class(es) should
    render — the long list of unsatisfied alternatives is noise once
    the requirement is met. (Eric's live-test feedback after ADR-046.)"""
    c, ids = ctx
    # Make BS-CS Core a `choose 1 course` instead of `all` so satisfaction
    # leaves alternatives behind.
    c.execute(
        "UPDATE requirement_groups SET rule_kind='choose_n_courses', rule_n=1 "
        "WHERE program_id=? AND name='Core'",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    # The satisfying class shows.
    assert "CSC 100" in out
    assert "grade A" in out
    # The alternative (CSC 200) is hidden because the group is satisfied.
    assert "CSC 200" not in out


def test_audit_assigned_view_unsatisfied_group_shows_all_options(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Unsatisfied groups must still list all options — the user needs
    to see what would satisfy the requirement."""
    c, ids = ctx
    c.execute(
        "UPDATE requirement_groups SET rule_kind='choose_n_courses', rule_n=1 "
        "WHERE program_id=? AND name='Core'",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    # No class taken — group is unsatisfied.
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    # Both options visible because the user hasn't satisfied the group yet.
    assert "CSC 100" in out
    assert "CSC 200" in out


def test_audit_assigned_view_renders_reassigned_annotation(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-046: when a class satisfies an option in two groups but
    is allocated to only one, the other group's option line should
    render with an '(also taken — counted toward Group X)' note so the
    user understands why ✗ shows for a class they actually took."""
    c, ids = ctx
    # Add a second group to BS-CS that ALSO has CSC 100 as an option.
    g_extra = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind, rule_n) "
        "VALUES (?, 'Sample Group', 2, 'choose_n_courses', 1)",
        (ids["bscs"],),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_extra, ids["csc100"]),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    # Annotation appears for the reassigned group's CSC 100 option.
    assert "also taken" in out


def test_audit_assigned_view_picker_fires_with_multiple_programs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """With 2+ programs assigned, the picker should fire and rendering
    only the picked program (not all of them) — i.e., picking BS-CS
    should not output Networking's group header."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["networking"],),
    )
    c.commit()
    # Options: 1=All combined, 2=BS-CS (Major), 3=Networking Minor (Minor).
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "Program to audit" in out
    assert "BS-CS" in out
    # Networking's "Net Core" group should not appear in single-program output.
    assert "Net Core" not in out
    # Single-program render uses the per-program footer header.
    if "Additional courses needed" in out:
        assert "for this program" in out


def test_audit_assigned_view_picker_groups_by_type(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048: picker labels carry the type label so the user can
    see at-a-glance what each program is."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["networking"],),
    )
    c.commit()
    # Bail out of the picker without picking anything (return None).
    # prompt_pick re-prompts on invalid input but accepts the
    # cancel-via-EOF path through our scripted input. Use option 1
    # (combined) just to exit cleanly.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "[Major]" in out
    assert "[Minor]" in out


def test_audit_assigned_view_combined_sections_use_type_labels(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """All-combined view uses type-based section headers (=== Majors ===,
    === Minors ===) per ADR-048."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["networking"],),
    )
    c.commit()
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "=== Majors ===" in out
    assert "=== Minors ===" in out
    # Render order: Majors before Minors (specializations would land
    # between them when present).
    assert out.index("=== Majors ===") < out.index("=== Minors ===")


def test_audit_assigned_view_specialization_section_with_parent(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Specializations render in their own section between Majors and
    Minors, with parent-major name annotated in the picker label."""
    c, ids = ctx
    # Add a CS-AI specialization that points at BS-CS.
    spec_id = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS – AI', 'specialization', ?)",
        (ids["dsu"], ids["bscs"]),
    ).lastrowid
    g_spec = c.execute(
        "INSERT INTO requirement_groups (program_id, name, display_order, rule_kind) "
        "VALUES (?, 'AI Core', 1, 'all')",
        (spec_id,),
    ).lastrowid
    c.execute(
        "INSERT INTO requirement_options (group_id, course_id) VALUES (?, ?)",
        (g_spec, ids["csc320"]),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (spec_id,),
    )
    c.commit()
    # Combined view renders both sections in canonical order.
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "=== Majors ===" in out
    assert "=== Specializations ===" in out
    # Specialization section appears after Majors.
    assert out.index("=== Majors ===") < out.index("=== Specializations ===")
    # Picker label for the spec annotates the parent name.
    assert "(of BS-CS)" in out


def test_audit_assigned_view_requires_specialization_missing(
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When a major has `requires_specialization=1` and no spec is
    assigned, the audit surfaces a 'no specialization assigned' warning
    in the program header."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET requires_specialization = 1 WHERE id = ?",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "Requires specialization" in out
    assert "no specialization assigned" in out


def test_audit_assigned_view_requires_specialization_satisfied(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When a satisfied spec is assigned to a `requires_specialization`
    major, the spec line shows ✓ + spec name. The major's composed
    fully-satisfied includes the spec."""
    c, ids = ctx
    c.execute(
        "UPDATE programs SET requires_specialization = 1 WHERE id = ?",
        (ids["bscs"],),
    )
    spec_id = c.execute(
        "INSERT INTO programs (school_id, name, type, parent_program_id) "
        "VALUES (?, 'CS – AI', 'specialization', ?)",
        (ids["dsu"], ids["bscs"]),
    ).lastrowid
    # Empty spec → vacuously satisfied (no groups → fully_satisfied=True).
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (spec_id,),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 200", name="CS II",
        status="completed", final_grade="A",
        semester_year=2025, semester_season="Spring",
    )
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    audit_assigned_programs_view(c)
    out = capsys.readouterr().out
    assert "Requires specialization" in out
    # The major's spec line shows the assigned spec name with ✓.
    bscs_section = out[out.find("Program: BS-CS"):]
    bscs_section = bscs_section[:bscs_section.find("Program: CS – AI")] if "Program: CS – AI" in bscs_section else bscs_section
    assert "CS – AI" in bscs_section
    assert "✓" in bscs_section


# --- whatif_program_view ---------------------------------------------------


def test_whatif_view_picker_filters_to_current_school(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Current school is DSU. The picker should show DSU programs only
    (BS-CS, Networking Minor) — STC's Welding Cert must NOT appear."""
    c, ids = ctx
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    whatif_program_view(c)
    out = capsys.readouterr().out
    assert "BS-CS" in out or "Networking" in out
    assert "Welding Cert" not in out


def test_whatif_view_cross_program_annotation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Assign BS-CS, then run what-if on Networking Minor. CSC 100 (a
    Networking option) should be annotated `also satisfies BS-CS`."""
    c, ids = ctx
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    # Programs at DSU (alphabetical): BS-CS (1), Networking Minor (2).
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    whatif_program_view(c)
    out = capsys.readouterr().out
    assert "Networking Minor" in out
    assert "also satisfies BS-CS" in out


def test_whatif_view_unsatisfied_footer_dedup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Run what-if on BS-CS with nothing taken. Footer should list both
    CSC 100 and CSC 200 (each exactly once)."""
    c, ids = ctx
    # Programs at DSU: BS-CS (1), Networking Minor (2).
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    whatif_program_view(c)
    out = capsys.readouterr().out
    assert "Additional courses needed if you pursue this program" in out
    footer = out[out.find("Additional courses needed if you pursue this program"):]
    assert footer.count("CSC 100") == 1
    assert footer.count("CSC 200") == 1


def test_whatif_view_no_programs_at_current_school(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Drop both DSU programs → what-if should refuse cleanly."""
    c, ids = ctx
    c.execute("DELETE FROM programs WHERE school_id = ?", (ids["dsu"],))
    c.commit()
    monkeypatch.setattr("builtins.input", _scripted_input([]))
    whatif_program_view(c)
    out = capsys.readouterr().out
    assert "No programs defined for DSU" in out


def test_whatif_view_consumption_header_note_when_assigned(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """Per ADR-048 Q4: when an assigned program has consumed classes,
    the what-if view surfaces a header note explaining that the
    consumed set is excluded from this audit."""
    c, ids = ctx
    # Repurpose BS-CS as a gen_ed-typed program so its non-shareable
    # classes (CSC 100, CSC 200) get into the consumed set. Update the
    # program's group to choose_n_courses=1 so a single completed class
    # makes the gen_ed claim CSC 100.
    c.execute("UPDATE programs SET type='gen_ed' WHERE id=?", (ids["bscs"],))
    c.execute(
        "UPDATE requirement_groups SET rule_kind='choose_n_courses', rule_n=1 "
        "WHERE program_id=? AND name='Core'",
        (ids["bscs"],),
    )
    c.execute(
        "INSERT INTO student_programs (program_id) VALUES (?)",
        (ids["bscs"],),
    )
    c.commit()
    insert_class_with_catalog(
        c, school_id=ids["dsu"], code="CSC 100", name="Intro CS",
        status="completed", final_grade="A",
        semester_year=2024, semester_season="Fall",
    )
    # What-if on Networking Minor (option 1 since BS-CS is now hidden
    # from picker? actually no — picker shows ALL DSU programs. Programs
    # at DSU alphabetically: BS-CS (1), Networking Minor (2)).
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    whatif_program_view(c)
    out = capsys.readouterr().out
    assert "classes already consumed by your assigned programs" in out


def test_whatif_view_no_consumption_note_when_nothing_assigned(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    ctx: tuple[sqlite3.Connection, dict[str, int]],
) -> None:
    """When no programs are assigned, the consumption-note line does
    NOT appear — there's nothing to note."""
    c, _ = ctx
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    whatif_program_view(c)
    out = capsys.readouterr().out
    assert "classes already consumed" not in out

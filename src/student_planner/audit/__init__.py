"""Audit package — prereq audit (ADR-039) and program audit (ADR-045).

Both audits compose existing pieces (catalog-classes link per ADR-034,
cross-school transfer-credit equivalence per ADR-040, school-level
passing-grade threshold per ADR-039, non-GPA codes per ADR-043) but
walk different graphs:

- `prereq` — walks catalog prereq trees for Planned/Registered/Current
  classes against the user's transcript-of-record.
- `program` — walks `requirement_groups` / `requirement_options` for
  programs the student has assigned (or any program at the user's
  current school in the what-if flow).

Public API is re-exported here so both internal callers and tests can
keep using `from student_planner.audit import <name>` regardless of
which submodule the function lives in.
"""
from student_planner.audit.prereq import (
    _class_satisfies_prereq,
    _grade_satisfies_threshold,
    _semester_before,
    _semester_same,
    add_class_warn_if_prereqs_missing,
    audit_plan_view,
    evaluate_prereqs,
)
from student_planner.audit.program import (
    audit_assigned_programs_view,
    compute_consumed_class_ids,
    evaluate_assigned_programs,
    evaluate_program,
    whatif_program_view,
)

__all__ = [
    "add_class_warn_if_prereqs_missing",
    "audit_assigned_programs_view",
    "audit_plan_view",
    "compute_consumed_class_ids",
    "evaluate_assigned_programs",
    "evaluate_prereqs",
    "evaluate_program",
    "whatif_program_view",
]

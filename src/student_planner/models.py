"""Enums and dataclasses mirroring the SQLite schema in db.py.

Only enums are defined for now — dataclasses will be added as flows that need them
are built (add-class, add-assignment, etc.).
"""
from __future__ import annotations

from enum import Enum


class AssignmentStatus(str, Enum):
    NOT_STARTED = "Not Started"
    IN_PROGRESS = "In Progress"
    DRAFTED = "Drafted"
    SUBMITTED = "Submitted"
    DONE = "Done"


class TaskStatus(str, Enum):
    """Tasks have a narrower lifecycle than assignments — todo-shaped, not
    assignment-shaped. Per ADR-028, no `Drafted` / `Submitted` states.
    Supersedes ADR-023's "tasks share the assignment status enum" decision.
    """
    NOT_STARTED = "Not Started"
    IN_PROGRESS = "In Progress"
    DONE = "Done"


class ClassStatus(str, Enum):
    # Future-semester statuses, per ADR-036. Both require semester_year +
    # semester_season to be NOT NULL (enforced by table-level CHECK).
    PLANNED = "planned"
    REGISTERED = "registered"
    # Existing lifecycle statuses.
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    WITHDRAWN = "withdrawn"
    DROPPED = "dropped"

    @classmethod
    def future_values(cls) -> set[str]:
        """Statuses for classes that haven't started yet (Planned + Registered).
        Excluded from grade math, GPA, the in-flight home-screen counts, and
        the in_progress-only pickers used by assignment flows."""
        return {cls.PLANNED.value, cls.REGISTERED.value}

    @classmethod
    def past_values(cls) -> set[str]:
        """Statuses for classes that have ended (Completed + Withdrawn + Dropped).
        Used by Past Classes display + repeat-eligible filter."""
        return {cls.COMPLETED.value, cls.WITHDRAWN.value, cls.DROPPED.value}


class GradingMode(str, Enum):
    RAW_POINTS = "raw_points"
    # Each assignment in a category contributes equally to the category average,
    # regardless of point value. Per ADR-018.
    WEIGHTED_EQUAL = "weighted_equal"
    # Category average is sum(earned)/sum(possible) across all assignments in
    # the category. Per ADR-018.
    WEIGHTED_POINTS = "weighted_points"

    @classmethod
    def weighted_values(cls) -> set[str]:
        """Set of grading_mode strings that imply category-based grading."""
        return {cls.WEIGHTED_EQUAL.value, cls.WEIGHTED_POINTS.value}


class EducationStatus(str, Enum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"

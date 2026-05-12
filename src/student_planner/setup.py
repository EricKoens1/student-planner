"""First-launch setup flow.

Runs once when student_info is empty. Collects name, email, student_id, current
school, and current degree, then writes them in a single transaction.
"""
from __future__ import annotations

import sqlite3

from color_logger import log

from student_planner._prompt import prompt_required
from student_planner.db import DEFAULT_GRADE_SCALE_NAME
from student_planner.models import EducationStatus


def is_setup_complete(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM student_info WHERE id = 1").fetchone()
    return row is not None


def run_initial_setup(conn: sqlite3.Connection) -> None:
    log("Entering run_initial_setup", "tracking")
    log("===== Student Planner — First-Time Setup =====", "ui")
    print()
    log("Let's get you set up. A few questions:", "info")
    print()

    name = prompt_required("Your full name")
    email = prompt_required("Your email address")
    student_id = prompt_required("Your student ID (at your current school)")

    print()
    log("--- Your current school ---", "ui")
    school_name = prompt_required("School full name (e.g. 'Dakota State University')")
    school_abbr = prompt_required("Abbreviation (e.g. 'DSU')").upper()

    print()
    log("--- Your current degree program ---", "ui")
    degree_title = prompt_required("Degree title (e.g. 'BS Computer Science')")
    start_date = prompt_required("Start (e.g. 'Fall 2023')")

    with conn:
        scale_row = conn.execute(
            "SELECT id FROM grade_scales WHERE name = ?",
            (DEFAULT_GRADE_SCALE_NAME,),
        ).fetchone()
        if scale_row is None:
            raise RuntimeError(
                "Default grade scale missing — did db.initialize() run?"
            )
        scale_id = scale_row["id"]

        cur = conn.execute(
            "INSERT INTO schools (name, abbreviation, grade_scale_id) VALUES (?, ?, ?)",
            (school_name, school_abbr, scale_id),
        )
        school_id = cur.lastrowid

        conn.execute(
            "INSERT INTO student_info (id, name, email, student_id, current_school_id) "
            "VALUES (1, ?, ?, ?, ?)",
            (name, email, student_id, school_id),
        )

        conn.execute(
            "INSERT INTO education_history (school_id, degree_title, start_date, status) "
            "VALUES (?, ?, ?, ?)",
            (school_id, degree_title, start_date, EducationStatus.IN_PROGRESS.value),
        )

    log(f"Setup committed: school_id={school_id}, student_info, education_history", "debug")
    print()
    log(f"Welcome, {name}! Setup complete.", "success")
    print()

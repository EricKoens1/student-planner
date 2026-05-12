"""CLI entry point for student-planner.

Run via `student-planner` (after `pip install -e .`) or `python -m student_planner`.
"""
from __future__ import annotations

import argparse

from color_logger import log
from color_logger.cli import add_logger_args, apply_logger_args
from platformdirs import user_log_dir

from student_planner import db, menu
from student_planner.setup import is_setup_complete, run_initial_setup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="student-planner")
    add_logger_args(parser)
    args = parser.parse_args(argv)
    if args.log_dir is None:
        args.log_dir = user_log_dir("student-planner")
    apply_logger_args(args, app_name="student-planner")

    log("Student Planner starting", "startup")

    conn = db.connect()
    db.initialize(conn)

    if not is_setup_complete(conn):
        run_initial_setup(conn)

    menu.run(conn)
    log("Student Planner exiting", "shutdown")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Interactive menu loop.

Structure defined in PROJECT.md § Menu Structure.
"""
from __future__ import annotations

import sqlite3

from color_logger import log, log_input

from student_planner import home_screen
from student_planner.assignments import (
    add_assignment_flow,
    add_grade_flow,
    delete_assignment_flow,
    edit_assignment_flow,
    mark_status_flow,
    upcoming_assignments_view,
    view_assignments_flow,
    view_submitted_assignments,
)
from student_planner.categories import manage_categories_flow
from student_planner.classes import (
    add_class_flow,
    delete_class_flow,
    delete_future_class_flow,
    edit_class_flow,
    edit_future_class_flow,
    end_class_flow,
    list_all_classes_browse,
    list_current_classes,
    pick_class,
    reconcile_classes_flow,
    repeat_class_flow,
    transition_planned_to_registered_flow,
    transition_registered_to_current_flow,
    view_planned_and_registered_classes,
)
from student_planner.models import GradingMode
from student_planner.tasks import (
    add_task_flow,
    delete_task_flow,
    edit_task_flow,
    mark_task_status_flow,
    upcoming_tasks_view,
    view_all_tasks,
)
from student_planner.course_catalog import manage_catalog_flow
from student_planner.grade_scales import manage_grade_scales_menu
from student_planner.audit import (
    audit_assigned_programs_view,
    audit_plan_view,
    whatif_program_view,
)
from student_planner.programs import manage_programs_flow
from student_planner.replace_lowest import manage_replace_lowest_flow
from student_planner.reports import gpa_summary_view
from student_planner.transfers import mark_class_transferred_flow
from student_planner.what_if_grades import what_if_grades_flow
from student_planner.student_info import (
    add_degree_flow,
    add_school_flow,
    archive_school_flow,
    delete_degree_flow,
    delete_school_flow,
    display_student_info,
    edit_degree_flow,
    edit_info_flow,
    edit_school_flow,
    list_schools_view,
    manage_assigned_programs_flow,
    pick_school,
    unarchive_school_flow,
)


def run(conn: sqlite3.Connection) -> None:
    """Loop on the main menu (which renders the home screen each iteration) until the user quits."""
    main_menu(conn)


def main_menu(conn: sqlite3.Connection) -> None:
    log("Entering main_menu", "tracking")
    while True:
        home_screen.render(conn)
        print()
        log("===== Main Menu =====", "ui")
        log("  1. My Info", "menu")
        log("  2. Assignments", "menu")
        log("  3. Tasks", "menu")
        log("  4. View All Upcoming (assignments + tasks)", "menu")
        log("  5. Tools", "menu")
        log("  0. Quit", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                my_info_menu(conn)
            case "2":
                assignments_menu(conn)
            case "3":
                tasks_menu(conn)
            case "4":
                home_screen.view_all_upcoming(conn)
            case "5":
                tools_menu(conn)
            case "0":
                log("Goodbye!", "shutdown")
                return
            case _:
                log("Unknown choice — try again.", "warning")


def tools_menu(conn: sqlite3.Connection) -> None:
    """Tools menu — was 'Reports' pre-ADR-039. Houses GPA Summary, the
    prereq Audit Plan (ADR-039), and the program audits added in
    ADR-045 (assigned + what-if).
    """
    log("Entering tools_menu", "tracking")
    while True:
        print()
        log("--- Tools ---", "ui")
        log("  1. GPA Summary (per-school + combined + per-semester)", "menu")
        log("  2. Audit Plan (prereq audit across Planned/Registered/Current)", "menu")
        log("  3. Audit Program (assigned programs)", "menu")
        log("  4. What-If Program (audit any program at your current school)", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                gpa_summary_view(conn)
            case "2":
                audit_plan_view(conn)
            case "3":
                audit_assigned_programs_view(conn)
            case "4":
                whatif_program_view(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def my_info_menu(conn: sqlite3.Connection) -> None:
    log("Entering my_info_menu", "tracking")
    while True:
        print()
        log("--- My Info ---", "ui")
        log("  1. Display Info", "menu")
        log("  2. Edit Info", "menu")
        log("  3. My Classes", "menu")
        log("  4. My Schools", "menu")
        log("  5. Add Degree", "menu")
        log("  6. Edit Degree", "menu")
        log("  7. Delete Degree", "menu")
        log("  8. Manage Grade Scales", "menu")
        log("  9. Manage Assigned Programs", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                display_student_info(conn)
            case "2":
                edit_info_flow(conn)
            case "3":
                my_classes_menu(conn)
            case "4":
                my_schools_menu(conn)
            case "5":
                add_degree_flow(conn)
            case "6":
                edit_degree_flow(conn)
            case "7":
                delete_degree_flow(conn)
            case "8":
                manage_grade_scales_menu(conn)
            case "9":
                manage_assigned_programs_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def my_schools_menu(conn: sqlite3.Connection) -> None:
    """Per ADR-030: schools are a top-level concept under My Info, with
    list/add/edit/delete CRUD plus the per-school catalog hanging off them."""
    log("Entering my_schools_menu", "tracking")
    while True:
        print()
        log("--- My Schools ---", "ui")
        log("  1. List Schools", "menu")
        log("  2. Add School", "menu")
        log("  3. Edit School", "menu")
        log("  4. Delete School", "menu")
        log("  5. Manage Catalog (per school)", "menu")
        log("  6. Manage Programs (per school)", "menu")
        log("  7. Archive School", "menu")
        log("  8. Unarchive School", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                list_schools_view(conn)
            case "2":
                add_school_flow(conn)
            case "3":
                edit_school_flow(conn)
            case "4":
                delete_school_flow(conn)
            case "5":
                school_id = pick_school(conn, label="School whose catalog to manage")
                if school_id is None:
                    continue
                manage_catalog_flow(conn, school_id)
            case "6":
                school_id = pick_school(conn, label="School whose programs to manage")
                if school_id is None:
                    continue
                manage_programs_flow(conn, school_id)
            case "7":
                archive_school_flow(conn)
            case "8":
                unarchive_school_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def my_classes_menu(conn: sqlite3.Connection) -> None:
    log("Entering my_classes_menu", "tracking")
    while True:
        print()
        log("--- My Classes ---", "ui")
        log("  1. Current Classes", "menu")
        log("  2. All Classes (browse by semester)", "menu")
        log("  3. Planned & Registered Classes", "menu")
        log("  4. Add New Class", "menu")
        log("  5. Edit Class", "menu")
        log("  6. End Class (mark complete / withdrawn / dropped)", "menu")
        log("  7. Mark Class as Repeated (link a retake to its original)", "menu")
        log("  8. Manage Categories (weighted classes only)", "menu")
        log("  9. Delete Class", "menu")
        log(" 10. Reconcile with Catalog (link unparsed classes)", "menu")
        log(" 11. Manage Replace-Lowest Rule", "menu")
        log(" 12. Mark Class as Transferred", "menu")
        log(" 13. What-If Grades (project an ungraded assignment)", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                list_current_classes(conn)
            case "2":
                list_all_classes_browse(conn)
            case "3":
                planned_and_registered_menu(conn)
            case "4":
                add_class_flow(conn)
            case "5":
                edit_class_flow(conn)
            case "6":
                end_class_flow(conn)
            case "7":
                repeat_class_flow(conn)
            case "8":
                _manage_categories_picker(conn)
            case "9":
                delete_class_flow(conn)
            case "10":
                reconcile_classes_flow(conn)
            case "11":
                manage_replace_lowest_flow(conn)
            case "12":
                mark_class_transferred_flow(conn)
            case "13":
                what_if_grades_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def planned_and_registered_menu(conn: sqlite3.Connection) -> None:
    """Submenu for managing future-semester classes (per ADR-037).

    Layout:
      1. View Planned & Registered Classes
      2. Edit Planned/Registered Class
      3. Delete Planned/Registered Class
      4. Mark Planned as Registered  (Planned → Registered transition)
      5. Mark Registered as Current  (Registered → in_progress transition;
                                       prompts for grading_mode)
      0. Back
    """
    log("Entering planned_and_registered_menu", "tracking")
    while True:
        print()
        log("--- Planned & Registered ---", "ui")
        log("  1. View Planned & Registered Classes", "menu")
        log("  2. Edit Planned/Registered Class", "menu")
        log("  3. Delete Planned/Registered Class", "menu")
        log("  4. Mark Planned as Registered", "menu")
        log("  5. Mark Registered as Current (starting now)", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                view_planned_and_registered_classes(conn)
            case "2":
                edit_future_class_flow(conn)
            case "3":
                delete_future_class_flow(conn)
            case "4":
                transition_planned_to_registered_flow(conn)
            case "5":
                transition_registered_to_current_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def _manage_categories_picker(conn: sqlite3.Connection) -> None:
    """Pick a weighted current class, then enter its manage-categories loop."""
    class_id = pick_class(
        conn,
        in_progress_only=True,
        grading_modes=GradingMode.weighted_values(),
    )
    if class_id is None:
        log("(No current weighted classes. Add one or switch a class to weighted mode first.)", "info")
        return
    manage_categories_flow(conn, class_id)


def tasks_menu(conn: sqlite3.Connection) -> None:
    log("Entering tasks_menu", "tracking")
    while True:
        print()
        log("--- Tasks ---", "ui")
        log("  1. Upcoming Tasks", "menu")
        log("  2. View All Tasks (grouped by status)", "menu")
        log("  3. Mark Status", "menu")
        log("  4. Edit Task", "menu")
        log("  5. Add Task", "menu")
        log("  6. Delete Task", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                upcoming_tasks_view(conn)
            case "2":
                view_all_tasks(conn)
            case "3":
                mark_task_status_flow(conn)
            case "4":
                edit_task_flow(conn)
            case "5":
                add_task_flow(conn)
            case "6":
                delete_task_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")


def assignments_menu(conn: sqlite3.Connection) -> None:
    log("Entering assignments_menu", "tracking")
    while True:
        print()
        log("--- Assignments ---", "ui")
        log("  1. Upcoming Assignments", "menu")
        log("  2. View Submitted (awaiting grade)", "menu")
        log("  3. View Assignments (per class — full detail)", "menu")
        log("  4. Mark Status", "menu")
        log("  5. Add Grade", "menu")
        log("  6. Edit Assignment", "menu")
        log("  7. Add Assignment", "menu")
        log("  8. Delete Assignment", "menu")
        log("  0. Back", "menu")
        choice = log_input("Choose: ").strip()
        match choice:
            case "1":
                upcoming_assignments_view(conn)
            case "2":
                view_submitted_assignments(conn)
            case "3":
                view_assignments_flow(conn)
            case "4":
                mark_status_flow(conn)
            case "5":
                add_grade_flow(conn)
            case "6":
                edit_assignment_flow(conn)
            case "7":
                add_assignment_flow(conn)
            case "8":
                delete_assignment_flow(conn)
            case "0":
                return
            case _:
                log("Unknown choice — try again.", "warning")

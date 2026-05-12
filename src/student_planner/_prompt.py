"""Shared interactive prompt helpers.

Used by setup and all the interactive flows (add class, add assignment, etc.).
Keeps prompting behavior consistent across the app.
"""
from __future__ import annotations

from color_logger import log, log_input


def prompt_required(label: str) -> str:
    while True:
        s = log_input(f"{label}: ").strip()
        if s:
            return s
        log("  (required — please enter a value)", "warning")


def prompt_optional(label: str) -> str | None:
    s = log_input(f"{label} (optional, blank to skip): ").strip()
    return s or None


def prompt_int(label: str, minimum: int | None = None) -> int:
    while True:
        s = log_input(f"{label}: ").strip()
        try:
            n = int(s)
        except ValueError:
            log("  (must be an integer)", "warning")
            continue
        if minimum is not None and n < minimum:
            log(f"  (must be >= {minimum})", "warning")
            continue
        return n


def prompt_float(label: str, minimum: float | None = None) -> float:
    while True:
        s = log_input(f"{label}: ").strip()
        try:
            n = float(s)
        except ValueError:
            log("  (must be a number)", "warning")
            continue
        if minimum is not None and n < minimum:
            log(f"  (must be >= {minimum})", "warning")
            continue
        return n


def prompt_optional_float(label: str, minimum: float | None = None) -> float | None:
    while True:
        s = log_input(f"{label} (optional, blank to skip): ").strip()
        if not s:
            return None
        try:
            n = float(s)
        except ValueError:
            log("  (must be a number, or blank)", "warning")
            continue
        if minimum is not None and n < minimum:
            log(f"  (must be >= {minimum})", "warning")
            continue
        return n


def prompt_yes_no(label: str, default: bool = True) -> bool:
    suffix = " [Y/n]" if default else " [y/N]"
    while True:
        s = log_input(f"{label}{suffix}: ").strip().lower()
        if not s:
            return default
        if s in ("y", "yes"):
            return True
        if s in ("n", "no"):
            return False
        log("  (answer y or n)", "warning")


def prompt_pick(label: str, options: list[tuple]) -> object:
    """Numbered-menu pick. Returns the value (first tuple element) of the selected option.

    Per ADR-047: option tuples may be `(value, label)` (no help) or
    `(value, label, help_text)`. Typing `?` at the prompt re-prints the menu
    with help text indented under each option that has one. Mixed 2/3-tuple
    lists are fine — only help-bearing options get help lines.
    """
    _print_pick_menu(label, options)
    while True:
        s = log_input("Choose: ").strip()
        if s == "?":
            _render_help_view(options)
            _print_pick_menu(label, options)
            continue
        try:
            idx = int(s)
        except ValueError:
            log("  (enter a number)", "warning")
            continue
        if not (1 <= idx <= len(options)):
            log("  (out of range)", "warning")
            continue
        return options[idx - 1][0]


def prompt_menu(title: str, options: list[tuple]) -> str:
    """Print a titled `--- {title} ---` menu from `(keystroke, label[, help])`
    tuples and return the user's chosen keystroke verbatim.

    Per ADR-047: companion to `prompt_pick` for the bare-`log_input("Choose: ")`
    style menus that dispatch on the keystroke string via a `match` block.
    Returns the user's input as a string (after `.strip()`), so existing
    `match choice: case "1": ...` blocks at every callsite stay unchanged.
    Typing `?` re-prints the menu with help text and re-prompts; any other
    input is returned verbatim for the caller to dispatch on (or warn about).

    Option tuples may be `(keystroke, label)` or `(keystroke, label, help)`.
    The keystroke is the visible prefix shown to the user (e.g. "1", "0").
    """
    _print_titled_menu(title, options)
    while True:
        s = log_input("Choose: ").strip()
        if s == "?":
            _render_help_view(options)
            _print_titled_menu(title, options)
            continue
        return s


def _print_pick_menu(label: str, options: list[tuple]) -> None:
    """Render a `prompt_pick`-style menu (label colon, indexed 1-based)."""
    log(f"{label}:", "ui")
    for i, opt in enumerate(options, start=1):
        log(f"  {i}. {opt[1]}", "menu")


def _print_titled_menu(title: str, options: list[tuple]) -> None:
    """Render a `prompt_menu`-style menu (--- Title --- + keystroke prefix)."""
    print()
    log(f"--- {title} ---", "ui")
    for opt in options:
        log(f"  {opt[0]}. {opt[1]}", "menu")


def _render_help_view(options: list[tuple]) -> None:
    """Print each option's help text indented under its label.

    Used by both `prompt_pick` (1-based indexing) and `prompt_menu`
    (caller-supplied keystroke). Help-less options are skipped silently.
    If the entire option list has no help, prints
    `(No help available for this menu.)` once."""
    print()
    log("Help:", "ui")
    any_help = False
    for opt in options:
        if len(opt) >= 3 and opt[2]:
            any_help = True
            log(f"  {opt[1]}", "ui")
            log(f"      {opt[2]}", "info")
    if not any_help:
        log("  (No help available for this menu.)", "info")

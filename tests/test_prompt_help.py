"""Tests for the help-system plumbing in `_prompt.py` (ADR-047 Phase 1).

`prompt_pick` was extended to accept 3-tuples `(value, label, help)` and to
intercept `?` at the choose prompt; `prompt_menu` is a new sibling helper
for the bare-`log_input("Choose: ")` menus that dispatch on the user's
keystroke. Both share the `_render_help_view` printing path.
"""
from __future__ import annotations

from collections.abc import Iterator

import pytest

from student_planner._prompt import prompt_menu, prompt_pick


def _scripted_input(responses: list[str]):
    queue = list(responses)

    def fake_input(prompt: str = "") -> str:
        assert queue, f"input() called with no scripted response left (prompt={prompt!r})"
        return queue.pop(0)

    return fake_input


# --- prompt_pick: 2-tuple (no help) backward compat -------------------------

def test_prompt_pick_two_tuple_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing 2-tuple callsites (no help) keep working unchanged."""
    monkeypatch.setattr("builtins.input", _scripted_input(["2"]))
    result = prompt_pick("Pick", [("a", "Apple"), ("b", "Banana")])
    assert result == "b"


# --- prompt_pick: 3-tuple (with help) ---------------------------------------

def test_prompt_pick_three_tuple_pick_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3-tuple `(value, label, help)` callsites pick the value normally —
    help text is only shown when `?` is typed."""
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    result = prompt_pick(
        "Pick",
        [
            ("a", "Apple", "A red round fruit"),
            ("b", "Banana", "A yellow curved fruit"),
        ],
    )
    assert result == "a"


def test_prompt_pick_question_mark_renders_help_then_reprompts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Typing `?` re-prints the menu with help under each option, then
    accepts a follow-up pick."""
    monkeypatch.setattr("builtins.input", _scripted_input(["?", "2"]))
    result = prompt_pick(
        "Pick",
        [
            ("a", "Apple", "A red round fruit"),
            ("b", "Banana", "A yellow curved fruit"),
        ],
    )
    out = capsys.readouterr().out
    assert result == "b"
    # Help section header.
    assert "Help:" in out
    # Help lines for each option.
    assert "A red round fruit" in out
    assert "A yellow curved fruit" in out


def test_prompt_pick_question_mark_on_helpless_menu(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`?` on a 2-tuple-only menu prints `(No help available...)` and
    re-prompts."""
    monkeypatch.setattr("builtins.input", _scripted_input(["?", "1"]))
    result = prompt_pick("Pick", [("a", "Apple"), ("b", "Banana")])
    out = capsys.readouterr().out
    assert result == "a"
    assert "No help available for this menu." in out


def test_prompt_pick_mixed_tuple_lengths_renders_only_helpful_lines(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A menu with some 3-tuple and some 2-tuple options renders help under
    the 3-tuple ones only — and is treated as a help-having menu (no
    "(No help available...)" line)."""
    monkeypatch.setattr("builtins.input", _scripted_input(["?", "1"]))
    result = prompt_pick(
        "Pick",
        [
            ("a", "Apple", "A red round fruit"),
            ("b", "Banana"),  # no help on this one
        ],
    )
    out = capsys.readouterr().out
    assert result == "a"
    assert "A red round fruit" in out
    assert "No help available for this menu." not in out


# --- prompt_menu: keystroke-returning sibling -------------------------------

def test_prompt_menu_returns_keystroke_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`prompt_menu` returns the user's keystroke (after .strip()) so the
    caller's `match` block can dispatch on it."""
    monkeypatch.setattr("builtins.input", _scripted_input(["1"]))
    result = prompt_menu(
        "Main Menu",
        [
            ("1", "Foo", "Do the foo thing"),
            ("0", "Quit"),
        ],
    )
    assert result == "1"


def test_prompt_menu_question_mark_renders_help_then_reprompts(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`?` in `prompt_menu` re-prints with help, then takes a follow-up keystroke."""
    monkeypatch.setattr("builtins.input", _scripted_input(["?", "2"]))
    result = prompt_menu(
        "Tools",
        [
            ("1", "GPA Summary", "Show the GPA breakdown across schools"),
            ("2", "Audit Plan", "Walk each class's prereq tree against your transcript"),
        ],
    )
    out = capsys.readouterr().out
    assert result == "2"
    assert "Help:" in out
    assert "Show the GPA breakdown across schools" in out
    assert "Walk each class's prereq tree against your transcript" in out


def test_prompt_menu_unknown_keystroke_returns_to_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`prompt_menu` doesn't validate — unknown keystrokes are returned
    verbatim so the caller can warn (matches existing match-block dispatch
    behavior)."""
    monkeypatch.setattr("builtins.input", _scripted_input(["q"]))
    result = prompt_menu("Test", [("1", "Foo"), ("0", "Back")])
    assert result == "q"

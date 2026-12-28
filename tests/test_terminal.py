"""Tests for reading lines longer than the terminal's own limit."""

import io
import sys
from typing import TextIO

import pytest

from productivity_agent_tools.terminal import whole_lines

if sys.platform == "win32":
    pytest.skip("the terminal's line limit is POSIX-only", allow_module_level=True)

import termios

from tests.fake_terminal import fake_terminal


def modes(terminal: TextIO) -> list[object]:
    """The terminal's settings, without the kernel's own note to re-read waiting input.

    macOS sets PENDIN when line mode is turned back on, and clears it at the next read.
    """
    settings = termios.tcgetattr(terminal)
    settings[3] &= ~termios.PENDIN
    return settings


def test_a_long_line_is_read_whole_and_the_terminal_is_put_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with fake_terminal() as terminal:
        monkeypatch.setattr(sys, "stdin", terminal.stdin)
        before = modes(terminal.stdin)
        with whole_lines():
            terminal.type(lambda: "x" * 6000)
            assert terminal.stdin.readline() == "x" * 6000 + "\n"
        assert modes(terminal.stdin) == before


def test_the_terminal_is_put_back_when_the_block_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    with fake_terminal() as terminal:
        monkeypatch.setattr(sys, "stdin", terminal.stdin)
        before = modes(terminal.stdin)
        with pytest.raises(KeyboardInterrupt), whole_lines():
            assert modes(terminal.stdin) != before
            raise KeyboardInterrupt
        assert modes(terminal.stdin) == before


@pytest.mark.parametrize("stdin", [None, io.StringIO("piped\n")])
def test_without_a_terminal_nothing_changes(
    monkeypatch: pytest.MonkeyPatch, stdin: io.StringIO | None
) -> None:
    monkeypatch.setattr(sys, "stdin", stdin)
    with whole_lines():
        assert sys.stdin is stdin

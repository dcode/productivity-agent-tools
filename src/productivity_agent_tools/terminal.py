"""Lets the user paste a line longer than the terminal itself can hold.

A terminal normally collects a line on its own, so that Backspace works, and hands it
over on Enter. It has room for only so much: 1024 characters on macOS, after which the
rest is dropped and the Enter with it, so the program waits for a line that never comes;
4096 on Linux, where the line arrives cut short. An address carrying an authorization
code is often longer than macOS allows.
"""

import sys
from collections.abc import Generator
from contextlib import contextmanager

if sys.platform == "win32":  # pragma: no-cover-unless-windows

    @contextmanager
    def whole_lines() -> Generator[None]:
        """Change nothing: this limit is a POSIX terminal's.

        Yields:
            Nothing; the block runs as it is.
        """
        yield

else:  # pragma: no-cover-if-windows
    import termios

    @contextmanager
    def whole_lines() -> Generator[None]:
        """Have the terminal pass on what is typed at once, however long the line is.

        What is typed still shows and Ctrl-C still works, but Backspace does not edit the
        line. The terminal is put back as it was on leaving the block. Without a terminal
        on standard input, nothing is changed.

        Yields:
            Nothing; long lines can be read from ``sys.stdin`` inside the block.
        """
        try:
            terminal = sys.stdin.fileno()
            before = termios.tcgetattr(terminal)
        except AttributeError, OSError, ValueError, termios.error:
            terminal, before = -1, None
        if before is None:
            yield
            return
        changed = termios.tcgetattr(terminal)
        changed[3] &= ~termios.ICANON
        changed[6][termios.VMIN] = 1  # A read waits for at least one character,
        changed[6][termios.VTIME] = 0  # for as long as that takes.
        termios.tcsetattr(terminal, termios.TCSANOW, changed)
        try:
            yield
        finally:
            termios.tcsetattr(terminal, termios.TCSANOW, before)

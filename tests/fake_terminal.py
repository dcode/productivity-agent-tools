"""A real pseudo-terminal whose keyboard is the test's, for code that reads the terminal.

POSIX only: tests that use it are skipped on Windows, and it imports what only POSIX has.
"""

import contextlib
import os
import pty
import select
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import TextIO


class FakeTerminal:
    """The terminal's two ends: ``stdin`` for the code under test, ``type`` for the test."""

    def __init__(self, keyboard: int, stdin: TextIO) -> None:
        self.stdin = stdin
        self._keyboard = keyboard
        self._typists: list[threading.Thread] = []

    def type(self, line: Callable[[], str]) -> None:
        """Type a line and press Enter, in the background, as a terminal window pastes."""

        def typing() -> None:
            left = line().encode() + b"\r"
            with contextlib.suppress(OSError):  # The terminal was closed: nobody is reading.
                while left:
                    # What the terminal echoes is read too, so it never fills up.
                    seen, ready, _ = select.select([self._keyboard], [self._keyboard], [])
                    if seen:
                        os.read(self._keyboard, 65536)
                    if ready:
                        left = left[os.write(self._keyboard, left[:512]) :]

        typist = threading.Thread(target=typing, daemon=True)
        typist.start()
        self._typists.append(typist)

    def close(self) -> None:
        for typist in self._typists:
            typist.join(timeout=5.0)
        # The keyboard first: that ends a read still waiting on the other end.
        os.close(self._keyboard)
        self.stdin.close()


@contextmanager
def fake_terminal() -> Generator[FakeTerminal]:
    keyboard, screen = pty.openpty()
    terminal = FakeTerminal(keyboard, open(screen, encoding="utf-8"))
    try:
        yield terminal
    finally:
        terminal.close()

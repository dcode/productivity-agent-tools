"""Starts the installed browser for a sign-in and asks it what the sign-in left behind.

Shared by every product that signs in through the browser: ServiceNow reads the
instance's cookies once the user is in, and Microsoft watches the tabs for the
sign-in service redirecting back with an authorization code.

The browser is spoken to over the DevTools protocol on a private pipe
(``--remote-debugging-pipe``), not a TCP port, so no other program on the
machine can attach while the user is signed in. Only browser-level commands
are used: a managed browser can refuse to let a tool attach to a page, and
attaching is not needed to list the open tabs, follow where they go, or read the
cookie store.

The browser runs on a new, empty profile in a temporary directory, which is
deleted when the browser closes. The user's everyday profile is not touched.

The pipe reaches the browser differently on each platform. On macOS and Linux
it is renumbered to descriptors 3 and 4 in the child, where the browser looks for
it. Windows has no such renumbering, so the two pipe handles are made inheritable,
only those two are passed to the child, and their numbers are named on the
command line with ``--remote-debugging-io-pipes``.
"""

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Self
from urllib.parse import urlsplit

import structlog
from pydantic import JsonValue

from productivity_agent_tools.errors import AgentToolsError, ConfigError
from productivity_agent_tools.payload import objects, text, value

BROWSERS: tuple[str, ...] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "google-chrome",
    "google-chrome-stable",
    "microsoft-edge",
    "chromium",
    r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
    r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
    r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
)
REPLY_SECONDS: float = 10.0
EXIT_SECONDS: float = 10.0
PROFILE_PREFIX: str = "productivity-agent-tools-login-"
SEEN_URLS: int = 256
"""How many tab addresses from target events are kept until the next ``page_urls``."""
HIDDEN_LOOKS: int = 3
"""Looks in a row without a single tab before the browser is taken to hide them.

One or two can just mean that the first tab has not opened yet."""
TABS_HIDDEN: str = (
    "The browser is not showing its tabs to this tool, as Chrome 159 and later do when "
    "policy turns developer tools off."
)
"""What a sign-in tells the user once it finds that out."""
_TARGET_EVENTS: frozenset[str] = frozenset({"Target.targetCreated", "Target.targetInfoChanged"})

_log = structlog.get_logger(__name__)


class BrowserError(AgentToolsError):
    """The browser could not be started, stopped answering, or was closed."""


@dataclass(frozen=True, slots=True)
class BrowserCookie:
    """One cookie from the browser's store.

    Attributes:
        name: The cookie's name.
        value: The cookie's value. Excluded from ``repr``.
        domain: The domain it is sent to, without a leading dot.
    """

    name: str
    value: str = field(repr=False)
    domain: str

    def sent_to(self, host: str) -> bool:
        """Tell whether the browser would send this cookie to a host.

        Args:
            host: Host name, with or without a port.

        Returns:
            True if the host is the cookie's domain or a sub-domain of it.
        """
        name = host.split(":")[0].lower()
        return name == self.domain or name.endswith(f".{self.domain}")


def find_browser(
    chosen: str | None = None,
    candidates: Sequence[str] = BROWSERS,
    *,
    table: str = "servicenow",
) -> str:
    """Find the browser to start.

    Args:
        chosen: A path or command name from the config, or None to look for one.
            ``~`` and environment variables (``$HOME``, ``%LOCALAPPDATA%``) are expanded.
        candidates: Paths and command names to try, in order, when none is chosen.
        table: Config table whose ``browser`` key chooses it, for the error message.

    Returns:
        Path of the browser binary.

    Raises:
        ConfigError: If the chosen browser, or any browser, cannot be found.
    """
    for candidate in (chosen,) if chosen else candidates:
        expanded = Path(os.path.expandvars(candidate)).expanduser()
        if expanded.is_file():
            return str(expanded)
        if found := shutil.which(candidate):
            return found
    if chosen:
        raise ConfigError(f"The configured browser '{chosen}' was not found.")
    raise ConfigError(
        f"No Chrome or Edge was found. Set browser under [{table}] in the config to the "
        "browser's path."
    )


class Browser:
    """A browser running on a throwaway profile, controlled over a pipe.

    Use it as a context manager: leaving the block closes the browser and
    deletes the profile. The methods block for at most ``REPLY_SECONDS``, so
    call them from a worker thread in async code.

    Attributes:
        profile: Directory of the temporary profile.
    """

    def __init__(self, binary: str, url: str, extra_args: Sequence[str] = ()) -> None:
        """Start the browser with one tab open on ``url``.

        Args:
            binary: Path of the browser binary.
            url: Address the first tab opens.
            extra_args: Extra command-line flags for the browser.

        Raises:
            BrowserError: If the browser cannot be started.
        """
        self.profile = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
        self._next_id = 0
        self._buffer = b""
        self._seen: deque[str] = deque(maxlen=SEEN_URLS)
        self._targets_logged: list[str] | None = None
        to_browser, self._write = os.pipe()
        self._read, from_browser = os.pipe()
        command = [
            binary,
            f"--user-data-dir={self.profile}",
            "--remote-debugging-pipe",
            "--no-first-run",
            "--no-default-browser-check",
            *extra_args,
            url,
        ]
        try:
            self._process = _start(command, to_browser, from_browser)
        except OSError as exc:
            for descriptor in (self._read, self._write):  # No reader thread owns them yet.
                os.close(descriptor)
            shutil.rmtree(self.profile, ignore_errors=True)
            raise BrowserError(f"Could not start the browser {binary}: {exc.strerror}.") from exc
        finally:
            for descriptor in (to_browser, from_browser):
                os.close(descriptor)
        # A thread reads the pipe, because select() cannot wait on a pipe on Windows.
        # It owns the read end: it stops and closes it when the browser's end closes,
        # and an empty chunk on the queue says so.
        self._chunks: queue.Queue[bytes] = queue.Queue()
        self._reader = threading.Thread(target=self._pump, name="browser-pipe", daemon=True)
        self._reader.start()

    def _pump(self) -> None:
        """Move what the browser writes onto the queue, then close the read end.

        Only this thread closes the read end. Closing it from another thread while
        this one is still reading blocks forever on Windows, where the C runtime
        holds a descriptor's lock for as long as a read on it lasts.
        """
        try:
            while chunk := os.read(self._read, 65536):
                self._chunks.put(chunk)
        except OSError:  # pragma: no cover - a failed read ends the pipe like a closed one
            pass
        finally:
            os.close(self._read)
            self._chunks.put(b"")

    def __enter__(self) -> Self:
        """Enter the context.

        Returns:
            This browser.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the browser on leaving the context.

        Args:
            exc_type: Exception type, if one was raised.
            exc: Exception instance, if one was raised.
            traceback: Traceback, if an exception was raised.
        """
        self.close()

    def call(self, method: str, params: dict[str, JsonValue] | None = None) -> JsonValue:
        """Send one DevTools command and return its result.

        Args:
            method: Command name, such as ``"Target.getTargets"``.
            params: The command's parameters.

        Returns:
            The command's result.

        Raises:
            BrowserError: If the browser refuses the command, closes, or does not answer.
        """
        self._next_id += 1
        message = {"id": self._next_id, "method": method, "params": params or {}}
        try:
            os.write(self._write, json.dumps(message).encode() + b"\0")
        except OSError as exc:
            raise BrowserError("The browser was closed before the sign-in finished.") from exc
        started = time.monotonic()
        others = 0
        for reply in self._messages(started + REPLY_SECONDS):
            self._remember(reply)
            if isinstance(reply, dict) and reply.get("id") == self._next_id:
                # Only the command's name and timing: results can hold cookies.
                _log.debug(
                    "browser_command",
                    method=method,
                    id=self._next_id,
                    seconds=round(time.monotonic() - started, 3),
                    messages_before=others,
                    refused="error" in reply,
                )
                if "error" in reply:
                    refusal = text(reply, "error", "message") or "no reason given"
                    raise BrowserError(f"The browser refused {method}: {refusal}.")
                return reply.get("result")
            others += 1
        _log.debug("browser_no_answer", method=method, id=self._next_id, messages_meanwhile=others)
        raise BrowserError(f"The browser did not answer {method}.")

    def _messages(self, deadline: float) -> Iterator[JsonValue]:
        """Yield the browser's messages until the deadline passes.

        Args:
            deadline: Time, on the monotonic clock, to stop waiting.

        Yields:
            Each decoded message, replies and events alike.

        Raises:
            BrowserError: If the browser closes its end of the pipe.
        """
        while True:
            while b"\0" in self._buffer:
                raw, self._buffer = self._buffer.split(b"\0", 1)
                yield json.loads(raw)
            # Checked before every read, so a browser that keeps sending events
            # cannot hold a call past its deadline.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                chunk = self._chunks.get(timeout=remaining)
            except queue.Empty:
                return
            if not chunk:
                self._chunks.put(b"")  # So later calls see the closed pipe too.
                raise BrowserError("The browser was closed before the sign-in finished.")
            self._buffer += chunk

    def _remember(self, message: JsonValue) -> None:
        """Keep the address of a page a target event reports, until ``page_urls`` reads it.

        Args:
            message: Any message from the browser; only target events are kept.
        """
        if not isinstance(message, dict) or message.get("method") not in _TARGET_EVENTS:
            return
        target = value(message, "params", "targetInfo")
        url = text(target, "url")
        if url and text(target, "type") == "page":
            self._seen.append(url)

    def version(self) -> str:
        """Return the browser's product and version, such as ``"Chrome/156.0"``."""
        return text(self.call("Browser.getVersion"), "product") or "unknown browser"

    def page_paths(self, host: str) -> list[str]:
        """List the open tabs that are on a host.

        Args:
            host: Host name (with port, if any) to match.

        Returns:
            The path and query of each such tab.
        """
        paths: list[str] = []
        for target in objects(value(self.call("Target.getTargets"), "targetInfos")):
            url = urlsplit(text(target, "url") or "")
            if text(target, "type") == "page" and url.netloc == host:
                paths.append(f"{url.path or '/'}{'?' + url.query if url.query else ''}")
        return paths

    def hides_pages(self) -> bool:
        """Tell whether the browser lists no tab at all, on any host.

        A browser with a window open has a tab, so for more than a moment this means it
        keeps its tabs from this tool. Chrome does so from version 159 when the policy
        ``DeveloperToolsAvailability`` turns developer tools off; it still gives cookies.

        Returns:
            True if no tab is listed.
        """
        targets = objects(value(self.call("Target.getTargets"), "targetInfos"))
        return not any(text(target, "type") == "page" for target in targets)

    def watch_targets(self) -> None:
        """Ask the browser to report each tab's change of address as it happens.

        Without this, ``page_urls`` sees only where the tabs are when it asks. With
        it, an address a tab passed through between two looks (a redirect that a
        page's script then rewrites) is reported too. It does not attach to any page.

        Raises:
            BrowserError: If the browser refuses.
        """
        self.call("Target.setDiscoverTargets", {"discover": True})

    def page_urls(self) -> list[str]:
        """List the full address of every open tab, and of any passed through since last asked.

        Returns:
            Addresses from target events since the last call, oldest first, then
            each open tab's current address, fragment included.
        """
        targets = objects(value(self.call("Target.getTargets"), "targetInfos"))
        # Each time they change, what kinds of target the browser reports and on
        # which hosts: enough to see a tab reported as something other than a page.
        kinds = [
            f"{text(target, 'type') or '?'} {urlsplit(text(target, 'url') or '').netloc or '-'}"
            for target in targets
        ]
        if kinds != self._targets_logged:
            _log.debug("browser_targets", targets=kinds, passed_through=len(self._seen))
            self._targets_logged = kinds
        current = [
            text(target, "url") or "" for target in targets if text(target, "type") == "page"
        ]
        seen = list(self._seen)
        self._seen.clear()
        return [url for url in (*seen, *current) if url]

    def cookies(self, host: str) -> list[BrowserCookie]:
        """Read the cookies the browser would send to a host, HttpOnly ones included.

        Args:
            host: Host name, with or without a port.

        Returns:
            The cookies.
        """
        found = [
            BrowserCookie(
                name=text(cookie, "name") or "",
                value=text(cookie, "value") or "",
                domain=(text(cookie, "domain") or "").lstrip(".").lower(),
            )
            for cookie in objects(value(self.call("Storage.getCookies"), "cookies"))
        ]
        return [cookie for cookie in found if cookie.name and cookie.sent_to(host)]

    def close(self) -> None:
        """Quit the browser, make sure it has gone, and delete its profile."""
        try:
            self.call("Browser.close")
        except BrowserError:
            self._process.terminate()
        try:
            self._process.wait(timeout=EXIT_SECONDS)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        os.close(self._write)
        # The read end is left to the reader thread, which closes it once every process
        # holding the browser's end has gone. A process the browser left running (Edge
        # can stay in the background) keeps it open; this does not wait for that.
        shutil.rmtree(self.profile, ignore_errors=True)


# The pipe is handed over differently on each platform; see the module docstring.
if sys.platform == "win32":  # pragma: no-cover-unless-windows
    import msvcrt

    def _start(command: list[str], to_browser: int, from_browser: int) -> subprocess.Popen[bytes]:
        """Start the browser with the pipe's handles named in ``--remote-debugging-io-pipes``.

        Args:
            command: The browser and its arguments.
            to_browser: Read end of the command pipe.
            from_browser: Write end of the reply pipe.

        Returns:
            The running browser.

        Raises:
            OSError: If the browser cannot be started.
        """
        handles = [msvcrt.get_osfhandle(to_browser), msvcrt.get_osfhandle(from_browser)]
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        # Only these two handles are inherited, whatever else this process has open.
        startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
        pipes = f"--remote-debugging-io-pipes={handles[0]},{handles[1]}"
        return subprocess.Popen(
            [command[0], pipes, *command[1:]],
            close_fds=True,
            startupinfo=startup,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

else:  # pragma: no-cover-if-windows
    import fcntl

    def _start(command: list[str], to_browser: int, from_browser: int) -> subprocess.Popen[bytes]:
        """Start the browser with the pipe renumbered to descriptors 3 (commands) and 4 (replies).

        Args:
            command: The browser and its arguments.
            to_browser: Read end of the command pipe.
            from_browser: Write end of the reply pipe.

        Returns:
            The running browser.

        Raises:
            OSError: If the browser cannot be started.
        """
        # Copies numbered 10 or higher, so that renumbering them to 3 and 4 in the child
        # cannot overwrite one with the other. Like every descriptor Python opens they
        # close on exec, so the browser inherits only 3 and 4.
        child_in = fcntl.fcntl(to_browser, fcntl.F_DUPFD_CLOEXEC, 10)
        child_out = fcntl.fcntl(from_browser, fcntl.F_DUPFD_CLOEXEC, 10)

        def renumber() -> None:  # pragma: no cover - runs in the child process
            os.dup2(child_in, 3)
            os.dup2(child_out, 4)

        try:
            return subprocess.Popen(
                command,
                # Not pass_fds=(3, 4): that needs 3 and 4 to be open in the child before
                # renumber runs, and whatever holds those numbers here may not survive
                # the fork (an event loop's kqueue does not).
                close_fds=False,
                preexec_fn=renumber,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            os.close(child_in)
            os.close(child_out)

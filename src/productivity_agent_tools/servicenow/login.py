"""Signing in to ServiceNow through the browser, and saving the session that results.

The user signs in exactly as they always do, in a browser window this
command opens; single sign-on, a smart card and its PIN stay between the
user and the browser. Once they are in, the command reads the instance's
cookies from the browser, fetches the page they landed on to find the
cross-site request token, proves the pair by reading the user's own record,
and stores it in the system keychain.

A browser may keep its tabs from the tool (see ``Browser.hides_pages``) and still give
its cookies. The command then cannot see when the user is back from the sign-in service,
or on which page. So it asks the instance whether it knows the cookies, when they change
and every ``ASK_AGAIN_SECONDS``, and looks for the token on the instance's home pages.
"""

import asyncio
import re
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Protocol

import httpx
import structlog

from productivity_agent_tools.browser import (
    HIDDEN_LOOKS,
    TABS_HIDDEN,
    Browser,
    BrowserCookie,
    find_browser,
)
from productivity_agent_tools.config import Connection
from productivity_agent_tools.errors import AgentToolsError, ConnectivityError
from productivity_agent_tools.payload import objects, text, value
from productivity_agent_tools.servicenow.client import ME_PARAMS, USER_TABLE
from productivity_agent_tools.servicenow.session import BrowserSession, store_session
from productivity_agent_tools.servicenow.settings import ServiceNowSettings
from productivity_agent_tools.transport import build_ssl_context

_log = structlog.get_logger(__name__)

POLL_SECONDS: float = 2.0
ASK_AGAIN_SECONDS: float = 10.0
"""How often to ask about cookies that have not changed, when the browser hides its tabs."""
HOME_PAGES: tuple[str, ...] = ("/navpage.do", "/", "/sp")
"""Where to look for the request token when the browser hides its tabs, after the portal."""
MAX_REDIRECTS: int = 5
NO_TOKEN_PAGE: str = "signed in, but no page with a request token is open yet"
TOKEN_PATTERN = re.compile(r"g_ck\s*[=:]\s*['\"]([0-9a-f]{32,})['\"]")


class SignInBrowser(Protocol):
    """What the sign-in needs from a browser; ``Browser`` is the real one."""

    def version(self) -> str:
        """Return the browser's product and version."""
        ...

    def page_paths(self, host: str) -> list[str]:
        """List the path and query of each open tab on a host."""
        ...

    def hides_pages(self) -> bool:
        """Tell whether the browser lists no tab at all, on any host."""
        ...

    def cookies(self, host: str) -> list[BrowserCookie]:
        """Read the cookies the browser would send to a host."""
        ...


type BrowserLauncher = Callable[[str, str], AbstractContextManager[SignInBrowser]]
"""Starts a browser from its binary path and the address to open."""


def _home_pages(portal: str | None) -> list[str]:
    """List the pages likely to hold a request token, the configured portal's first."""
    suffix = (portal or "").strip("/")
    return list(dict.fromkeys(([f"/{suffix}"] if suffix else []) + list(HOME_PAGES)))


async def _read_page(http: httpx.AsyncClient, path: str, cookie: str) -> str:
    """Read a page of the instance, following redirects only while they stay on it.

    Args:
        http: Client for the instance; it follows no redirects and keeps no cookies.
        path: Path and query of the page.
        cookie: The ``Cookie`` header, which must reach no other host.

    Returns:
        The page's text; that of the redirect itself if it leaves the instance.
    """
    headers = {"Cookie": cookie, "Accept": "text/html"}
    page = await http.get(path, headers=headers)
    http.cookies.clear()
    home = page.url
    for _ in range(MAX_REDIRECTS):
        step = page.next_request
        if step is None or (step.url.scheme, step.url.netloc) != (home.scheme, home.netloc):
            break
        page = await http.get(step.url, headers=headers)
        http.cookies.clear()
    # Paths only: a query can carry a sign-in's own values.
    _log.debug("sign_in_page", asked=path.split("?")[0], got=page.url.path, status=page.status_code)
    return page.text


async def _attempt(
    http: httpx.AsyncClient, cookies: Sequence[BrowserCookie], paths: Sequence[str]
) -> tuple[BrowserSession | None, str]:
    """Try to turn the browser's current cookies into a working session.

    Args:
        http: Client for the instance; it follows no redirects and keeps no cookies.
        cookies: The cookies the browser holds for the instance.
        paths: Path and query of each page to look for the token on: the tabs open on the
            instance, or its home pages when the browser hides its tabs.

    Returns:
        The session and the signed-in user's name once it works; otherwise None and a
        note on how far the sign-in has got.
    """
    cookie = "; ".join(f"{item.name}={item.value}" for item in cookies)
    # Without the token the API refuses either way, but it says whether it knows the caller.
    knock = await http.get(USER_TABLE, params=ME_PARAMS, headers={"Cookie": cookie})
    http.cookies.clear()
    if knock.headers.get("x-is-logged-in", "").lower() != "true":
        return None, "the browser has not finished signing in"
    for path in paths:
        if match := TOKEN_PATTERN.search(await _read_page(http, path, cookie)):
            session = BrowserSession.collected_now(cookie, match.group(1))
            me = await http.get(USER_TABLE, params=ME_PARAMS, headers=session.headers())
            http.cookies.clear()
            found = objects(value(me.json(), "result")) if me.status_code == 200 else []
            if found:
                who = text(found[0], "name") or text(found[0], "user_name") or "you"
                return session, who
            return None, f"the instance refused the collected session (HTTP {me.status_code})"
    return None, NO_TOKEN_PAGE


async def sign_in(
    connection: Connection,
    settings: ServiceNowSettings,
    *,
    name: str = "servicenow",
    launch: BrowserLauncher = Browser,
    transport: httpx.AsyncBaseTransport | None = None,
    poll_seconds: float = POLL_SECONDS,
    announce: Callable[[str], None] = print,
) -> str:
    """Open the browser, wait for the user to sign in, and store the session.

    Args:
        connection: Where and how to reach the instance.
        settings: The ServiceNow settings (browser and how long to wait).
        name: Name to store the session under.
        launch: Starts the browser; replaced in tests.
        transport: Replacement HTTP transport, used by tests.
        poll_seconds: Pause between looks at the browser.
        announce: Shows a progress line to the user.

    Returns:
        A sentence saying who was signed in and where the session was stored.

    Raises:
        AgentToolsError: If the browser cannot be started or is closed, the instance
            cannot be reached, or the sign-in does not finish in time.
    """
    base = httpx.URL(connection.base_url)
    host = base.netloc.decode("ascii")
    binary = find_browser(settings.browser)
    announce(
        f"Opening a browser window on {base}. Sign in there as usual; this waits up to "
        f"{settings.login_timeout_seconds:.0f} seconds."
    )
    deadline = time.monotonic() + settings.login_timeout_seconds
    progress = "no tab is on the instance yet"
    without_tabs = 0
    asked: set[BrowserCookie] = set()
    ask_again = deadline  # Not before there are cookies to ask about.
    async with httpx.AsyncClient(
        base_url=connection.base_url,
        headers={"Accept": "application/json"},
        timeout=connection.timeout_seconds,
        follow_redirects=False,
        verify=build_ssl_context(connection.ca_bundle) if transport is None else True,
        transport=transport,
    ) as http:
        with launch(binary, f"{connection.base_url}/") as browser:
            _log.debug("sign_in_browser", browser=await asyncio.to_thread(browser.version))
            while time.monotonic() < deadline:
                await asyncio.sleep(poll_seconds)
                paths = await asyncio.to_thread(browser.page_paths, host)
                hidden = not paths and await asyncio.to_thread(browser.hides_pages)
                without_tabs = without_tabs + 1 if hidden else 0
                # Nothing is sent to the instance while the tab is away at the sign-in service.
                if not paths and without_tabs < HIDDEN_LOOKS:
                    continue
                cookies = await asyncio.to_thread(browser.cookies, host)
                if hidden:
                    if without_tabs == HIDDEN_LOOKS:
                        progress = "the browser has no session for the instance yet"
                        announce(
                            f"{TABS_HIDDEN} Sign in as usual: this watches the browser's "
                            "cookies for the instance instead."
                        )
                    if set(cookies) == asked and time.monotonic() < ask_again:
                        continue
                    asked, ask_again = set(cookies), time.monotonic() + ASK_AGAIN_SECONDS
                    paths = _home_pages(settings.portal)
                try:
                    session, progress = await _attempt(http, cookies, paths)
                except httpx.HTTPError as exc:
                    raise ConnectivityError(
                        f"Could not reach {base} to check the sign-in: {type(exc).__name__}."
                    ) from exc
                _log.debug("sign_in_progress", state=progress if session is None else "done")
                if session is not None:
                    await store_session(name, session)
                    return (
                        f"Signed in to {base} as {progress}. The session is stored in the "
                        "system keychain and lasts until ServiceNow times it out."
                    )
    advice = (
        f" The browser hid its tabs, so only these pages were tried: "
        f"{', '.join(_home_pages(settings.portal))}. If the helpdesk opens on another, set "
        "portal under [servicenow] to the first part of its path."
        if without_tabs >= HIDDEN_LOOKS and progress == NO_TOKEN_PAGE
        else ""
    )
    raise AgentToolsError(
        f"The sign-in did not finish within {settings.login_timeout_seconds:.0f} seconds "
        f"({progress}). Nothing was stored.{advice}"
    )

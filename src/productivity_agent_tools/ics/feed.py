"""Fetching an iCalendar feed whose address is its secret.

A private feed (the "secret address in iCal format" calendar services offer) has
no header to authenticate with: whoever knows the address can read the calendar.
So the address is kept as a credential, resolved like a token, and this adapter
is the only thing that sees it. It is never logged and never put in an error
message: logs and errors name the host alone. It is only sent when it is on the
configured ``base_url``, and a redirect is reported rather than followed, so the
address goes nowhere else.

``FeedAdapter`` implements ``ApiClient``. ``get_text("")`` reads the feed; there
is nothing else to read and nothing to write.
"""

import time
from collections.abc import Mapping
from pathlib import Path
from types import TracebackType
from typing import Self

import httpx
import structlog
from pydantic import JsonValue

from productivity_agent_tools.api import WriteOutcome
from productivity_agent_tools.config import Connection
from productivity_agent_tools.credentials import Credential, HeaderProvider
from productivity_agent_tools.errors import (
    ApiError,
    AuthenticationError,
    ConfigError,
    ConnectivityError,
    NotFoundError,
)
from productivity_agent_tools.ics.settings import TABLE
from productivity_agent_tools.tokens import TokenSources, resolve_token
from productivity_agent_tools.transport import build_ssl_context, is_certificate_error

_log = structlog.get_logger(__name__)

FEED_ADDRESS: str = "X-Feed-Address"
"""Key the credential gives the feed's address under; it is never sent as a header."""

SET_ADDRESS: str = "productivity-agent-tools set-token {name}"
"""Command that stores a new feed address, with the token name to fill in."""


async def feed_address(name: str, sources: TokenSources) -> Credential:
    """Resolve a feed's secret address the way a personal access token is resolved.

    Args:
        name: Name the address is stored under, such as ``ics_calendar``.
        sources: The ``token_cmd`` and ``token_env_file`` that apply to the product.

    Returns:
        A credential whose provider gives the address under ``FEED_ADDRESS``.

    Raises:
        TokenNotFoundError: If no source holds an address.
        ConfigError: If a configured env file cannot be read or the command fails.
    """
    token = await resolve_token(name, sources)
    address = {FEED_ADDRESS: token.value.strip()}

    async def provide() -> Mapping[str, str]:
        return address

    return Credential(headers=provide, source=token.source, label="feed address")


def https_address(address: str) -> str:
    """Write a feed address as https, the way calendar apps accept ``webcal://`` too.

    Args:
        address: The address as stored.

    Returns:
        The address with a ``webcal://`` scheme replaced by ``https://``.
    """
    if address.startswith("webcal://"):
        return "https://" + address.removeprefix("webcal://")
    return address


class FeedAdapter:
    """``ApiClient`` for one secret iCalendar feed address.

    Attributes:
        base_url: The feed's scheme and host, the only part of the address ever shown.
        dry_run: Kept for the protocol; there is nothing to write.
        username: Always None: a feed does not say whose it is.
    """

    def __init__(
        self,
        *,
        base_url: str,
        credentials: HeaderProvider,
        token_name: str,
        ca_bundle: Path | None = None,
        dry_run: bool = True,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Create the adapter.

        Args:
            base_url: Scheme and host the address must be on.
            credentials: Gives the address under ``FEED_ADDRESS``.
            token_name: Name the address is stored under, for messages.
            ca_bundle: PEM file of trusted roots, or None for the system trust store.
            dry_run: Kept for the protocol.
            timeout_seconds: Per-request timeout.
            transport: Replacement transport, used by tests.

        Raises:
            ConfigError: If the CA bundle cannot be loaded.
        """
        self.base_url = base_url.rstrip("/")
        self.dry_run = dry_run
        self.username: str | None = None
        self._credentials = credentials
        self._token_name = token_name
        self._http = httpx.AsyncClient(
            headers={"Accept": "text/calendar, text/plain;q=0.5"},
            timeout=timeout_seconds,
            follow_redirects=False,
            verify=build_ssl_context(ca_bundle) if transport is None else True,
            transport=transport,
        )

    @classmethod
    def from_connection(
        cls,
        connection: Connection,
        credentials: HeaderProvider,
        *,
        dry_run: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        """Create the adapter for the product's resolved connection.

        Args:
            connection: Where the feed is.
            credentials: Gives the address under ``FEED_ADDRESS``.
            dry_run: Kept for the protocol.
            transport: Replacement transport, used by tests.

        Returns:
            The adapter.
        """
        return cls(
            base_url=connection.base_url,
            credentials=credentials,
            token_name=TABLE,
            ca_bundle=connection.ca_bundle,
            dry_run=dry_run,
            timeout_seconds=connection.timeout_seconds,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        """Enter the async context.

        Returns:
            This adapter.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the adapter on leaving the async context.

        Args:
            exc_type: Exception type, if one was raised.
            exc: Exception instance, if one was raised.
            traceback: Traceback, if an exception was raised.
        """
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying connection pool."""
        await self._http.aclose()

    async def get(
        self,
        path: str,
        params: dict[str, str | int] | None = None,
        headers: dict[str, str] | None = None,
    ) -> JsonValue:
        """Refuse: a feed has no JSON to read.

        Args:
            path: Ignored.
            params: Ignored.
            headers: Ignored.

        Raises:
            ApiError: Always.
        """
        del path, params, headers
        raise ApiError(400, "A calendar feed only serves iCalendar text.")

    async def query(self, path: str, payload: dict[str, JsonValue]) -> JsonValue:
        """Refuse: a feed has no JSON to read.

        Args:
            path: Ignored.
            payload: Ignored.

        Raises:
            ApiError: Always.
        """
        del path, payload
        raise ApiError(400, "A calendar feed only serves iCalendar text.")

    async def write(self, method: str, path: str, payload: dict[str, JsonValue]) -> WriteOutcome:
        """Describe a write while dry-run is on; refuse it otherwise, as a feed is read-only.

        Args:
            method: HTTP method.
            path: Request path.
            payload: JSON body.

        Returns:
            The outcome, unsent, while dry-run is on.

        Raises:
            ApiError: When dry-run is off.
        """
        if self.dry_run:
            return WriteOutcome(sent=False, method=method, path=path, payload=payload)
        raise ApiError(405, "A calendar feed is read-only.")

    async def _address(self) -> str:
        """Find the feed's address and check it is on ``base_url``.

        Returns:
            The address, as https.

        Raises:
            ConfigError: If there is no address or it is on another host.
        """
        stored = (await self._credentials()).get(FEED_ADDRESS, "")
        address = https_address(stored.strip())
        if not address.startswith(f"{self.base_url}/"):
            fix = SET_ADDRESS.format(name=self._token_name)
            raise ConfigError(
                f"The stored feed address is not on {self.base_url}, the base_url in "
                f"[{self._token_name}]. Set base_url to the scheme and host of the address, "
                f"or store the right address with '{fix}'."
            )
        return address

    async def get_text(self, path: str = "", params: dict[str, str | int] | None = None) -> str:
        """Read the feed.

        Args:
            path: Must be empty: the feed is the address itself.
            params: Ignored; a secret address takes none.

        Returns:
            The feed's iCalendar text.

        Raises:
            AgentToolsError: If the feed cannot be read.
        """
        del params
        if path:
            raise ApiError(400, "A calendar feed has nothing below its address.")
        address = await self._address()
        fix = SET_ADDRESS.format(name=self._token_name)
        started = time.perf_counter()
        try:
            response = await self._http.get(address)
        except httpx.TimeoutException as exc:
            _log.warning("feed_timeout", host=self.base_url, error=type(exc).__name__)
            raise ConnectivityError(
                f"Timed out reaching {self.base_url}. Check your network or VPN connection."
            ) from None
        except httpx.TransportError as exc:
            _log.warning("feed_transport_error", host=self.base_url, error=type(exc).__name__)
            if is_certificate_error(exc):
                raise ConnectivityError(
                    "The feed's TLS certificate is not trusted. If its CA is not in the "
                    "system trust store, set ca_bundle in the config to a PEM file that "
                    "contains it."
                ) from None
            raise ConnectivityError(
                f"Could not connect to {self.base_url}. Check your network or VPN connection."
            ) from None
        _log.debug(
            "feed_response",
            host=self.base_url,
            status=response.status_code,
            content_type=response.headers.get("content-type"),
            bytes=len(response.content),
            elapsed_ms=round((time.perf_counter() - started) * 1000),
        )
        status = response.status_code
        if 300 <= status < 400:
            target = httpx.URL(address).join(response.headers.get("location", ""))
            raise ApiError(
                status,
                f"The feed answered with a redirect to {target.scheme}://{target.host}, which "
                "is not followed. Copy the secret address again from the calendar's settings "
                f"and store it with '{fix}'.",
            )
        if status in (401, 403):
            raise AuthenticationError(
                f"{self.base_url} refused the feed address ({status}). It may have been reset: "
                f"copy the secret address again and store it with '{fix}'."
            )
        if status in (404, 410):
            raise NotFoundError(
                f"{self.base_url} has no feed at the stored address ({status}). It may have "
                f"been reset: copy the secret address again and store it with '{fix}'."
            )
        if status >= 400:
            raise ApiError(status, f"{self.base_url} returned {status} for the feed.")
        body = response.text
        if not body.lstrip().startswith("BEGIN:VCALENDAR"):
            raise ApiError(
                status,
                f"{self.base_url} did not return iCalendar data for the feed address. Check it "
                f"is the secret address in iCal format, and store it with '{fix}'.",
            )
        return body

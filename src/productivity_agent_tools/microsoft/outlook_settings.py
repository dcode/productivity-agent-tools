"""Settings for the Outlook products, read from their own config tables.

The two read-only Outlook products (``outlook_calendar`` and ``outlook_mail``)
share one settings shape and one keychain token (``microsoft``), but each is
switched on by its own table so a user can enable just one. The table carries
only the connection values every product has (``base_url`` for the Outlook REST
API, and the usual overrides), a row cap and, for the calendar, where the Outlook
web app's GraphQL gateway is; the OAuth parameters live in the separate
``[microsoft]`` table that ``login microsoft`` reads, not here.
"""

from dataclasses import dataclass
from typing import Any

from productivity_agent_tools.config import ProductSettings, max_results, product_overrides
from productivity_agent_tools.errors import ConfigError

DEFAULT_MAX_RESULTS: int = 25
GATEWAY_PATH: str = "/outlookgatewayb2/graphql"
"""Where the Outlook web app's GraphQL gateway is on its server (seen 2026-12-18)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class OutlookSettings(ProductSettings):
    """Settings shared by the Outlook products.

    Attributes:
        default_max_results: Rows a list tool returns when the call names no limit.
        gateway_url: Full address of the Outlook web app's GraphQL gateway, or None for
            ``GATEWAY_PATH`` on the Outlook REST API's own host.
    """

    default_max_results: int = DEFAULT_MAX_RESULTS
    gateway_url: str | None = None


def _gateway_url(raw: dict[str, Any], table: str) -> str | None:
    """Read the GraphQL gateway's address, if the table sets one.

    Args:
        raw: The parsed product table.
        table: Name of the table, for error messages.

    Returns:
        The address without a trailing slash, or None when it is not set.

    Raises:
        ConfigError: If it is set but is not an https address.
    """
    value = raw.get("gateway_url")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip().startswith("https://"):
        raise ConfigError(f"Config key '{table}.gateway_url' must be an https:// address.")
    return value.strip().rstrip("/")


def parse_outlook_settings(raw: dict[str, Any], table: str) -> OutlookSettings:
    """Build Outlook product settings from one of the Outlook tables.

    Args:
        raw: The parsed product table (possibly empty).
        table: Name of the table, for error messages, such as ``"outlook_calendar"``.

    Returns:
        The settings.

    Raises:
        ConfigError: If a value is invalid.
    """
    return OutlookSettings(
        default_max_results=max_results(raw, table, DEFAULT_MAX_RESULTS),
        gateway_url=_gateway_url(raw, table),
        **product_overrides(raw, table),
    )

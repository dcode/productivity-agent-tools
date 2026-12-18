"""The ``[ics_calendar]`` config table."""

import datetime
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from productivity_agent_tools.config import (
    ProductSettings,
    as_str,
    max_results,
    product_overrides,
)
from productivity_agent_tools.errors import ConfigError
from productivity_agent_tools.timezones import local_zone

TABLE: str = "ics_calendar"
DEFAULT_MAX_RESULTS: int = 50
DEFAULT_LABEL: str = "Personal"


@dataclass(frozen=True, slots=True, kw_only=True)
class IcsSettings(ProductSettings):
    """Settings for the feed, on when the config has an ``[ics_calendar]`` table.

    ``base_url`` is the feed's scheme and host, such as ``https://calendar.example``. The
    feed's secret address is stored like a token (``set-token ics_calendar``) and must
    be on that host, so the secret never goes anywhere else.

    Attributes:
        label: What to call the calendar when showing its events, such as ``Personal``.
        time_zone: IANA zone that bare dates in a request are read in; None for this
            computer's zone.
        default_max_results: Rows ``ics_calendar_list_events`` returns when not told.
    """

    label: str = DEFAULT_LABEL
    time_zone: str | None = None
    default_max_results: int = DEFAULT_MAX_RESULTS

    def zone(self) -> datetime.tzinfo:
        """The zone that bare dates are read in.

        Returns:
            The configured zone, else this computer's.
        """
        return ZoneInfo(self.time_zone) if self.time_zone else local_zone()


def _time_zone(raw: dict[str, Any]) -> str | None:
    """Read and check the optional ``time_zone``.

    Args:
        raw: The parsed table.

    Returns:
        The IANA zone name, or None when the table does not set one.

    Raises:
        ConfigError: If the zone is not installed.
    """
    name = (as_str(raw, "time_zone", None) or "").strip()
    if not name:
        return None
    try:
        ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError:
        raise ConfigError(
            f"Config key '{TABLE}.time_zone' must be an IANA zone such as "
            f"'America/Chicago', not '{name}'."
        ) from None
    return name


def parse_ics_settings(raw: dict[str, Any]) -> IcsSettings:
    """Build the settings from the ``[ics_calendar]`` table.

    The table must set its own ``base_url``: a top-level one belongs to another
    service, and the feed's secret address must never be checked against it.

    Args:
        raw: The parsed table.

    Returns:
        The settings.

    Raises:
        ConfigError: If ``base_url`` is missing or a value is invalid.
    """
    overrides = product_overrides(raw, TABLE)
    if not overrides["base_url"]:
        raise ConfigError(
            f"Add base_url to [{TABLE}]: the scheme and host of the feed's address, such "
            'as base_url = "https://calendar.example".'
        )
    label = (as_str(raw, "label", None) or "").strip() or DEFAULT_LABEL
    return IcsSettings(
        label=label,
        time_zone=_time_zone(raw),
        default_max_results=max_results(raw, TABLE, DEFAULT_MAX_RESULTS),
        **overrides,
    )

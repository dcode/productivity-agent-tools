"""The ``[travel]`` config table and its ``[travel.places]``."""

from dataclasses import dataclass, field
from typing import Any

from productivity_agent_tools.config import ProductSettings, as_bool, product_overrides
from productivity_agent_tools.errors import ConfigError

TABLE: str = "travel"
DEFAULT_BASE_URL: str = "https://routes.googleapis.com"
DEFAULT_BUFFER_MINUTES: int = 10


@dataclass(frozen=True, slots=True, kw_only=True)
class TravelSettings(ProductSettings):
    """Settings for driving times, on when the config has a ``[travel]`` table.

    Attributes:
        places: The user's named places (``home``, ``office``), lower-case name to address.
        working_from: The place the user works from unless they say otherwise, or None.
        buffer_minutes: Minutes added to each drive for parking and walking in.
        traffic: Ask for drive times in the traffic expected at the time of the drive.
    """

    places: dict[str, str] = field(default_factory=dict)
    working_from: str | None = None
    buffer_minutes: int = DEFAULT_BUFFER_MINUTES
    traffic: bool = True


def _places(raw: dict[str, Any]) -> dict[str, str]:
    """Read ``[travel.places]``.

    Args:
        raw: The parsed ``[travel]`` table.

    Returns:
        Each place's lower-case name and its address.

    Raises:
        ConfigError: If it is not a table of names and non-empty addresses.
    """
    table = raw.get("places", {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{TABLE}.places] must be a table of names and addresses.")
    places: dict[str, str] = {}
    for name, address in table.items():
        if not isinstance(address, str) or not address.strip():
            raise ConfigError(f"Place '{TABLE}.places.{name}' must be an address in quotes.")
        places[str(name).strip().lower()] = address.strip()
    return places


def _buffer(raw: dict[str, Any]) -> int:
    """Read ``buffer_minutes``.

    Args:
        raw: The parsed table.

    Returns:
        Minutes, zero or more.

    Raises:
        ConfigError: If it is not a whole number of minutes, zero or more.
    """
    value = raw.get("buffer_minutes", DEFAULT_BUFFER_MINUTES)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"Config key '{TABLE}.buffer_minutes' must be a whole number, 0 or more.")
    return value


def parse_travel_settings(raw: dict[str, Any]) -> TravelSettings:
    """Build the settings from the ``[travel]`` table.

    The table's ``base_url`` defaults to the routing service's, so the product never
    inherits a top-level ``base_url`` meant for another service.

    Args:
        raw: The parsed table (possibly empty).

    Returns:
        The settings.

    Raises:
        ConfigError: If a value is invalid, or ``working_from`` names no place.
    """
    overrides = product_overrides(raw, TABLE)
    overrides["base_url"] = overrides["base_url"] or DEFAULT_BASE_URL
    places = _places(raw)
    chosen = raw.get("working_from")
    if chosen is not None and not isinstance(chosen, str):
        raise ConfigError(f"Config key '{TABLE}.working_from' must be a place's name.")
    working_from = (chosen or "").strip().lower() or ("home" if "home" in places else None)
    if working_from is not None and working_from not in places:
        named = ", ".join(sorted(places)) or "none yet"
        raise ConfigError(
            f"'{TABLE}.working_from' is '{working_from}', which is not in [{TABLE}.places] "
            f"(places: {named})."
        )
    return TravelSettings(
        places=places,
        working_from=working_from,
        buffer_minutes=_buffer(raw),
        traffic=as_bool(raw, "traffic", True),
        **overrides,
    )

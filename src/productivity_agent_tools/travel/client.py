"""Driving times from a routing service: the adapter (HTTP and errors) and the client.

The service is asked for one driving route between two addresses (it finds the
addresses itself) and answers with its duration, in the expected traffic when
asked, and its distance. The API key goes in a header, so nothing secret is in
the request path that is logged. Addresses are in the request body, which is
never logged.
"""

import datetime
import math
from collections.abc import Mapping

import httpx
from pydantic import JsonValue

from productivity_agent_tools.api import ApiClient
from productivity_agent_tools.credentials import Credential
from productivity_agent_tools.errors import (
    AgentToolsError,
    ApiError,
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
)
from productivity_agent_tools.payload import JsonObject, as_object, number, text
from productivity_agent_tools.timezones import local_zone
from productivity_agent_tools.tokens import TokenSources, resolve_token
from productivity_agent_tools.transport import HttpAdapter
from productivity_agent_tools.travel.models import DriveTime, Place, TravelStatus
from productivity_agent_tools.travel.settings import TABLE, TravelSettings

ROUTE_PATH: str = "/directions/v2:computeRoutes"
KEY_HEADER: str = "X-Goog-Api-Key"
FIELD_MASK: str = "routes.duration,routes.staticDuration,routes.distanceMeters"
"""The fields asked for; the service requires a mask and bills by what it names."""
_FIX_KEY = f"productivity-agent-tools set-token {TABLE}"


async def api_key(name: str, sources: TokenSources) -> Credential:
    """Resolve the routing service's API key the way a personal access token is resolved.

    Args:
        name: Name the key is stored under, ``travel``.
        sources: The ``token_cmd`` and ``token_env_file`` that apply to the product.

    Returns:
        A credential that sends the key in the service's key header.

    Raises:
        TokenNotFoundError: If no source holds a key.
        ConfigError: If a configured env file cannot be read or the command fails.
    """
    token = await resolve_token(name, sources)
    headers = {KEY_HEADER: token.value}

    async def provide() -> Mapping[str, str]:
        return headers

    return Credential(headers=provide, source=token.source, label="API key")


class RoutesAdapter(HttpAdapter):
    """``ApiClient`` adapter for the routing service: JSON in, plain-language errors out."""

    def _request_headers(self, method: str) -> dict[str, str]:
        """Name the route fields wanted, which the service requires on every request.

        Args:
            method: HTTP method of the request (unused).

        Returns:
            The field-mask header.
        """
        del method
        return {"X-Goog-FieldMask": FIELD_MASK}

    def _interpret(self, response: httpx.Response, *, as_text: bool = False) -> JsonValue:
        """Turn a response into data, or raise an error the agent can act on.

        Args:
            response: The HTTP response.
            as_text: Return the body as text instead of decoding JSON.

        Returns:
            The decoded JSON body (or text), or None for an empty response.

        Raises:
            AgentToolsError: For a status that is not a success, or a body that is not JSON.
        """
        status = response.status_code
        detail = ""
        if status >= 400:
            try:
                detail = text(response.json(), "error", "message") or ""
            except ValueError:
                detail = ""
        suffix = f" ({detail})" if detail else ""
        if status == 401:
            raise AuthenticationError(
                f"The routing service refused the API key (401). Store a working key with "
                f"'{_FIX_KEY}'.{suffix}"
            )
        if status == 403:
            raise PermissionDeniedError(
                "The routing service refused the request (403): the key may be restricted, "
                f"or the Routes API not enabled for its project.{suffix}"
            )
        if status == 429:
            raise ApiError(status, f"The routing service is rate-limiting requests (429).{suffix}")
        if status >= 400:
            raise ApiError(status, f"The routing service returned {status}.{suffix}")
        if not response.content:
            return None
        if as_text:
            return response.text
        if "json" not in response.headers.get("content-type", "").lower():
            raise ApiError(status, "The routing service did not answer with JSON.")
        body: JsonValue = response.json()
        return body


def _when(value: str, name: str) -> datetime.datetime:
    """Read a time given to a tool: a date-time, in the user's zone unless it has an offset.

    Args:
        value: An ISO 8601 date-time, such as ``2026-12-18T14:30``.
        name: The argument's name, for the error message.

    Returns:
        The time, in UTC.

    Raises:
        AgentToolsError: If it is not a date-time.
    """
    cleaned = value.strip()
    try:
        if "T" not in cleaned and " " not in cleaned:
            raise ValueError(cleaned)
        moment = datetime.datetime.fromisoformat(cleaned)
    except ValueError:
        raise AgentToolsError(
            f"{name} must be a date and time, such as 2026-12-18T14:30, got {value!r}."
        ) from None
    aware = moment if moment.tzinfo else moment.replace(tzinfo=local_zone())
    return aware.astimezone(datetime.UTC)


def _stamp(moment: datetime.datetime) -> str:
    """Write a time in UTC as the service and the tools' results do.

    Args:
        moment: An aware time.

    Returns:
        ``YYYY-MM-DDTHH:MM:SSZ``.
    """
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(route: JsonObject, key: str) -> int:
    """Read a duration the service writes as seconds with an ``s``, such as ``"754s"``.

    Args:
        route: One route.
        key: ``duration`` or ``staticDuration``.

    Returns:
        Whole seconds; 0 when missing or malformed.
    """
    raw = (text(route, key) or "").removesuffix("s")
    try:
        return math.ceil(float(raw))
    except ValueError:
        return 0


class Travel:
    """Works out driving times through an ``ApiClient``.

    Attributes:
        settings: The product's settings.
    """

    def __init__(self, api: ApiClient, settings: TravelSettings) -> None:
        """Create the client.

        Args:
            api: The adapter connected to the routing service.
            settings: The product's settings.
        """
        self._api = api
        self.settings = settings

    @property
    def base_url(self) -> str:
        """Address of the routing service."""
        return self._api.base_url

    def status(self, token_source: str) -> TravelStatus:
        """Describe the user's places and the settings.

        Args:
            token_source: Where the API key was found.

        Returns:
            The description.
        """
        return TravelStatus(
            base_url=self.base_url,
            token_source=token_source,
            places=[Place(name=n, address=a) for n, a in self.settings.places.items()],
            working_from=self.settings.working_from,
            buffer_minutes=self.settings.buffer_minutes,
            traffic=self.settings.traffic,
        )

    def place(self, given: str | None) -> tuple[str, str]:
        """Find the address of a place, given by its name or as an address.

        Args:
            given: A place's name (home, office), an address, or None for where the user
                works from.

        Returns:
            What to call it, and its address.

        Raises:
            AgentToolsError: If nothing is given and no ``working_from`` is set.
        """
        cleaned = (given or "").strip()
        if not cleaned:
            if self.settings.working_from is None:
                raise AgentToolsError(
                    f"Say where the drive starts or ends: no working_from is set in [{TABLE}]."
                )
            cleaned = self.settings.working_from
        name = cleaned.lower()
        if name in self.settings.places:
            return name, self.settings.places[name]
        return cleaned, cleaned

    async def _route(
        self, origin: str, destination: str, departure: datetime.datetime | None, traffic: bool
    ) -> JsonObject:
        """Ask for one driving route.

        Args:
            origin: Address the drive starts from.
            destination: Address it ends at.
            departure: When it starts; None for now.
            traffic: Allow for the traffic expected at departure.

        Returns:
            The route.

        Raises:
            AgentToolsError: If there is no route or the request fails.
        """
        payload: dict[str, JsonValue] = {
            "origin": {"address": origin},
            "destination": {"address": destination},
            "travelMode": "DRIVE",
            "routingPreference": "TRAFFIC_AWARE" if traffic else "TRAFFIC_UNAWARE",
        }
        if departure is not None:
            payload["departureTime"] = _stamp(departure)
        body = as_object(await self._api.query(ROUTE_PATH, payload), "route")
        routes = body.get("routes")
        if not isinstance(routes, list) or not routes:
            raise NotFoundError(
                "The routing service found no driving route between those two places; check "
                "both addresses."
            )
        return as_object(routes[0], "route")

    async def drive_time(
        self,
        origin: str | None = None,
        destination: str | None = None,
        arrive_by: str | None = None,
        depart_at: str | None = None,
    ) -> DriveTime:
        """Work out a drive between two places.

        With ``arrive_by``, the drive is timed for the traffic expected when it must
        set out: a first request finds the typical time, a second asks for the drive
        leaving that long before ``arrive_by``.

        Args:
            origin: Where it starts: a place's name or an address; None for working_from.
            destination: Where it ends; None for working_from.
            arrive_by: When it must arrive, a date-time.
            depart_at: When it starts, a date-time; not with ``arrive_by``.

        Returns:
            The drive.

        Raises:
            AgentToolsError: If the arguments are invalid or the service fails.
        """
        if arrive_by and depart_at:
            raise AgentToolsError("Give arrive_by or depart_at, not both.")
        start_name, start = self.place(origin)
        end_name, end = self.place(destination)
        now = datetime.datetime.now(datetime.UTC)
        arrive = _when(arrive_by, "arrive_by") if arrive_by else None
        departure = _when(depart_at, "depart_at") if depart_at else None
        traffic = self.settings.traffic
        if arrive is not None:
            typical = _seconds(await self._route(start, end, None, False), "staticDuration")
            departure = arrive - datetime.timedelta(seconds=typical)
        when = departure if departure is not None and departure > now else None
        route = await self._route(start, end, when if traffic else None, traffic)
        seconds = _seconds(route, "duration")
        minutes = math.ceil(seconds / 60)
        meters = number(route, "distanceMeters") or 0
        buffer = self.settings.buffer_minutes
        leave = _stamp(arrive - datetime.timedelta(minutes=minutes + buffer)) if arrive else None
        return DriveTime(
            origin=start_name,
            origin_address=start,
            destination=end_name,
            destination_address=end,
            minutes=minutes,
            typical_minutes=math.ceil(_seconds(route, "staticDuration") / 60) or minutes,
            distance_km=round(meters / 1000, 1),
            distance_miles=round(meters / 1609.344, 1),
            buffer_minutes=buffer,
            block_minutes=minutes + buffer,
            depart_at=_stamp(departure) if departure is not None and arrive is None else None,
            arrive_by=_stamp(arrive) if arrive else None,
            leave_by=leave,
            traffic_for=("departure" if when else "now") if traffic else "none",
        )

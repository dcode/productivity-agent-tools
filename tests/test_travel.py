"""Tests for the travel product: driving times from a fake routing service."""

import datetime
import json
from collections.abc import Mapping
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from structlog.testing import capture_logs

from productivity_agent_tools.config import parse_settings
from productivity_agent_tools.errors import (
    AgentToolsError,
    ApiError,
    AuthenticationError,
    ConfigError,
    NotFoundError,
    PermissionDeniedError,
)
from productivity_agent_tools.server import Connected, build_server
from productivity_agent_tools.tokens import TokenSources
from productivity_agent_tools.travel import client as travel_client
from productivity_agent_tools.travel.client import (
    FIELD_MASK,
    KEY_HEADER,
    ROUTE_PATH,
    RoutesAdapter,
    Travel,
    _seconds,
    _when,
    api_key,
)
from productivity_agent_tools.travel.product import PRODUCT, doctor
from productivity_agent_tools.travel.settings import (
    DEFAULT_BASE_URL,
    DEFAULT_BUFFER_MINUTES,
    TravelSettings,
    parse_travel_settings,
)

KEY = "AIza-test-key-0123456789"
HOME = "12 Elm St, Springfield, IL"
OFFICE = "400 Center Ave, Springfield, IL"
PLACES = {"places": {"Home": HOME, "office": OFFICE}}
NOW = datetime.datetime(2026, 12, 18, 14, 0, tzinfo=datetime.UTC)


class FakeRoutes:
    """A routing service: 25 minutes typical, 32 in traffic, 18.2 km."""

    def __init__(self, answer: httpx.Response | None = None) -> None:
        self.bodies: list[dict[str, object]] = []
        self.answer = answer

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == ROUTE_PATH
        assert request.headers[KEY_HEADER] == KEY
        assert request.headers["X-Goog-FieldMask"] == FIELD_MASK
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.answer is not None:
            return self.answer
        route: dict[str, object] = {"distanceMeters": 18_200, "staticDuration": "1500s"}
        if body["routingPreference"] == "TRAFFIC_AWARE":
            route["duration"] = "1920s"
        else:
            route["duration"] = "1500s"
        return httpx.Response(200, json={"routes": [route]})


def adapter(fake: FakeRoutes) -> RoutesAdapter:
    async def headers() -> Mapping[str, str]:
        return {KEY_HEADER: KEY}

    return RoutesAdapter(
        base_url=DEFAULT_BASE_URL,
        credentials=headers,
        transport=httpx.MockTransport(fake.handler),
    )


@pytest.fixture(autouse=True)
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> Frozen:
            return cls.fromtimestamp(NOW.timestamp(), tz)

    monkeypatch.setattr(travel_client.datetime, "datetime", Frozen)
    monkeypatch.setattr(travel_client, "local_zone", lambda: ZoneInfo("America/Chicago"))


def travel(fake: FakeRoutes, **raw: object) -> Travel:
    return Travel(adapter(fake), parse_travel_settings({**PLACES, **raw}))


# Settings


def test_settings_defaults() -> None:
    plain = parse_travel_settings({})
    assert plain == TravelSettings(base_url=DEFAULT_BASE_URL)
    assert (plain.working_from, plain.buffer_minutes, plain.traffic) == (
        None,
        DEFAULT_BUFFER_MINUTES,
        True,
    )
    # A top-level base_url meant for another service does not reach this product.
    resolved = parse_settings(
        {"base_url": "https://jira.example", "travel": {}},
        parsers={"travel": PRODUCT.parse_settings},
    )
    assert resolved.connection_for(resolved.products["travel"]).base_url == DEFAULT_BASE_URL


def test_places_and_working_from() -> None:
    settings = parse_travel_settings(PLACES)
    assert settings.places == {"home": HOME, "office": OFFICE}
    assert settings.working_from == "home"  # home, when there is one
    chosen = parse_travel_settings(
        {**PLACES, "working_from": " Office ", "buffer_minutes": 0, "traffic": False}
    )
    assert (chosen.working_from, chosen.buffer_minutes, chosen.traffic) == ("office", 0, False)
    assert parse_travel_settings({"places": {"lab": OFFICE}}).working_from is None


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"places": "home"}, r"\[travel\.places\] must be a table"),
        ({"places": {"home": ""}}, "'travel.places.home' must be an address"),
        ({"places": {"home": 3}}, "'travel.places.home' must be an address"),
        ({**PLACES, "working_from": "cabin"}, "'cabin', which is not in"),
        ({"working_from": "home"}, r"places: none yet"),
        ({**PLACES, "working_from": 1}, "must be a place's name"),
        ({"buffer_minutes": -1}, "buffer_minutes' must be a whole number"),
        ({"buffer_minutes": True}, "buffer_minutes' must be a whole number"),
    ],
)
def test_bad_settings_are_refused(raw: dict[str, object], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_travel_settings(raw)


# The key


async def test_the_key_is_resolved_like_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAVEL_TOKEN", KEY)
    credential = await api_key("travel", TokenSources())
    assert await credential.headers() == {KEY_HEADER: KEY}
    assert (credential.source, credential.label) == ("environment variable TRAVEL_TOKEN", "API key")
    assert KEY not in repr(credential)


# Drives


async def test_a_drive_to_an_appointment_says_when_to_leave() -> None:
    fake = FakeRoutes()
    drive = await travel(fake).drive_time("home", "1 Main St", arrive_by="2026-12-18T14:30")
    # First the typical time, then the drive leaving that long before arrival, in traffic.
    assert [body["routingPreference"] for body in fake.bodies] == [
        "TRAFFIC_UNAWARE",
        "TRAFFIC_AWARE",
    ]
    assert "departureTime" not in fake.bodies[0]
    assert fake.bodies[1]["departureTime"] == "2026-12-18T20:05:00Z"
    assert fake.bodies[1]["origin"] == {"address": HOME}
    assert fake.bodies[1]["destination"] == {"address": "1 Main St"}
    assert fake.bodies[1]["travelMode"] == "DRIVE"
    assert drive.model_dump() == {
        "origin": "home",
        "origin_address": HOME,
        "destination": "1 Main St",
        "destination_address": "1 Main St",
        "minutes": 32,
        "typical_minutes": 25,
        "distance_km": 18.2,
        "distance_miles": 11.3,
        "buffer_minutes": 10,
        "block_minutes": 42,
        "depart_at": None,
        "arrive_by": "2026-12-18T20:30:00Z",
        "leave_by": "2026-12-18T19:48:00Z",
        "traffic_for": "departure",
    }


async def test_a_drive_back_starts_when_given_and_defaults_to_working_from() -> None:
    fake = FakeRoutes()
    drive = await travel(fake, working_from="office").drive_time(
        "1 Main St", depart_at="2026-12-18T21:00:00Z"
    )
    assert len(fake.bodies) == 1
    assert fake.bodies[0]["departureTime"] == "2026-12-18T21:00:00Z"
    assert (drive.destination, drive.destination_address) == ("office", OFFICE)
    assert (drive.depart_at, drive.arrive_by, drive.leave_by) == (
        "2026-12-18T21:00:00Z",
        None,
        None,
    )


async def test_a_past_or_missing_time_uses_traffic_now() -> None:
    fake = FakeRoutes()
    past = await travel(fake).drive_time("home", "office", depart_at="2026-12-18T07:00")
    now = await travel(fake).drive_time("HOME", "office")
    assert [("departureTime" in body) for body in fake.bodies] == [False, False]
    assert (past.traffic_for, now.traffic_for) == ("now", "now")
    assert past.depart_at == "2026-12-18T13:00:00Z"
    assert now.depart_at is None


async def test_without_traffic_the_typical_time_is_used() -> None:
    fake = FakeRoutes()
    drive = await travel(fake, traffic=False).drive_time(
        "home", "office", arrive_by="2026-12-18T14:30"
    )
    assert [body["routingPreference"] for body in fake.bodies] == ["TRAFFIC_UNAWARE"] * 2
    assert all("departureTime" not in body for body in fake.bodies)
    assert (drive.minutes, drive.traffic_for) == (25, "none")


async def test_a_route_without_durations_is_read_as_zero() -> None:
    fake = FakeRoutes(httpx.Response(200, json={"routes": [{"duration": "soon"}]}))
    drive = await travel(fake).drive_time("home", "office")
    assert (drive.minutes, drive.typical_minutes, drive.distance_km) == (0, 0, 0.0)
    assert _seconds({"duration": "61.2s"}, "duration") == 62


async def test_bad_drives_are_refused() -> None:
    fake = FakeRoutes()
    trip = travel(fake)
    with pytest.raises(AgentToolsError, match="not both"):
        await trip.drive_time("home", "office", "2026-12-18T14:30", "2026-12-18T14:00")
    with pytest.raises(AgentToolsError, match="arrive_by must be a date and time"):
        await trip.drive_time("home", "office", arrive_by="2026-12-18")
    with pytest.raises(AgentToolsError, match="no working_from is set"):
        await Travel(adapter(fake), parse_travel_settings({})).drive_time(None, "office")
    assert fake.bodies == []


def test_times_without_an_offset_are_local() -> None:
    assert _when("2026-12-18 08:00", "x").isoformat() == "2026-12-18T14:00:00+00:00"


@pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
        (httpx.Response(200, json={}), NotFoundError, "found no driving route"),
        (httpx.Response(200, json={"routes": []}), NotFoundError, "found no driving route"),
        (
            httpx.Response(400, json={"error": {"message": "Bad address"}}),
            ApiError,
            r"returned 400\. \(Bad address\)",
        ),
        (httpx.Response(401, json={}), AuthenticationError, "set-token travel"),
        (httpx.Response(403, text="no"), PermissionDeniedError, "Routes API not enabled"),
        (httpx.Response(429, json={}), ApiError, "rate-limiting"),
        (httpx.Response(200, text="<html/>"), ApiError, "did not answer with JSON"),
        (httpx.Response(204), ApiError, "not a JSON object|route"),
    ],
)
async def test_service_failures_are_explained(
    answer: httpx.Response, error: type[AgentToolsError], message: str
) -> None:
    fake = FakeRoutes(answer)
    with capture_logs() as events, pytest.raises(error, match=message):
        await travel(fake).drive_time("home", "office")
    assert HOME not in repr(events) and KEY not in repr(events)


async def test_the_adapter_returns_text_when_asked() -> None:
    def plain(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="ok")

    async def headers() -> Mapping[str, str]:
        return {}

    async with RoutesAdapter(
        base_url=DEFAULT_BASE_URL, credentials=headers, transport=httpx.MockTransport(plain)
    ) as api:
        assert await api.get_text("/x") == "ok"


# The tools and doctor


async def call(fake: FakeRoutes, tool: str, arguments: dict[str, object]) -> object:
    settings = parse_settings({"travel": PLACES}, parsers={"travel": PRODUCT.parse_settings})
    async with adapter(fake) as api:
        server = build_server(
            settings,
            {"travel": Connected(api, "system keychain")},
            products={"travel": PRODUCT},
            integrations=[],
        )
        result = await server.call_tool(tool, arguments)
    assert isinstance(result, CallToolResult)
    return result.structured_content


async def test_status_lists_the_places() -> None:
    assert await call(FakeRoutes(), "travel_status", {}) == {
        "base_url": DEFAULT_BASE_URL,
        "token_source": "system keychain",
        "places": [{"name": "home", "address": HOME}, {"name": "office", "address": OFFICE}],
        "working_from": "home",
        "buffer_minutes": 10,
        "traffic": True,
    }


async def test_drive_time_tool() -> None:
    result = await call(FakeRoutes(), "travel_drive_time", {"destination": "office"})
    assert isinstance(result, dict)
    assert (result["origin"], result["destination"], result["block_minutes"]) == (
        "home",
        "office",
        42,
    )
    with pytest.raises(ToolError, match="not both"):
        await call(
            FakeRoutes(), "travel_drive_time", {"arrive_by": "2026-12-18T09:00", "depart_at": "x"}
        )


async def test_the_agent_is_told_to_estimate_when_the_service_fails() -> None:
    assert "estimate the drive yourself" in PRODUCT.instructions
    assert PRODUCT.token_label == "routing service API key"


async def test_doctor_routes_between_the_first_two_places() -> None:
    lines = [line async for line in doctor(travel(FakeRoutes()))]
    assert lines == [
        "2 places (home, office); working_from: home",
        f"route home to office: 32 min ({DEFAULT_BASE_URL})",
    ]
    lonely = Travel(adapter(FakeRoutes()), parse_travel_settings({}))
    assert [line async for line in doctor(lonely)] == [
        "0 places (none); working_from: not set",
        "add two places to [travel.places] to test a route",
    ]

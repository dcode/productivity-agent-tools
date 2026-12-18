"""Tests for where the user works on a day, read from Outlook's GraphQL gateway."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp.types import CallToolResult

from productivity_agent_tools.config import parse_settings
from productivity_agent_tools.credentials import bearer_token
from productivity_agent_tools.errors import AgentToolsError, ApiError, ConfigError
from productivity_agent_tools.microsoft import calendar_client, calendar_product
from productivity_agent_tools.microsoft.calendar_client import OutlookCalendarClient
from productivity_agent_tools.microsoft.outlook import OutlookClient
from productivity_agent_tools.microsoft.outlook_settings import (
    OutlookSettings,
    parse_outlook_settings,
)
from productivity_agent_tools.server import Connected, build_server

BASE = "https://outlook.example.us/api/v2.0"
GATEWAY = "https://outlook.example.us/outlookgatewayb2/graphql"
CHICAGO = ZoneInfo("America/Chicago")


def segment(kind: str | None, start: str, end: str, place: str | None = None) -> dict[str, object]:
    """One working-hours segment as the gateway sends it."""
    item: dict[str, object] = {
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        "workLocationDetails": {"displayName": place} if place else None,
        "isAllDay": False,
    }
    if kind is not None:
        item["workLocationType"] = kind
    return item


def view(*segments: dict[str, object]) -> dict[str, object]:
    """The gateway's answer to the WorkingHours query."""
    return {"data": {"flexibleWorkingHoursView": {"segments": list(segments)}}}


class FakeOutlook:
    """Answers /me and the GraphQL gateway, and records what was asked."""

    def __init__(self, answer: object, me: dict[str, object] | None = None) -> None:
        self.answer = answer
        self.me = me if me is not None else {"EmailAddress": "pat@example.mil"}
        self.queries: list[tuple[str, dict[str, object]]] = []
        self.me_reads = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v2.0/me":
            self.me_reads += 1
            return httpx.Response(200, json=self.me)
        if request.method == "POST" and request.url.path.endswith("/outlookgatewayb2/graphql"):
            self.queries.append((str(request.url), json.loads(request.content)))
            return httpx.Response(
                200,
                content=json.dumps(self.answer),
                headers={"content-type": "application/graphql-response+json"},
            )
        return httpx.Response(404, json={"error": {"message": "unknown"}})


def calendar(fake: FakeOutlook, settings: OutlookSettings | None = None) -> OutlookCalendarClient:
    api = OutlookClient(
        base_url=BASE, credentials=bearer_token("t"), transport=httpx.MockTransport(fake.handler)
    )
    return OutlookCalendarClient(api, settings or OutlookSettings())


@pytest.fixture(autouse=True)
def chicago(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_client, "local_zone", lambda: CHICAGO)


async def test_the_day_is_read_from_the_gateway_on_the_api_host() -> None:
    fake = FakeOutlook(
        view(
            segment("Remote", "2026-12-18T13:00:00-06:00", "2026-12-18T17:00:00-06:00"),
            segment("Remote", "2026-12-18T08:00:00-06:00", "2026-12-18T12:00:00-06:00", "Home"),
        )
    )
    found = await calendar(fake).work_location("2026-12-18")
    assert (found.date, found.location) == ("2026-12-18", "remote")
    assert [s.start for s in found.segments] == [
        "2026-12-18T08:00:00-06:00",
        "2026-12-18T13:00:00-06:00",
    ]
    assert (found.segments[0].place, found.segments[0].all_day) == ("Home", False)
    url, sent = fake.queries[0]
    assert url == GATEWAY
    assert sent["operationName"] == "WorkingHours"
    assert "flexibleWorkingHoursView" in str(sent["query"])
    assert sent["variables"] == {
        "request": {
            "mailboxId": "pat@example.mil",
            "startView": "2026-12-18T06:00:00.000Z",
            "endView": "2026-12-19T06:00:00.000Z",
        }
    }


async def test_the_mailbox_is_read_once() -> None:
    fake = FakeOutlook(view())
    client = calendar(fake)
    await client.work_location("2026-12-18")
    await client.work_location("2026-12-19")
    assert (fake.me_reads, len(fake.queries)) == (1, 2)


async def test_today_is_the_default_day() -> None:
    fake = FakeOutlook(view())
    found = await calendar(fake).work_location()
    assert found.date == datetime.now(CHICAGO).date().isoformat()
    assert found.location is None


async def test_a_configured_gateway_is_used() -> None:
    fake = FakeOutlook(view())
    other = "https://webmail.example.mil/outlookgatewayb2/graphql"
    await calendar(fake, OutlookSettings(gateway_url=other)).work_location("2026-12-18")
    assert fake.queries[0][0] == other


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        (["Office"], "office"),
        (["TimeOff"], "time_off"),
        (["Unspecified"], "unspecified"),
        ([None], "unspecified"),
        (["Office", "Remote"], "mixed"),
    ],
)
async def test_the_day_adds_up_to_one_location(kinds: list[str | None], expected: str) -> None:
    segments = [
        segment(kind, f"2026-12-18T{8 + 4 * n:02d}:00:00-06:00", "x")
        for n, kind in enumerate(kinds)
    ]
    found = await calendar(FakeOutlook(view(*segments))).work_location("2026-12-18")
    assert found.location == expected


async def test_a_batched_answer_is_read() -> None:
    fake = FakeOutlook([view(segment("Office", "2026-12-18T08:00:00-06:00", "x"))])
    assert (await calendar(fake).work_location("2026-12-18")).location == "office"


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"errors": [{"message": "Not authorized"}, {}]}, "Not authorized; no reason given"),
        ({"data": None}, "sent no working hours"),
        ([], "sent no working hours"),
    ],
)
async def test_gateway_failures_are_explained(answer: object, message: str) -> None:
    with pytest.raises(ApiError, match=message):
        await calendar(FakeOutlook(answer)).work_location("2026-12-18")


async def test_a_bad_day_is_refused() -> None:
    with pytest.raises(AgentToolsError, match="day must be a date"):
        await calendar(FakeOutlook(view())).work_location("tomorrow")


async def test_a_mailbox_without_an_address_is_explained() -> None:
    with pytest.raises(ApiError, match="which mailbox is yours"):
        await calendar(FakeOutlook(view(), me={})).work_location("2026-12-18")


def test_the_gateway_can_be_set_in_the_table() -> None:
    settings = parse_outlook_settings(
        {"gateway_url": " https://webmail.example.mil/outlookgatewayb2/graphql/ "},
        "outlook_calendar",
    )
    assert settings.gateway_url == "https://webmail.example.mil/outlookgatewayb2/graphql"
    assert parse_outlook_settings({}, "outlook_calendar").gateway_url is None


@pytest.mark.parametrize("bad", ["http://webmail.example.mil/graphql", 5])
def test_a_bad_gateway_is_refused(bad: object) -> None:
    with pytest.raises(ConfigError, match=r"outlook_calendar\.gateway_url"):
        parse_outlook_settings({"gateway_url": bad}, "outlook_calendar")


async def test_the_tool_reports_the_work_location() -> None:
    fake = FakeOutlook(view(segment("Office", "2026-12-18T08:00:00-06:00", "x")))
    settings = parse_settings(
        {"base_url": BASE, "outlook_calendar": {}},
        parsers={"outlook_calendar": calendar_product.PRODUCT.parse_settings},
    )
    api = OutlookClient(
        base_url=BASE, credentials=bearer_token("t"), transport=httpx.MockTransport(fake.handler)
    )
    async with api:
        server = build_server(
            settings,
            {"outlook_calendar": Connected(api, "keychain")},
            products={"outlook_calendar": calendar_product.PRODUCT},
            integrations=[],
        )
        result = await server.call_tool("outlook_calendar_work_location", {"day": "2026-12-18"})
    assert isinstance(result, CallToolResult)
    assert isinstance(result.structured_content, dict)
    assert result.structured_content["location"] == "office"


def test_the_agent_is_told_to_carry_on_without_it() -> None:
    assert "outlook_calendar_work_location" in calendar_product.INSTRUCTIONS
    assert "carry on without it" in calendar_product.INSTRUCTIONS

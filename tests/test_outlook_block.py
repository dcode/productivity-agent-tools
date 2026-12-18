"""Tests for the Outlook calendar's one write, blocking time, and event addresses."""

import json
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from productivity_agent_tools.config import parse_settings
from productivity_agent_tools.credentials import bearer_token
from productivity_agent_tools.errors import AgentToolsError
from productivity_agent_tools.microsoft import calendar_client, calendar_product
from productivity_agent_tools.microsoft.calendar_client import OutlookCalendarClient, _when
from productivity_agent_tools.microsoft.outlook import OutlookClient
from productivity_agent_tools.microsoft.outlook_settings import OutlookSettings
from productivity_agent_tools.server import Connected, build_server

BASE = "https://outlook.example.us/api/v2.0"
DENTIST: dict[str, object] = {
    "Id": "ev9",
    "Subject": "Dentist",
    "Start": {"DateTime": "2026-12-18T20:00:00.0000000", "TimeZone": "UTC"},
    "End": {"DateTime": "2026-12-18T21:00:00.0000000", "TimeZone": "UTC"},
    "Location": {
        "DisplayName": "Smile Dental",
        "Address": {
            "Street": "1 Main St",
            "City": "Springfield",
            "State": "IL",
            "PostalCode": "62701",
            "CountryOrRegion": "United States",
        },
    },
}
TRAVEL: dict[str, object] = {
    "Id": "ev10",
    "Subject": "Travel to dentist",
    "Start": {"DateTime": "2026-12-18T19:20:00.0000000", "TimeZone": "UTC"},
    "End": {"DateTime": "2026-12-18T20:00:00.0000000", "TimeZone": "UTC"},
    "WebLink": "https://owa/ev10",
}


class FakeCalendar:
    """Answers calendarview with the given events and records created ones."""

    def __init__(self, *events: dict[str, object]) -> None:
        self.events = list(events)
        self.created: list[dict[str, object]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2.0")
        if request.method == "GET" and path == "/me/calendarview":
            return httpx.Response(200, json={"value": self.events})
        if request.method == "POST" and path == "/me/events":
            body = json.loads(request.content)
            self.created.append(body)
            return httpx.Response(201, json={"Id": "new1", "WebLink": "https://owa/new1"})
        return httpx.Response(404, json={"error": {"message": "unknown"}})


def calendar(fake: FakeCalendar, *, dry_run: bool) -> OutlookCalendarClient:
    api = OutlookClient(
        base_url=BASE,
        credentials=bearer_token("t"),
        dry_run=dry_run,
        transport=httpx.MockTransport(fake.handler),
    )
    return OutlookCalendarClient(api, OutlookSettings())


@pytest.fixture(autouse=True)
def chicago(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_client, "local_zone", lambda: ZoneInfo("America/Chicago"))


async def test_events_carry_their_street_address() -> None:
    fake = FakeCalendar(DENTIST, TRAVEL)
    listed = await calendar(fake, dry_run=True).list_events("2026-12-18", "2026-12-18")
    assert [event.address for event in listed.events] == [
        "1 Main St, Springfield, IL, 62701, United States",
        None,
    ]


async def test_a_block_is_created_private_with_no_attendees() -> None:
    fake = FakeCalendar(DENTIST)
    blocked = await calendar(fake, dry_run=False).block_time(
        " Travel to dentist ", "2026-12-18T13:20", "2026-12-18T14:00", "oof", " 40 min drive "
    )
    assert fake.created == [
        {
            "Subject": "Travel to dentist",
            "Body": {"ContentType": "Text", "Content": "40 min drive"},
            "Start": {"DateTime": "2026-12-18T19:20:00", "TimeZone": "UTC"},
            "End": {"DateTime": "2026-12-18T20:00:00", "TimeZone": "UTC"},
            "ShowAs": "Oof",
            "Sensitivity": "Private",
            "IsReminderOn": False,
        }
    ]
    assert (blocked.sent, blocked.event_id, blocked.web_link, blocked.already_there) == (
        True,
        "new1",
        "https://owa/new1",
        False,
    )
    assert (blocked.start, blocked.end, blocked.show_as) == (
        "2026-12-18T19:20:00Z",
        "2026-12-18T20:00:00Z",
        "Oof",
    )
    assert "Blocked 2026-12-18T19:20:00Z" in blocked.message


async def test_dry_run_sends_nothing() -> None:
    fake = FakeCalendar()
    blocked = await calendar(fake, dry_run=True).block_time(
        "Out: dentist", "2026-12-18T19:20Z", "2026-12-18T21:00+00:00", "Busy"
    )
    assert fake.created == []
    assert (blocked.sent, blocked.dry_run, blocked.event_id) == (False, True, None)
    assert blocked.request.body["ShowAs"] == "Busy"
    assert blocked.request.body["Body"] == {"ContentType": "Text", "Content": ""}
    assert "DRY RUN" in blocked.message


async def test_a_block_already_there_is_not_made_again() -> None:
    fake = FakeCalendar(DENTIST, TRAVEL)
    blocked = await calendar(fake, dry_run=False).block_time(
        "Travel to dentist", "2026-12-18T13:20", "2026-12-18T14:00"
    )
    assert fake.created == []
    assert (blocked.already_there, blocked.sent, blocked.event_id) == (True, False, "ev10")
    assert blocked.web_link == "https://owa/ev10"
    # Same times but another subject, or same subject at other times, is a new block.
    other = await calendar(fake, dry_run=False).block_time(
        "Travel home", "2026-12-18T13:20", "2026-12-18T14:00"
    )
    moved = await calendar(fake, dry_run=False).block_time(
        "Travel to dentist", "2026-12-18T13:25", "2026-12-18T14:00"
    )
    assert (other.sent, moved.sent, len(fake.created)) == (True, True, 2)


@pytest.mark.parametrize(
    ("subject", "start", "end", "show_as", "message"),
    [
        ("  ", "2026-12-18T13:00", "2026-12-18T14:00", "Oof", "Give the block a subject"),
        ("x", "2026-12-18T13:00", "2026-12-18T14:00", "Free", "show_as must be one of Oof, Busy"),
        ("x", "2026-12-18", "2026-12-18T14:00", "Oof", "start must be a date and time"),
        ("x", "2026-12-18T13:00", "later", "Oof", "end must be a date and time"),
        ("x", "2026-12-18T14:00", "2026-12-18T14:00", "Oof", "end must be after its start"),
    ],
)
async def test_bad_blocks_are_refused(
    subject: str, start: str, end: str, show_as: str, message: str
) -> None:
    fake = FakeCalendar()
    with pytest.raises(AgentToolsError, match=message):
        await calendar(fake, dry_run=False).block_time(subject, start, end, show_as)
    assert fake.created == []


def test_times_without_an_offset_are_in_the_users_zone() -> None:
    assert _when("2026-12-18 13:20", "start").isoformat() == "2026-12-18T19:20:00+00:00"


async def call_block(fake: FakeCalendar, arguments: dict[str, object]) -> dict[str, object]:
    settings = parse_settings(
        {"base_url": BASE, "outlook_calendar": {"dry_run": False}},
        parsers={"outlook_calendar": calendar_product.PRODUCT.parse_settings},
    )
    api = OutlookClient(
        base_url=BASE,
        credentials=bearer_token("t"),
        dry_run=False,
        transport=httpx.MockTransport(fake.handler),
    )
    async with api:
        server = build_server(
            settings,
            {"outlook_calendar": Connected(api, "keychain")},
            products={"outlook_calendar": calendar_product.PRODUCT},
            integrations=[],
        )
        first = await server.call_tool("outlook_calendar_block_time", arguments)
        again = await server.call_tool("outlook_calendar_block_time", arguments)
    assert isinstance(first, CallToolResult) and isinstance(again, CallToolResult)
    assert isinstance(first.structured_content, dict)
    assert isinstance(again.structured_content, dict)
    assert again.structured_content["repeat_suppressed"] is True
    return first.structured_content


async def test_the_tool_blocks_once_even_when_called_twice() -> None:
    fake = FakeCalendar()
    result = await call_block(
        fake,
        {"subject": "Travel to dentist", "start": "2026-12-18T13:20", "end": "2026-12-18T14:00"},
    )
    assert (result["sent"], result["show_as"], len(fake.created)) == (True, "Oof", 1)


async def test_the_tool_reports_bad_arguments() -> None:
    fake = FakeCalendar()
    with pytest.raises(ToolError, match="Give the block a subject"):
        await call_block(fake, {"subject": "", "start": "2026-12-18T13:20", "end": "x"})


def test_the_agent_is_told_to_block_time_only_when_asked() -> None:
    assert "only when the user asks" in calendar_product.INSTRUCTIONS

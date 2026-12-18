"""Tests for the ics_calendar product: a private iCalendar feed, read-only.

The feed is served by an httpx.MockTransport; nothing here contacts a real server.
"""

import datetime
from collections.abc import Callable, Mapping
from zoneinfo import ZoneInfo

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from structlog.testing import capture_logs

from productivity_agent_tools.config import Connection, parse_settings
from productivity_agent_tools.errors import (
    AgentToolsError,
    ApiError,
    AuthenticationError,
    ConfigError,
    ConnectivityError,
    NotFoundError,
    TokenNotFoundError,
)
from productivity_agent_tools.ics import client as ics_client
from productivity_agent_tools.ics.client import (
    _CANCELED,
    IcsCalendar,
    _bound,
    _moment,
    _sort_key,
)
from productivity_agent_tools.ics.feed import (
    FEED_ADDRESS,
    FeedAdapter,
    feed_address,
    https_address,
)
from productivity_agent_tools.ics.product import PRODUCT, doctor
from productivity_agent_tools.ics.settings import (
    DEFAULT_LABEL,
    DEFAULT_MAX_RESULTS,
    IcsSettings,
    parse_ics_settings,
)
from productivity_agent_tools.server import Connected, build_server
from productivity_agent_tools.tokens import TokenSources

BASE = "https://calendar.example"
SECRET = "private-0123456789abcdef"
ADDRESS = f"{BASE}/calendar/ical/pat%40example.com/{SECRET}/basic.ics"
CHICAGO = ZoneInfo("America/Chicago")

# STATUS is written from the client's constant: RFC 5545 spells it the British way.
FEED = f"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Example//Feed//EN
X-WR-CALNAME:Pat Example
X-WR-TIMEZONE:America/Chicago
BEGIN:VEVENT
UID:practice@example
SUMMARY:Practice
LOCATION:Field 3
DTSTART;TZID=America/Chicago:20261214T173000
DTEND;TZID=America/Chicago:20261214T183000
RRULE:FREQ=WEEKLY;BYDAY=MO,FR
END:VEVENT
BEGIN:VEVENT
UID:holiday@example
SUMMARY:Day off
DTSTART;VALUE=DATE:20261218
DTEND;VALUE=DATE:20261219
TRANSP:TRANSPARENT
END:VEVENT
BEGIN:VEVENT
UID:dentist@example
SUMMARY:Dentist
DTSTART:20261218T150000Z
DTEND:20261218T160000Z
STATUS:TENTATIVE
END:VEVENT
BEGIN:VEVENT
UID:dropped@example
SUMMARY:Dropped
DTSTART:20261218T200000Z
DTEND:20261218T210000Z
STATUS:{_CANCELED}
END:VEVENT
BEGIN:VEVENT
UID:untitled@example
DTSTART:20261219T150000Z
DTEND:20261219T160000Z
END:VEVENT
END:VCALENDAR
"""

# No X-WR-TIMEZONE or calendar name: its floating time is in the configured zone.
FLOATING = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Example//Feed//EN
BEGIN:VEVENT
UID:floating@example
SUMMARY:Floating
DTSTART:20261218T090000
DURATION:PT1H
END:VEVENT
END:VCALENDAR
"""


def settings(**values: object) -> IcsSettings:
    return parse_ics_settings({"base_url": BASE, "time_zone": "America/Chicago", **values})


def feed_server(
    body: str = FEED, status: int = 200, headers: Mapping[str, str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == ADDRESS
        assert FEED_ADDRESS not in request.headers
        assert "text/calendar" in request.headers["accept"]
        return httpx.Response(status, text=body, headers=headers)

    return answer


def adapter(
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    address: str = ADDRESS,
    *,
    dry_run: bool = True,
) -> FeedAdapter:
    async def provide() -> Mapping[str, str]:
        return {FEED_ADDRESS: address}

    return FeedAdapter(
        base_url=BASE,
        credentials=provide,
        token_name="ics_calendar",
        dry_run=dry_run,
        transport=httpx.MockTransport(handler or feed_server()),
    )


async def call(
    tool: str, arguments: dict[str, object], body: str = FEED
) -> dict[str, object] | None:
    resolved = parse_settings(
        {"ics_calendar": {"base_url": BASE, "time_zone": "America/Chicago"}},
        parsers={"ics_calendar": PRODUCT.parse_settings},
    )
    async with adapter(feed_server(body)) as api:
        server = build_server(
            resolved,
            {"ics_calendar": Connected(api, "system keychain")},
            products={"ics_calendar": PRODUCT},
            integrations=[],
        )
        result = await server.call_tool(tool, arguments)
    assert isinstance(result, CallToolResult)
    assert isinstance(result.structured_content, dict)
    return result.structured_content


# Settings


def test_settings_need_their_own_base_url() -> None:
    with pytest.raises(ConfigError, match=r"Add base_url to \[ics_calendar\]"):
        parse_ics_settings({})
    # A top-level base_url belongs to another service and is not borrowed.
    with pytest.raises(ConfigError, match=r"Add base_url to \[ics_calendar\]"):
        parse_settings(
            {"base_url": "https://jira.example", "ics_calendar": {}},
            parsers={"ics_calendar": PRODUCT.parse_settings},
        )


def test_settings_defaults_and_values() -> None:
    plain = parse_ics_settings({"base_url": f"{BASE}/"})
    assert (plain.base_url, plain.label, plain.time_zone, plain.default_max_results) == (
        BASE,
        DEFAULT_LABEL,
        None,
        DEFAULT_MAX_RESULTS,
    )
    assert parse_ics_settings({"base_url": BASE, "label": "  "}).label == DEFAULT_LABEL
    chosen = parse_ics_settings(
        {
            "base_url": BASE,
            "label": " Family ",
            "time_zone": " Europe/Berlin ",
            "default_max_results": 10,
        }
    )
    assert (chosen.label, chosen.time_zone, chosen.default_max_results) == (
        "Family",
        "Europe/Berlin",
        10,
    )
    assert chosen.zone() == ZoneInfo("Europe/Berlin")


def test_settings_without_a_zone_use_this_computers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    assert parse_ics_settings({"base_url": BASE}).zone() == ZoneInfo("Asia/Tokyo")


@pytest.mark.parametrize("zone", ["Mars/Olympus", "../etc"])
def test_settings_refuse_an_unknown_zone(zone: str) -> None:
    with pytest.raises(ConfigError, match="must be an IANA zone"):
        parse_ics_settings({"base_url": BASE, "time_zone": zone})


def test_settings_require_https() -> None:
    with pytest.raises(ConfigError, match="must start with https://"):
        parse_ics_settings({"base_url": "http://calendar.example"})


# The secret address


async def test_the_address_is_resolved_like_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ICS_CALENDAR_TOKEN", f"  {ADDRESS}  ")
    credential = await feed_address("ics_calendar", TokenSources())
    assert credential.source == "environment variable ICS_CALENDAR_TOKEN"
    assert credential.label == "feed address"
    assert await credential.headers() == {FEED_ADDRESS: ADDRESS}
    assert SECRET not in repr(credential)


async def test_a_missing_address_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ICS_CALENDAR_TOKEN", raising=False)
    monkeypatch.setattr("productivity_agent_tools.tokens._from_keychain", _nothing)
    with pytest.raises(TokenNotFoundError):
        await feed_address("ics_calendar", TokenSources())


async def _nothing(product: str) -> None:
    del product


def test_webcal_addresses_are_read_over_https() -> None:
    assert https_address("webcal://calendar.example/x.ics") == "https://calendar.example/x.ics"
    assert https_address(ADDRESS) == ADDRESS


async def test_a_webcal_address_is_fetched_over_https() -> None:
    async with adapter(address=ADDRESS.replace("https://", "webcal://")) as api:
        assert (await api.get_text("")).startswith("BEGIN:VCALENDAR")


@pytest.mark.parametrize(
    "address",
    ["", "https://elsewhere.example/basic.ics", f"{BASE}.evil.example/basic.ics", BASE],
)
async def test_an_address_off_the_configured_host_is_never_fetched(address: str) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"fetched {request.url}")

    async with adapter(refuse, address) as api:
        with pytest.raises(ConfigError, match=r"not on https://calendar\.example") as info:
            await api.get_text("")
    assert "set-token ics_calendar" in str(info.value)
    assert "basic.ics" not in str(info.value)


# The adapter


async def test_the_adapter_reads_only_the_feed() -> None:
    async with adapter() as api:
        assert (api.base_url, api.username) == (BASE, None)
        with pytest.raises(ApiError, match="only serves iCalendar text"):
            await api.get("/x")
        with pytest.raises(ApiError, match="only serves iCalendar text"):
            await api.query("/x", {})
        with pytest.raises(ApiError, match="nothing below its address"):
            await api.get_text("/other.ics")


async def test_writes_are_described_in_dry_run_and_refused_otherwise() -> None:
    async with adapter() as api:
        outcome = await api.write("PUT", "", {"a": 1})
        assert (outcome.sent, outcome.method, outcome.payload) == (False, "PUT", {"a": 1})
    async with adapter(dry_run=False) as api:
        with pytest.raises(ApiError, match="read-only"):
            await api.write("PUT", "", {})


def test_the_adapter_is_built_from_a_connection() -> None:
    async def provide() -> Mapping[str, str]:
        return {}

    connection = Connection(base_url=f"{BASE}/", timeout_seconds=5.0)
    made = FeedAdapter.from_connection(connection, provide, dry_run=False)
    assert (made.base_url, made.dry_run, made._token_name) == (BASE, False, "ics_calendar")


async def test_the_adapter_closes_its_connections() -> None:
    async def provide() -> Mapping[str, str]:
        return {}

    made = FeedAdapter(base_url=BASE, credentials=provide, token_name="ics_calendar")
    await made.aclose()
    assert made._http.is_closed


@pytest.mark.parametrize(
    ("status", "error", "message"),
    [
        (401, AuthenticationError, r"refused the feed address \(401\)"),
        (403, AuthenticationError, r"refused the feed address \(403\)"),
        (404, NotFoundError, r"has no feed at the stored address \(404\)"),
        (410, NotFoundError, r"has no feed at the stored address \(410\)"),
        (500, ApiError, "returned 500 for the feed"),
    ],
)
async def test_failures_are_explained_without_the_address(
    status: int, error: type[AgentToolsError], message: str
) -> None:
    async with adapter(feed_server("nope", status)) as api:
        with capture_logs() as events, pytest.raises(error, match=message) as info:
            await api.get_text("")
    assert SECRET not in str(info.value)
    assert SECRET not in repr(events)
    assert events[0]["host"] == BASE


async def test_a_redirect_is_reported_not_followed() -> None:
    moved = feed_server("", 302, {"location": "https://login.example/signin?next=/x"})
    async with adapter(moved) as api:
        with pytest.raises(ApiError, match=r"redirect to https://login\.example,") as info:
            await api.get_text("")
    assert "next" not in str(info.value)


async def test_a_page_that_is_not_icalendar_is_refused() -> None:
    async with adapter(feed_server("<html>Sign in</html>")) as api:
        with pytest.raises(ApiError, match="did not return iCalendar data"):
            await api.get_text("")


@pytest.mark.parametrize(
    ("raised", "message"),
    [
        (httpx.ConnectTimeout("slow"), "Timed out reaching https://calendar.example"),
        (httpx.ConnectError("refused"), "Could not connect to https://calendar.example"),
        (
            httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"),
            "TLS certificate is not trusted",
        ),
    ],
)
async def test_connection_failures_name_only_the_host(
    raised: httpx.TransportError, message: str
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise raised

    async with adapter(fail) as api:
        with capture_logs() as events, pytest.raises(ConnectivityError, match=message) as info:
            await api.get_text("")
    assert SECRET not in str(info.value)
    assert info.value.__cause__ is None
    assert SECRET not in repr(events)


# The client


def test_bounds_read_dates_and_date_times() -> None:
    now = datetime.datetime(2026, 12, 18, 12, tzinfo=CHICAGO)
    assert _bound(None, now, CHICAGO, end=False) == now
    assert _bound("  ", now, CHICAGO, end=True) == now
    assert _bound("2026-12-18", now, CHICAGO, end=False) == datetime.datetime(
        2026, 12, 18, tzinfo=CHICAGO
    )
    assert _bound("2026-12-18", now, CHICAGO, end=True) == datetime.datetime(
        2026, 12, 19, tzinfo=CHICAGO
    )
    assert _bound("2026-12-18T09:30", now, CHICAGO, end=True) == datetime.datetime(
        2026, 12, 18, 9, 30, tzinfo=CHICAGO
    )
    assert _bound("2026-12-18 15:00Z", now, CHICAGO, end=False) == datetime.datetime(
        2026, 12, 18, 15, tzinfo=datetime.UTC
    )
    with pytest.raises(AgentToolsError, match="'soon' is not a date or date-time"):
        _bound("soon", now, CHICAGO, end=False)


def test_moments_are_dates_or_utc_times() -> None:
    assert _moment(datetime.date(2026, 12, 18), CHICAGO) == "2026-12-18"
    assert _moment(datetime.datetime(2026, 12, 18, 9), CHICAGO) == "2026-12-18T15:00:00Z"
    aware = datetime.datetime(2026, 12, 18, 9, tzinfo=datetime.UTC)
    assert _moment(aware, CHICAGO) == "2026-12-18T09:00:00Z"
    assert _sort_key(aware, CHICAGO) == aware
    assert _sort_key(datetime.datetime(2026, 12, 18, 9), CHICAGO).tzinfo == CHICAGO
    assert _sort_key(datetime.date(2026, 12, 18), CHICAGO) == datetime.datetime(
        2026, 12, 18, tzinfo=CHICAGO
    )


async def test_events_in_a_range_are_expanded_and_sorted() -> None:
    async with adapter() as api:
        calendar = IcsCalendar(api, settings(label="Home"))
        listed = await calendar.list_events("2026-12-18", "2026-12-20")
    assert (calendar.base_url, listed.calendar, listed.returned, listed.more_available) == (
        BASE,
        "Home",
        4,
        False,
    )
    rows = [event.model_dump(exclude_defaults=True) for event in listed.events]
    assert rows == [
        {
            "uid": "holiday@example",
            "title": "Day off",
            "start": "2026-12-18",
            "end": "2026-12-19",
            "all_day": True,
            "busy": False,
        },
        {
            "uid": "dentist@example",
            "title": "Dentist",
            "start": "2026-12-18T15:00:00Z",
            "end": "2026-12-18T16:00:00Z",
            "all_day": False,
            "busy": True,
            "tentative": True,
        },
        {
            "uid": "practice@example",
            "title": "Practice",
            "start": "2026-12-18T23:30:00Z",
            "end": "2026-12-19T00:30:00Z",
            "all_day": False,
            "busy": True,
            "recurring": True,
            "location": "Field 3",
        },
        {
            "uid": "untitled@example",
            "title": "(no title)",
            "start": "2026-12-19T15:00:00Z",
            "end": "2026-12-19T16:00:00Z",
            "all_day": False,
            "busy": True,
        },
    ]
    assert all(event.title != "Dropped" for event in listed.events)


async def test_the_row_cap_is_reported_and_bounded() -> None:
    async with adapter() as api:
        calendar = IcsCalendar(api, settings(default_max_results=2))
        capped = await calendar.list_events("2026-12-18", "2026-12-21")
        assert (capped.returned, capped.more_available) == (2, True)
        assert (await calendar.list_events("2026-12-18", "2026-12-21", 0)).returned == 2
        widest = await calendar.list_events("2026-12-01", "2027-02-28", 10_000)
    # Eleven weeks of practice twice a week and the three single events: under the cap.
    assert (widest.returned, widest.more_available) == (25, False)


async def test_the_range_defaults_to_the_next_week(monkeypatch: pytest.MonkeyPatch) -> None:
    class Frozen(datetime.datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> Frozen:
            return cls(2026, 12, 17, 12, tzinfo=tz)

    monkeypatch.setattr(ics_client.datetime, "datetime", Frozen)
    async with adapter() as api:
        listed = await IcsCalendar(api, settings()).list_events()
    # Practice on Fri 18 and Mon 21, the day off, the dentist and the untitled event.
    assert [event.uid for event in listed.events].count("practice@example") == 2
    assert listed.returned == 5


async def test_a_backward_range_is_refused() -> None:
    async with adapter() as api:
        with pytest.raises(AgentToolsError, match="must be after its start"):
            await IcsCalendar(api, settings()).list_events("2026-12-19T10:00", "2026-12-19T09:00")


async def test_floating_times_are_in_the_configured_zone() -> None:
    async with adapter(feed_server(FLOATING)) as api:
        listed = await IcsCalendar(api, settings()).list_events("2026-12-18", "2026-12-18")
        status = await IcsCalendar(api, settings()).status("env")
    assert [(event.start, event.end) for event in listed.events] == [
        ("2026-12-18T15:00:00Z", "2026-12-18T16:00:00Z")
    ]
    assert (status.calendar_name, status.time_zone, status.events_in_feed) == (None, None, 1)


async def test_a_feed_that_does_not_parse_is_reported() -> None:
    async with adapter(feed_server("BEGIN:VCALENDAR\nthis is not a content line\n")) as api:
        with pytest.raises(ApiError, match="is not valid iCalendar"):
            await IcsCalendar(api, settings()).calendar()


async def test_a_broken_series_is_skipped() -> None:
    broken = FEED.replace("RRULE:FREQ=WEEKLY;BYDAY=MO,FR", "RRULE:FREQ=SOMETIMES")
    async with adapter(feed_server(broken)) as api:
        listed = await IcsCalendar(api, settings()).list_events("2026-12-18", "2026-12-21")
    assert "practice@example" not in {event.uid for event in listed.events}
    assert listed.returned == 3


# The tools


async def test_status_describes_the_feed_without_its_address() -> None:
    result = await call("ics_calendar_status", {})
    assert result == {
        "base_url": BASE,
        "token_source": "system keychain",
        "label": "Personal",
        "calendar_name": "Pat Example",
        "time_zone": "America/Chicago",
        "events_in_feed": 5,
        "read_only": True,
    }
    assert SECRET not in repr(result)


async def test_list_events_tool() -> None:
    result = await call("ics_calendar_list_events", {"start": "2026-12-21", "end": "2026-12-21"})
    assert result is not None
    assert result["returned"] == 1
    assert result["events"] == [
        {
            "uid": "practice@example",
            "title": "Practice",
            "start": "2026-12-21T23:30:00Z",
            "end": "2026-12-22T00:30:00Z",
            "all_day": False,
            "busy": True,
            "tentative": False,
            "recurring": True,
            "location": "Field 3",
        }
    ]


async def test_tool_errors_reach_the_agent() -> None:
    with pytest.raises(ToolError, match="not a date or date-time"):
        await call("ics_calendar_list_events", {"start": "tomorrow-ish"})


def test_the_product_tells_the_agent_to_keep_events_private() -> None:
    assert PRODUCT.name == "ics_calendar"
    assert PRODUCT.token == "ics_calendar"
    assert "never copy" in PRODUCT.instructions
    assert "set-token ics_calendar" in PRODUCT.instructions
    assert PRODUCT.token_label.startswith("secret address")


async def test_doctor_reads_the_feed() -> None:
    async with adapter() as api:
        lines = [line async for line in doctor(IcsCalendar(api, settings()))]
    assert lines == [
        "read the Personal feed 'Pat Example' from https://calendar.example (5 events)"
    ]
    async with adapter(feed_server(FLOATING)) as api:
        lines = [line async for line in doctor(IcsCalendar(api, settings(label="Home")))]
    assert lines == ["read the Home feed from https://calendar.example (1 events)"]

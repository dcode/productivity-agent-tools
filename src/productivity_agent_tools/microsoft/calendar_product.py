"""The ``outlook_calendar`` product: Microsoft 365 calendar reads, and blocking time.

One of the two Outlook products of the Microsoft stopgap (see docs/ROADMAP.md).
It shares the ``microsoft`` keychain token with ``outlook_mail`` and uses the
Outlook REST API v2.0. Every tool but one is a read. The write,
``outlook_calendar_block_time``, makes an event with no attendees (such as travel
time), and dry-run blocks it like every other write.
"""

from collections.abc import AsyncIterator

from mcp.server.mcpserver import MCPServer

from productivity_agent_tools.microsoft.calendar_client import OutlookCalendarClient
from productivity_agent_tools.microsoft.credentials import microsoft_token
from productivity_agent_tools.microsoft.models import (
    BlockedTime,
    CalendarList,
    Event,
    EventList,
    OutlookStatus,
    QueryResult,
    WorkLocation,
)
from productivity_agent_tools.microsoft.odata import ODataQuery
from productivity_agent_tools.microsoft.outlook import OutlookClient
from productivity_agent_tools.microsoft.outlook_settings import (
    OutlookSettings,
    parse_outlook_settings,
)
from productivity_agent_tools.microsoft.reads import status
from productivity_agent_tools.payload import text
from productivity_agent_tools.products import RemoteProduct, ToolContext
from productivity_agent_tools.repeats import RepeatGuard
from productivity_agent_tools.tooling import READ, WRITE, anticipated
from productivity_agent_tools.writes import once

INSTRUCTIONS: str = (
    "The outlook_calendar_ tools read the user's Microsoft 365 calendar (events and "
    "calendars) read-only over the Outlook REST API. The user signs in with "
    "'productivity-agent-tools login microsoft', which lasts for the tenant's sign-in "
    "window (about 18 hours on some tenants); outlook_calendar_status says when it ends. "
    "When an outlook_calendar_ tool reports that the sign-in has expired or cannot be found, "
    "do not retry: ask the user to run 'productivity-agent-tools login microsoft' in a "
    "terminal, then continue. The one write, outlook_calendar_block_time, puts a private "
    "block with no attendees on the calendar (travel time, out of office); use it only when "
    "the user asks for that block on their calendar. Event addresses (address) are for "
    "working out travel. outlook_calendar_work_location says where the user works on a day "
    "(office, remote, time off) as set in Outlook; it goes through the Outlook web app's own "
    "gateway, so if it fails, carry on without it and ask the user where they are."
)


def register_calendar_tools(
    server: MCPServer,
    calendar: OutlookCalendarClient,
    context: ToolContext,
    repeats: RepeatGuard[BlockedTime] | None = None,
) -> None:
    """Add the Outlook calendar tools to a server.

    Args:
        server: The MCP server to add tools to.
        calendar: The calendar client the tools call.
        context: Dry-run and token source for the status tool.
        repeats: Suppresses identical writes made close together; a new one by default.
    """
    guard = repeats if repeats is not None else RepeatGuard[BlockedTime]()

    @server.tool(annotations=READ)
    @anticipated
    async def outlook_calendar_status() -> OutlookStatus:
        """Check the Outlook calendar connection: who is signed in, when, and until when.

        Call this first if another outlook_calendar_ tool fails, to see what is wrong,
        or to tell the user when they must sign in again. If the sign-in has
        expired, only the user can fix that: ask them to run
        'productivity-agent-tools login microsoft'.
        """
        source = await context.current_source()
        return status(calendar.base_url, await calendar.me(), source, dry_run=context.dry_run)

    @server.tool(annotations=READ)
    @anticipated
    async def outlook_calendar_list_calendars(max_results: int | None = None) -> CalendarList:
        """List the user's calendars, with the ids outlook_calendar_list_events accepts.

        Args:
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await calendar.list_calendars(max_results)

    @server.tool(annotations=READ)
    @anticipated
    async def outlook_calendar_list_events(
        start: str | None = None,
        end: str | None = None,
        calendar_id: str | None = None,
        max_results: int | None = None,
    ) -> EventList:
        """List calendar events in a date range, with recurring events expanded.

        Times come back normalized to UTC. Use outlook_calendar_get_event with
        an id to read an event's full body and attendees.

        Args:
            start: Start of the range, a date (2026-11-20) or date-time; leave out for now.
            end: End of the range; leave out for seven days after now.
            calendar_id: Limit to one calendar, from outlook_calendar_list_calendars;
                leave out for the default calendar.
            max_results: Maximum rows to return (default from config, at most 100).
        """
        return await calendar.list_events(start, end, calendar_id, max_results)

    @server.tool(annotations=READ)
    @anticipated
    async def outlook_calendar_query_events(
        filter: str | None = None,
        select: str | None = None,
        orderby: str | None = None,
        expand: str | None = None,
        top: int | None = None,
        skip: int | None = None,
        count: bool = False,
        calendar_id: str | None = None,
        max_chars: int | None = None,
    ) -> QueryResult:
        """Query events with OData v4 options, for what outlook_calendar_list_events cannot do.

        This reads the events themselves, so a recurring meeting is one item (its
        series master, Type "SeriesMaster") rather than one per occurrence; to see
        what is on the calendar on given days, use outlook_calendar_list_events.
        The options go to the Outlook REST API as written. Property names are
        PascalCase (Subject, Start/DateTime, End/DateTime, Organizer, Location,
        IsAllDay, ShowAs, Importance, Categories, Type), as results name them;
        camelCase is accepted too. String values go in single quotes. Examples:

        - Meetings a person organized: filter="Organizer/EmailAddress/Address eq
          'pat@example.mil'"
        - By subject: filter="contains(Subject, 'standup')"
        - Recurring series only: filter="Type eq 'SeriesMaster'"
        - With attendees: select="Subject,Start,Attendees"

        If the API answers "InefficientFilter" to a filter plus an orderby, put the
        orderby property first in the filter as well.

        Args:
            filter: OData $filter expression.
            select: Comma-separated properties to return; leave out for a compact set
                (no body, no attendees).
            orderby: OData $orderby, such as "Start/DateTime desc".
            expand: OData $expand, such as "Attachments($select=Name)".
            top: Rows per page (default from config, at most 100).
            skip: Rows to skip, for the next page: pass next_skip from the last result.
            count: True to have the API report the total number of matches.
            calendar_id: Limit to one calendar, from outlook_calendar_list_calendars;
                leave out for the default calendar.
            max_chars: Cut any long text value here (default 20000, at most 500000).
        """
        query = ODataQuery(
            filter=filter,
            select=select,
            orderby=orderby,
            expand=expand,
            top=top,
            skip=skip,
            count=count,
        )
        return await calendar.query_events(query, calendar_id, max_chars)

    @server.tool(annotations=READ)
    @anticipated
    async def outlook_calendar_get_event(event_id: str, max_chars: int | None = None) -> Event:
        """Read one event: its body (as text), attendees and their responses.

        Args:
            event_id: Event id, from outlook_calendar_list_events.
            max_chars: Cut the body here (default 20000, at most 500000).
        """
        return await calendar.get_event(event_id, max_chars)

    @server.tool(annotations=READ)
    @anticipated
    async def outlook_calendar_work_location(day: str | None = None) -> WorkLocation:
        """Say where the user works on a day (office, remote, time off), as Outlook shows it.

        This is the work location of the user's working hours in Outlook. Remote
        means away from the office, usually at home. A location the user gives you
        wins over this one.

        Args:
            day: The day, such as 2026-12-18; leave out for today in the user's time zone.
        """
        return await calendar.work_location(day)

    @server.tool(annotations=WRITE)
    @anticipated
    async def outlook_calendar_block_time(
        subject: str, start: str, end: str, show_as: str = "Oof", note: str | None = None
    ) -> BlockedTime:
        """Block time on the user's Outlook calendar, such as the drive to an appointment.

        Only when the user asks for the block on their calendar. It makes a private
        event with no attendees and no reminder, so nobody is invited or told. If an
        event with the same subject and times is already there, nothing is sent. In
        dry run nothing is created: say so.

        Args:
            subject: What the block is, such as "Travel to dentist" or "Out: dentist".
            start: When it starts, such as 2026-12-18T14:15; without an offset it is in
                the user's time zone.
            end: When it ends.
            show_as: "Oof" (out of office, the default) or "Busy".
            note: Text for the event's body, such as the route and drive time.
        """
        signature = ("block_time", subject.strip(), start.strip(), end.strip(), show_as.strip())
        return await once(
            guard, signature, lambda: calendar.block_time(subject, start, end, show_as, note)
        )


async def doctor(calendar: OutlookCalendarClient) -> AsyncIterator[str]:
    """Check that the Outlook token reads the mailbox account.

    Args:
        calendar: The calendar client.

    Yields:
        One line per check that passed.

    Raises:
        AgentToolsError: When a check fails.
    """
    me = await calendar.me()
    who = text(me, "DisplayName") or text(me, "EmailAddress")
    yield f"authenticated to {calendar.base_url} as {who} (calendar)"


PRODUCT: RemoteProduct[OutlookSettings, OutlookCalendarClient] = RemoteProduct(
    name="outlook_calendar",
    title="Outlook Calendar",
    instructions=INSTRUCTIONS,
    settings_type=OutlookSettings,
    adapter=OutlookClient.from_connection,
    parse_settings=lambda raw: parse_outlook_settings(raw, "outlook_calendar"),
    make_client=OutlookCalendarClient,
    register_tools=register_calendar_tools,
    doctor=doctor,
    token_name="microsoft",
    resolve_credential=microsoft_token,
)

"""The read-only ``ics_calendar`` product: a calendar published as a private iCalendar feed.

For a calendar the work calendar cannot subscribe to, such as a personal one, so
its events can be planned around. The feed's secret address is stored like a
token (``set-token ics_calendar``); ``feed.py`` explains how it is kept secret.
The client is not a ``MeetingSource``, so the Obsidian sync makes no meeting
notes from it: its events block time when a day is planned, and nothing more.
"""

from collections.abc import AsyncIterator

from mcp.server.mcpserver import MCPServer

from productivity_agent_tools.ics.client import IcsCalendar
from productivity_agent_tools.ics.feed import FeedAdapter, feed_address
from productivity_agent_tools.ics.models import FeedEventList, FeedStatus
from productivity_agent_tools.ics.settings import TABLE, IcsSettings, parse_ics_settings
from productivity_agent_tools.products import RemoteProduct, ToolContext
from productivity_agent_tools.tooling import READ, anticipated

INSTRUCTIONS: str = (
    "The ics_calendar_ tools read the user's personal calendar, read-only, from a private "
    "iCalendar feed. When planning a day or finding free time, list its events beside the "
    "work calendar's so personal commitments block time; an event with busy false does "
    "not. These events are private: use them only to schedule around, and never copy "
    "their titles or locations into work notes, issues, pages or messages (write 'busy' "
    "or 'personal' instead). If an ics_calendar_ tool says the feed address was refused "
    "or not found, do not retry: ask the user to copy the secret address again and run "
    "'productivity-agent-tools set-token ics_calendar'."
)


def register_ics_tools(server: MCPServer, calendar: IcsCalendar, context: ToolContext) -> None:
    """Add the feed's tools to a server.

    Args:
        server: The MCP server to add tools to.
        calendar: The client the tools call.
        context: Where the feed's address came from, for the status tool.
    """

    @server.tool(annotations=READ)
    @anticipated
    async def ics_calendar_status() -> FeedStatus:
        """Check the personal calendar feed: that it can be read, its name and its time zone.

        Call this first if ics_calendar_list_events fails, to see what is wrong.
        """
        return await calendar.status(await context.current_source())

    @server.tool(annotations=READ)
    @anticipated
    async def ics_calendar_list_events(
        start: str | None = None, end: str | None = None, max_results: int | None = None
    ) -> FeedEventList:
        """List the personal calendar's events in a range, recurring events expanded.

        Each event that overlaps the range is listed once per occurrence, earliest
        first; canceled events are left out. Times come back in UTC, and an all-day
        event has dates instead. An event with busy false (marked free) does not
        block time.

        Args:
            start: Start of the range, a date (2026-12-18) or date-time; leave out for now.
                A date, or a date-time without an offset, is in the user's time zone.
            end: End of the range; a date includes that whole day. Leave out for seven
                days after the start.
            max_results: Most events to return (default from config, at most 200).
        """
        return await calendar.list_events(start, end, max_results)


async def doctor(calendar: IcsCalendar) -> AsyncIterator[str]:
    """Check that the feed can be read and parsed.

    Args:
        calendar: The feed's client.

    Yields:
        One line per check that passed.

    Raises:
        AgentToolsError: When a check fails.
    """
    status = await calendar.status("")
    name = f" '{status.calendar_name}'" if status.calendar_name else ""
    count = status.events_in_feed
    yield f"read the {status.label} feed{name} from {status.base_url} ({count} events)"


PRODUCT: RemoteProduct[IcsSettings, IcsCalendar] = RemoteProduct(
    name=TABLE,
    title="iCalendar feed",
    instructions=INSTRUCTIONS,
    settings_type=IcsSettings,
    adapter=FeedAdapter.from_connection,
    parse_settings=parse_ics_settings,
    make_client=IcsCalendar,
    register_tools=register_ics_tools,
    doctor=doctor,
    token_label="secret address (its private iCal URL)",
    resolve_credential=feed_address,
)

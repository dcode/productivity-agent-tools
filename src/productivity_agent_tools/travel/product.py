"""The read-only ``travel`` product: driving times, for planning a day around them.

It knows the user's named places (home, office) and where they work from unless
they say otherwise, and asks a routing service how long a drive takes in the
expected traffic. When the service cannot be reached, the agent is told to
estimate instead and say so.
"""

from collections.abc import AsyncIterator

from mcp.server.mcpserver import MCPServer

from productivity_agent_tools.products import RemoteProduct, ToolContext
from productivity_agent_tools.tooling import READ, anticipated
from productivity_agent_tools.travel.client import RoutesAdapter, Travel, api_key
from productivity_agent_tools.travel.models import DriveTime, TravelStatus
from productivity_agent_tools.travel.settings import TABLE, TravelSettings, parse_travel_settings

INSTRUCTIONS: str = (
    "The travel_ tools work out driving times. travel_status lists the user's places (home, "
    "office) and working_from, where they work unless they say otherwise; the day's first "
    "drive starts there and the last ends there. travel_drive_time takes a place's name or "
    "an address. Only events at a physical address need a drive: not online meetings, not "
    "a room in the user's own building, not events marked free. If travel_drive_time fails, "
    "estimate the drive yourself from the addresses, add buffer_minutes, and say plainly "
    "that it is an estimate."
)


def register_travel_tools(server: MCPServer, travel: Travel, context: ToolContext) -> None:
    """Add the travel tools to a server.

    Args:
        server: The MCP server to add tools to.
        travel: The client the tools call.
        context: Where the API key came from, for the status tool.
    """

    @server.tool(annotations=READ)
    @anticipated
    async def travel_status() -> TravelStatus:
        """List the user's places, where they work from by default, and the drive buffer.

        Call it when planning a day, to know where drives start and end, and tell the
        user where you assume they are working so they can correct it.
        """
        return travel.status(await context.current_source())

    @server.tool(annotations=READ)
    @anticipated
    async def travel_drive_time(
        origin: str | None = None,
        destination: str | None = None,
        arrive_by: str | None = None,
        depart_at: str | None = None,
    ) -> DriveTime:
        """Work out how long a drive takes, in the expected traffic, and when to leave.

        Give arrive_by for a drive to an appointment (the result's leave_by includes the
        buffer), or depart_at for a drive that starts at a known time, such as the drive
        back after it. Block block_minutes for the drive.

        Args:
            origin: Where it starts: a place's name (home, office) or an address; leave
                out for where the user works from.
            destination: Where it ends: a place's name or an address; leave out for where
                the user works from.
            arrive_by: When it must arrive, such as 2026-12-18T14:30; without an offset it is
                in the user's time zone.
            depart_at: When it starts; not with arrive_by.
        """
        return await travel.drive_time(origin, destination, arrive_by, depart_at)


async def doctor(travel: Travel) -> AsyncIterator[str]:
    """Check the places, and the API key with one route between the first two places.

    Args:
        travel: The travel client.

    Yields:
        One line per check that passed.

    Raises:
        AgentToolsError: When a check fails.
    """
    names = list(travel.settings.places)
    where = travel.settings.working_from or "not set"
    yield f"{len(names)} places ({', '.join(names) or 'none'}); working_from: {where}"
    if len(names) < 2:
        yield "add two places to [travel.places] to test a route"
        return
    drive = await travel.drive_time(names[0], names[1])
    yield f"route {names[0]} to {names[1]}: {drive.minutes} min ({travel.base_url})"


PRODUCT: RemoteProduct[TravelSettings, Travel] = RemoteProduct(
    name=TABLE,
    title="Driving times",
    instructions=INSTRUCTIONS,
    settings_type=TravelSettings,
    adapter=RoutesAdapter.from_connection,
    parse_settings=parse_travel_settings,
    make_client=Travel,
    register_tools=register_travel_tools,
    doctor=doctor,
    token_label="routing service API key",
    resolve_credential=api_key,
)

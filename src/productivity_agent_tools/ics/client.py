"""Reading events from an iCalendar feed: parsing it and expanding recurring events.

The feed is read whole on every call (a feed has no query language) and its
recurring events are expanded for the range asked, with exceptions and
moved occurrences applied, by ``recurring_ical_events``. That library also
applies ``X-WR-TIMEZONE``, which some services use to give floating times a zone.
"""

import datetime
from collections.abc import Iterable

import icalendar
import recurring_ical_events
from icalendar import Calendar, Component

from productivity_agent_tools.api import ApiClient
from productivity_agent_tools.errors import AgentToolsError, ApiError
from productivity_agent_tools.ics.models import FeedEvent, FeedEventList, FeedStatus
from productivity_agent_tools.ics.settings import IcsSettings

MAX_RESULTS_LIMIT: int = 200
"""Most events one call returns."""

DEFAULT_WINDOW_DAYS: int = 7
"""Days after the start that a range with no end covers."""

_CANCELED = "CANCELLED"  # codespell:ignore cancelled
"""The STATUS value RFC 5545 gives a canceled event."""


def _text(component: Component, key: str) -> str | None:
    """Read a text property, trimmed.

    Args:
        component: The calendar or event.
        key: The property name.

    Returns:
        The text, or None when it is missing or blank.
    """
    value = component.get(key)
    cleaned = str(value).strip() if value is not None else ""
    return cleaned or None


def _bound(
    value: str | None, default: datetime.datetime, zone: datetime.tzinfo, *, end: bool
) -> datetime.datetime:
    """Read a range bound given as a date or an ISO 8601 date-time.

    Args:
        value: The caller's value, or None.
        default: The bound to use when ``value`` is None or blank.
        zone: The zone a date, or a date-time with no offset, is in.
        end: For a date, use the end of that day (the next midnight) rather than its start.

    Returns:
        The bound, time-zone aware.

    Raises:
        AgentToolsError: If the value is neither a date nor a date-time.
    """
    text = (value or "").strip()
    if not text:
        return default
    try:
        if "T" in text or " " in text:
            moment = datetime.datetime.fromisoformat(text)
            return moment if moment.tzinfo else moment.replace(tzinfo=zone)
        day = datetime.date.fromisoformat(text)
    except ValueError:
        raise AgentToolsError(
            f"'{value}' is not a date or date-time, such as 2026-12-18 or 2026-12-18T09:00."
        ) from None
    if end:
        day += datetime.timedelta(days=1)
    return datetime.datetime.combine(day, datetime.time(), zone)


def _moment(value: datetime.date, zone: datetime.tzinfo) -> str:
    """Write an event's start or end: a date as is, a date-time in UTC.

    Args:
        value: The date or date-time.
        zone: The zone of a floating (naive) date-time.

    Returns:
        ``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM:SSZ``.
    """
    if not isinstance(value, datetime.datetime):
        return value.isoformat()
    aware = value if value.tzinfo else value.replace(tzinfo=zone)
    return aware.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sort_key(value: datetime.date, zone: datetime.tzinfo) -> datetime.datetime:
    """Order dates and date-times together: a date sorts at its local midnight.

    Args:
        value: An event's start.
        zone: The zone of dates and floating date-times.

    Returns:
        An aware date-time.
    """
    if isinstance(value, datetime.datetime):
        return value if value.tzinfo else value.replace(tzinfo=zone)
    return datetime.datetime.combine(value, datetime.time(), zone)


def _series(calendar: Calendar) -> set[str]:
    """Find the UIDs of the events that repeat.

    Args:
        calendar: The parsed feed.

    Returns:
        The UIDs of events with a recurrence rule or extra dates.
    """
    return {
        str(event.get("UID"))
        for event in calendar.walk("VEVENT")
        if "RRULE" in event or "RDATE" in event
    }


class IcsCalendar:
    """Reads one iCalendar feed through an ``ApiClient``.

    Attributes:
        settings: The product's settings.
    """

    def __init__(self, api: ApiClient, settings: IcsSettings) -> None:
        """Create the client.

        Args:
            api: The adapter that reads the feed.
            settings: The product's settings.
        """
        self._api = api
        self.settings = settings

    @property
    def base_url(self) -> str:
        """Host the feed is read from."""
        return self._api.base_url

    async def calendar(self) -> Calendar:
        """Read and parse the feed.

        Returns:
            The parsed calendar.

        Raises:
            AgentToolsError: If the feed cannot be read or is not iCalendar.
        """
        body = await self._api.get_text("")
        try:
            return Calendar.from_ical(body)
        except ValueError as exc:
            raise ApiError(
                200, f"The feed from {self.base_url} is not valid iCalendar: {exc}"
            ) from None

    async def status(self, token_source: str) -> FeedStatus:
        """Read the feed and describe it.

        Args:
            token_source: Where the feed's address was found.

        Returns:
            The feed's description.

        Raises:
            AgentToolsError: If the feed cannot be read.
        """
        calendar = await self.calendar()
        return FeedStatus(
            base_url=self.base_url,
            token_source=token_source,
            label=self.settings.label,
            calendar_name=_text(calendar, "X-WR-CALNAME"),
            time_zone=_text(calendar, "X-WR-TIMEZONE"),
            events_in_feed=len({str(event.get("UID")) for event in calendar.walk("VEVENT")}),
        )

    async def list_events(
        self, start: str | None = None, end: str | None = None, max_results: int | None = None
    ) -> FeedEventList:
        """List the events that overlap a time range, recurring events expanded.

        Canceled events are left out; events marked free are kept, with ``busy`` False.

        Args:
            start: Start of the range, a date or a date-time; None for now.
            end: End of the range; a date includes that whole day. None for seven days
                after the start.
            max_results: Most events to return; None for the configured default.

        Returns:
            The events, earliest first.

        Raises:
            AgentToolsError: If a bound is invalid or the feed cannot be read.
        """
        zone = self.settings.zone()
        begins = _bound(start, datetime.datetime.now(zone), zone, end=False)
        finishes = _bound(
            end, begins + datetime.timedelta(days=DEFAULT_WINDOW_DAYS), zone, end=True
        )
        if finishes <= begins:
            raise AgentToolsError("The end of the range must be after its start.")
        limit = max(1, min(max_results or self.settings.default_max_results, MAX_RESULTS_LIMIT))
        calendar = await self.calendar()
        repeating = _series(calendar)
        query = recurring_ical_events.of(calendar, skip_bad_series=True)
        found = [
            event
            for event in query.between(begins, finishes)
            if _text(event, "STATUS") != _CANCELED
        ]
        found.sort(key=lambda event: _sort_key(event.start, zone))
        events = [self._event(event, zone, repeating) for event in found[:limit]]
        return FeedEventList(
            calendar=self.settings.label,
            returned=len(events),
            more_available=len(found) > limit,
            events=events,
        )

    @staticmethod
    def _event(
        event: icalendar.Event, zone: datetime.tzinfo, repeating: Iterable[str]
    ) -> FeedEvent:
        """Describe one event or occurrence.

        Args:
            event: The event, as the expansion gave it.
            zone: The zone of floating date-times.
            repeating: UIDs of the events that repeat.

        Returns:
            The event's description.
        """
        uid = _text(event, "UID") or ""
        return FeedEvent(
            uid=uid,
            title=_text(event, "SUMMARY") or "(no title)",
            start=_moment(event.start, zone),
            end=_moment(event.end, zone),
            all_day=not isinstance(event.start, datetime.datetime),
            busy=_text(event, "TRANSP") != "TRANSPARENT",
            tentative=_text(event, "STATUS") == "TENTATIVE",
            recurring=uid in repeating,
            location=_text(event, "LOCATION"),
        )

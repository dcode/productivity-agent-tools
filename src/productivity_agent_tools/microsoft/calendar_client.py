"""Calendar operations on the Outlook REST API v2.0: reads, and blocking time.

Events in a date range come from ``calendarview``, which expands recurring
series into their occurrences, so "what is on my calendar this week" returns
the actual meetings rather than the recurrence masters that ``/me/events``
would give.

Where the user works on a day (office, remote) is not in Outlook REST v2.0. The
Outlook web app reads it from its own GraphQL gateway, with the same token, so
``work_location`` sends the web app's ``WorkingHours`` query there.

The one write is ``block_time``: an event with no attendees, so it never sends
an invitation, shown as out of office or busy and marked private. It goes
through the adapter's ``write``, so dry-run blocks it.
"""

from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import quote, urlsplit

from pydantic import JsonValue

from productivity_agent_tools.api import ApiClient
from productivity_agent_tools.capabilities import SourcedMeeting
from productivity_agent_tools.errors import AgentToolsError, ApiError
from productivity_agent_tools.microsoft.models import (
    Attendee,
    BlockedTime,
    Calendar,
    CalendarList,
    Event,
    EventList,
    EventSummary,
    QueryResult,
    TimeSlot,
    WorkLocation,
    WorkSegment,
)
from productivity_agent_tools.microsoft.odata import EVENT_FIELDS, ODataQuery, run_query
from productivity_agent_tools.microsoft.outlook_settings import GATEWAY_PATH, OutlookSettings
from productivity_agent_tools.microsoft.reads import (
    account,
    body_text,
    clamp_chars,
    clamp_limit,
    email_ref,
    flag,
    has_next,
    odata_items,
    str_list,
    time_slot,
)
from productivity_agent_tools.payload import JsonObject, as_object, objects, text, value
from productivity_agent_tools.timezones import local_zone
from productivity_agent_tools.writes import report

DEFAULT_WINDOW_DAYS: int = 7
_EVENT_ORDER: str = "Start/DateTime"
_MEETING_PAGE: int = 100
_MEETING_PAGES: int = 10
"""Most pages ``my_meetings`` reads: 1,000 events, more than a few weeks of anyone's."""
SHOW_AS: tuple[str, ...] = ("Oof", "Busy")
"""How a block may show the user's time: out of office, or busy."""
_ADDRESS_PARTS: tuple[str, ...] = ("Street", "City", "State", "PostalCode", "CountryOrRegion")
WORKING_HOURS_QUERY: str = """query WorkingHours($request: GetFlexibleWorkingHoursViewRequest!) {
  flexibleWorkingHoursView(request: $request) {
    segments {
      workLocationType
      start { dateTime }
      end { dateTime }
      workLocationDetails { displayName }
      isAllDay
    }
  }
}"""
"""The Outlook web app's query for working hours and location, trimmed to what is used."""
_LOCATIONS: dict[str, str] = {
    "office": "office",
    "remote": "remote",
    "timeoff": "time_off",
    "unspecified": "unspecified",
}
"""Outlook's work location types (lower-cased) and the names the tool reports."""


def _day(value: str | None) -> date:
    """Read the day a work location is wanted for.

    Args:
        value: A date such as ``2026-12-18``, or None for today in the user's zone.

    Returns:
        The day.

    Raises:
        AgentToolsError: If it is not a date.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return datetime.now(local_zone()).date()
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        raise AgentToolsError(f"day must be a date, such as 2026-12-18, got {value!r}.") from None


def _gateway_segments(body: JsonValue) -> list[JsonObject]:
    """Find the working-hours segments in the GraphQL gateway's answer.

    Args:
        body: The decoded answer: an object, or a list of them for a batch.

    Returns:
        The segment objects.

    Raises:
        ApiError: If the gateway reported errors or answered in an unexpected shape.
    """
    answer = body[0] if isinstance(body, list) and body else body
    errors = objects(value(answer, "errors"))
    if errors:
        reasons = "; ".join(text(error, "message") or "no reason given" for error in errors)
        raise ApiError(
            200, f"Outlook's GraphQL gateway refused the work-location query: {reasons}."
        )
    view = value(answer, "data", "flexibleWorkingHoursView")
    if not isinstance(view, dict):
        raise ApiError(200, "Outlook's GraphQL gateway sent no working hours for that day.")
    return objects(view.get("segments"))


def _segment(item: JsonObject) -> WorkSegment:
    """Build the view of one working-hours segment.

    Args:
        item: One decoded segment.

    Returns:
        The segment.
    """
    return WorkSegment(
        start=text(item, "start", "dateTime"),
        end=text(item, "end", "dateTime"),
        location_type=text(item, "workLocationType"),
        place=text(item, "workLocationDetails", "displayName"),
        all_day=flag(item, "isAllDay"),
    )


def _overall(segments: list[WorkSegment]) -> str | None:
    """Say where the user works for the whole day.

    Args:
        segments: The day's segments.

    Returns:
        The one location every segment shares, ``mixed`` when they differ, or None
        when there are none.
    """
    kinds = {
        _LOCATIONS.get((segment.location_type or "").lower(), "unspecified") for segment in segments
    }
    if not kinds:
        return None
    return kinds.pop() if len(kinds) == 1 else "mixed"


def _address(item: JsonObject) -> str | None:
    """Write an event location's street address on one line.

    Args:
        item: One decoded event object.

    Returns:
        The address's parts joined by commas, or None when it has none.
    """
    parts = [text(item, "Location", "Address", part) for part in _ADDRESS_PARTS]
    joined = ", ".join(part for part in parts if part)
    return joined or None


def _when(value: str, name: str) -> datetime:
    """Read a block's start or end: a date-time, in the user's zone unless it has an offset.

    Args:
        value: An ISO 8601 date-time, such as ``2026-12-18T14:15``.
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
        moment = datetime.fromisoformat(cleaned)
    except ValueError:
        raise AgentToolsError(
            f"{name} must be a date and time, such as 2026-12-18T14:15, got {value!r}."
        ) from None
    aware = moment if moment.tzinfo else moment.replace(tzinfo=local_zone())
    return aware.astimezone(UTC)


def _bound(value: str | None, default: datetime, *, end_of_day: bool) -> str:
    """Normalize a date or date-time range bound into an ISO 8601 date-time.

    Args:
        value: The caller's value, a date (``2026-11-20``) or a date-time, or None.
        default: The date-time to use when ``value`` is None.
        end_of_day: For a bare date, use the end of the day rather than its start.

    Returns:
        An ISO 8601 date-time string.
    """
    cleaned = (value or "").strip()
    if not cleaned:
        return default.isoformat(timespec="seconds")
    if "T" in cleaned:
        return cleaned
    return f"{cleaned}T23:59:59" if end_of_day else f"{cleaned}T00:00:00"


class OutlookCalendarClient:
    """Reads calendars and events from one mailbox through an ``ApiClient``."""

    def __init__(self, api: ApiClient, settings: OutlookSettings) -> None:
        """Create the client.

        Args:
            api: The adapter connected to the Outlook REST API.
            settings: The product's settings.
        """
        self._api = api
        self.settings = settings
        self._mailbox: str | None = None

    @property
    def base_url(self) -> str:
        """Address of the Outlook REST API in use."""
        return self._api.base_url

    @property
    def gateway_url(self) -> str:
        """Address of the Outlook web app's GraphQL gateway: configured, or on the API's host."""
        if self.settings.gateway_url:
            return self.settings.gateway_url
        parts = urlsplit(self._api.base_url)
        return f"{parts.scheme}://{parts.netloc}{GATEWAY_PATH}"

    async def me(self) -> JsonObject:
        """Read the signed-in user's mailbox account.

        Returns:
            The decoded ``/me`` object.

        Raises:
            AgentToolsError: If the request fails.
        """
        return await account(self._api)

    async def mailbox(self) -> str:
        """The signed-in user's mailbox address, read once and then remembered.

        Returns:
            The address.

        Raises:
            AgentToolsError: If the request fails or names no address.
        """
        if self._mailbox is None:
            address = text(await self.me(), "EmailAddress")
            if not address:
                raise ApiError(200, "Outlook did not say which mailbox is yours (no EmailAddress).")
            self._mailbox = address
        return self._mailbox

    async def work_location(self, day: str | None = None) -> WorkLocation:
        """Read where the user works on a day: office, remote or time off.

        Args:
            day: The day, such as ``2026-12-18``; None for today in the user's zone.

        Returns:
            The day's working-hours segments and the location they add up to.

        Raises:
            AgentToolsError: If the day is not a date or the request fails.
        """
        wanted = _day(day)
        zone = local_zone()
        begins = datetime.combine(wanted, time(), tzinfo=zone).astimezone(UTC)
        ends = datetime.combine(wanted + timedelta(days=1), time(), tzinfo=zone).astimezone(UTC)
        stamp = "%Y-%m-%dT%H:%M:%S.000Z"
        payload: dict[str, JsonValue] = {
            "operationName": "WorkingHours",
            "variables": {
                "request": {
                    "mailboxId": await self.mailbox(),
                    "startView": begins.strftime(stamp),
                    "endView": ends.strftime(stamp),
                }
            },
            "query": WORKING_HOURS_QUERY,
        }
        body = await self._api.query(self.gateway_url, payload)
        segments = sorted(
            (_segment(item) for item in _gateway_segments(body)),
            key=lambda segment: segment.start or "",
        )
        return WorkLocation(date=wanted.isoformat(), location=_overall(segments), segments=segments)

    async def list_calendars(self, max_results: int | None = None) -> CalendarList:
        """List the calendars the user can see.

        Args:
            max_results: Row cap.

        Returns:
            The calendars.

        Raises:
            AgentToolsError: If the request fails.
        """
        limit = clamp_limit(max_results, self.settings.default_max_results)
        body = await self._api.get("/me/calendars", {"$top": limit})
        calendars = [self._calendar(item) for item in odata_items(body)]
        return CalendarList(
            returned=len(calendars), more_available=has_next(body), calendars=calendars
        )

    def _calendar(self, item: JsonObject) -> Calendar:
        """Build the view of a calendar.

        Args:
            item: One decoded calendar object.

        Returns:
            The calendar.
        """
        return Calendar(
            id=text(item, "Id") or "",
            name=text(item, "Name"),
            owner=email_ref(item, "Owner"),
            can_edit=flag(item, "CanEdit"),
            can_share=flag(item, "CanShare"),
        )

    async def list_events(
        self,
        start: str | None = None,
        end: str | None = None,
        calendar_id: str | None = None,
        max_results: int | None = None,
    ) -> EventList:
        """List events that fall in a date range, recurrences expanded.

        Args:
            start: Start of the range, a date or date-time; None for now.
            end: End of the range; None for ``DEFAULT_WINDOW_DAYS`` after now.
            calendar_id: Limit to one calendar; None for the default calendar.
            max_results: Row cap.

        Returns:
            The events, earliest first.

        Raises:
            AgentToolsError: If the request fails.
        """
        now = datetime.now(UTC)
        params: dict[str, str | int] = {
            "startDateTime": _bound(start, now, end_of_day=False),
            "endDateTime": _bound(end, now + timedelta(days=DEFAULT_WINDOW_DAYS), end_of_day=True),
            "$orderby": _EVENT_ORDER,
            "$top": clamp_limit(max_results, self.settings.default_max_results),
        }
        path = "/me/calendarview"
        if calendar_id and calendar_id.strip():
            path = f"/me/calendars/{quote(calendar_id.strip(), safe='')}/calendarview"
        body = await self._api.get(path, params)
        events = [self._summary(item) for item in odata_items(body)]
        return EventList(returned=len(events), more_available=has_next(body), events=events)

    async def my_meetings(self, start: datetime, end: datetime) -> list[SourcedMeeting]:
        """The meetings starting in a time range, for the Obsidian sync.

        Events without an ``iCalUId`` cannot be tied to a note and are left out.

        Args:
            start: Start of the range, time-zone aware.
            end: End of the range, time-zone aware.

        Returns:
            The meetings, earliest first, with UTC times; pages of 100 are followed up
            to ``_MEETING_PAGES`` of them.

        Raises:
            AgentToolsError: If the request fails.
        """
        params: dict[str, str | int] = {
            "startDateTime": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endDateTime": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "$orderby": _EVENT_ORDER,
            "$top": _MEETING_PAGE,
        }
        items: list[JsonObject] = []
        for page in range(_MEETING_PAGES):
            params["$skip"] = page * _MEETING_PAGE
            body = await self._api.get("/me/calendarview", params)
            items.extend(odata_items(body))
            if not has_next(body):
                break
        meetings: list[SourcedMeeting] = []
        for item in items:
            event = self._summary(item)
            begins = _utc(event.start)
            finishes = _utc(event.end) or begins
            if not event.ical_uid or begins is None or finishes is None:
                continue
            meetings.append(
                SourcedMeeting(
                    ical_uid=event.ical_uid,
                    title=event.subject or "(no subject)",
                    start=begins,
                    end=finishes,
                    series_id=event.series_master_id,
                    all_day=bool(event.is_all_day),
                    canceled=bool(event.is_cancelled),
                    response=event.response,
                    show_as=event.show_as,
                    organizer=event.organizer.name if event.organizer else None,
                    location=event.location,
                    join_url=event.online_meeting_url,
                    url=event.web_link,
                )
            )
        return meetings

    async def get_event(self, event_id: str, max_chars: int | None = None) -> Event:
        """Read one event in full, with its body and attendees.

        Args:
            event_id: The event id, from outlook_calendar_list_events.
            max_chars: Cut the body here (default 20000, at most 500000).

        Returns:
            The event.

        Raises:
            AgentToolsError: If the id is empty or the request fails.
        """
        cleaned = event_id.strip()
        if not cleaned:
            raise AgentToolsError("Give an event id; outlook_calendar_list_events shows them.")
        found = await self._api.get(f"/me/events/{quote(cleaned, safe='')}")
        return self._event(as_object(found, "event"), clamp_chars(max_chars))

    async def query_events(
        self, query: ODataQuery, calendar_id: str | None = None, max_chars: int | None = None
    ) -> QueryResult:
        """Query events with OData options, on every calendar's default or one calendar.

        This reads ``/events``, where a recurring meeting is one series master
        rather than one item per occurrence; ``list_events`` expands them.

        Args:
            query: The OData options, passed to the API as written.
            calendar_id: Limit to one calendar; None for the default calendar.
            max_chars: Cut any string value here (default 20000, at most 500000).

        Returns:
            One page of events, with the API's property names.

        Raises:
            AgentToolsError: If an option is invalid or the API refuses the query.
        """
        path = "/me/events"
        if cleaned := (calendar_id or "").strip():
            path = f"/me/calendars/{quote(cleaned, safe='')}/events"
        return await run_query(
            self._api,
            path,
            query,
            default_top=self.settings.default_max_results,
            default_select=EVENT_FIELDS,
            max_chars=clamp_chars(max_chars),
        )

    async def block_time(
        self, subject: str, start: str, end: str, show_as: str = "Oof", note: str | None = None
    ) -> BlockedTime:
        """Put a block on the calendar, such as the drive to an appointment.

        The event has no attendees, so no invitation is sent; it is private and has
        no reminder. When an event with the same subject, start and end is already
        there, nothing is sent and that one is returned.

        Args:
            subject: What the block is, such as "Travel to dentist".
            start: When it starts, a date-time; without an offset, in the user's zone.
            end: When it ends.
            show_as: ``Oof`` (out of office) or ``Busy``.
            note: Text for the event's body, or None.

        Returns:
            What was, or in dry run would be, created.

        Raises:
            AgentToolsError: If an argument is invalid or the request fails.
        """
        title = subject.strip()
        if not title:
            raise AgentToolsError("Give the block a subject, such as 'Travel to dentist'.")
        status = next((s for s in SHOW_AS if s.lower() == show_as.strip().lower()), None)
        if status is None:
            raise AgentToolsError(f"show_as must be one of {', '.join(SHOW_AS)}, got {show_as!r}.")
        begins, finishes = _when(start, "start"), _when(end, "end")
        if finishes <= begins:
            raise AgentToolsError("The block's end must be after its start.")
        stamp = "%Y-%m-%dT%H:%M:%S"
        start_utc, end_utc = begins.strftime(stamp), finishes.strftime(stamp)
        times = {
            "subject": title,
            "start": f"{start_utc}Z",
            "end": f"{end_utc}Z",
            "show_as": status,
        }
        params: dict[str, str | int] = {
            "startDateTime": f"{start_utc}Z",
            "endDateTime": f"{end_utc}Z",
            "$top": _MEETING_PAGE,
        }
        for item in odata_items(await self._api.get("/me/calendarview", params)):
            event = self._summary(item)
            same_times = (_utc(event.start), _utc(event.end)) == (begins, finishes)
            if same_times and (event.subject or "").strip() == title:
                return BlockedTime(
                    action="block_time",
                    sent=False,
                    dry_run=False,
                    request={"method": "POST", "path": "/me/events", "body": {}},
                    message=f"'{title}' is already on the calendar at these times; nothing was "
                    "sent.",
                    event_id=event.id,
                    web_link=event.web_link,
                    already_there=True,
                    **times,
                )
        payload: dict[str, JsonValue] = {
            "Subject": title,
            "Body": {"ContentType": "Text", "Content": (note or "").strip()},
            "Start": {"DateTime": start_utc, "TimeZone": "UTC"},
            "End": {"DateTime": end_utc, "TimeZone": "UTC"},
            "ShowAs": status,
            "Sensitivity": "Private",
            "IsReminderOn": False,
        }
        outcome = await self._api.write("POST", "/me/events", payload)
        done = f"Blocked {start_utc}Z to {end_utc}Z on the Outlook calendar as {status}: '{title}'."
        return BlockedTime.model_validate(
            {
                **report("block_time", "Outlook", outcome, done),
                "event_id": text(outcome.response, "Id"),
                "web_link": text(outcome.response, "WebLink"),
                **times,
            }
        )

    def _summary(self, item: JsonObject) -> EventSummary:
        """Build the compact view of an event.

        Args:
            item: One decoded event object.

        Returns:
            The event summary.
        """
        return EventSummary(
            id=text(item, "Id") or "",
            subject=text(item, "Subject"),
            start=time_slot(item, "Start"),
            end=time_slot(item, "End"),
            is_all_day=flag(item, "IsAllDay"),
            location=text(item, "Location", "DisplayName"),
            address=_address(item),
            organizer=email_ref(item, "Organizer"),
            show_as=text(item, "ShowAs"),
            is_cancelled=flag(item, "IsCancelled"),
            web_link=text(item, "WebLink"),
            online_meeting_url=(
                text(item, "OnlineMeetingUrl") or text(item, "OnlineMeeting", "JoinUrl")
            ),
            # The one property the Outlook REST API names in camelCase (seen live 2026-11-19).
            ical_uid=text(item, "iCalUId"),
            series_master_id=text(item, "SeriesMasterId"),
            type=text(item, "Type"),
            is_organizer=flag(item, "IsOrganizer"),
            response=text(item, "ResponseStatus", "Response"),
        )

    def _event(self, item: JsonObject, max_chars: int) -> Event:
        """Build the full view of an event.

        Args:
            item: One decoded event object.
            max_chars: Cut the body at this many characters.

        Returns:
            The event.
        """
        body = body_text(item)
        return Event(
            **self._summary(item).model_dump(),
            importance=text(item, "Importance"),
            sensitivity=text(item, "Sensitivity"),
            categories=str_list(item, "Categories"),
            attendees=[self._attendee(a) for a in _attendee_items(item)],
            last_modified=text(item, "LastModifiedDateTime"),
            body=body[:max_chars],
            body_chars=len(body),
            truncated=len(body) > max_chars,
        )

    def _attendee(self, item: JsonObject) -> Attendee:
        """Build the view of one attendee.

        Args:
            item: One decoded attendee object.

        Returns:
            The attendee.
        """
        ref = email_ref(item)
        return Attendee(
            name=ref.name if ref else None,
            address=ref.address if ref else None,
            type=text(item, "Type"),
            response=text(item, "Status", "Response"),
        )


def _utc(slot: TimeSlot | None) -> datetime | None:
    """Read an event time, which the API sends in UTC (the adapter asks it to).

    Args:
        slot: The event's start or end.

    Returns:
        The time, aware and in UTC, or None when it is missing or malformed.
    """
    if slot is None or not slot.date_time:
        return None
    try:
        parsed = datetime.fromisoformat(slot.date_time)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _attendee_items(item: JsonObject) -> list[JsonObject]:
    """Return an event's attendee objects.

    Args:
        item: One decoded event object.

    Returns:
        The attendee objects; empty when there are none.
    """
    attendees = item.get("Attendees")
    if not isinstance(attendees, list):
        return []
    return [entry for entry in attendees if isinstance(entry, dict)]

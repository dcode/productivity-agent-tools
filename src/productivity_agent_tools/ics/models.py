"""Typed results of the ``ics_calendar_`` tools."""

from pydantic import BaseModel, Field


class FeedStatus(BaseModel):
    """What the feed is and whether it can be read."""

    base_url: str = Field(
        description="Host the feed is read from; its secret address is not shown."
    )
    token_source: str = Field(description="Where the feed's secret address was found.")
    label: str = Field(description="What the config calls this calendar, such as Personal.")
    calendar_name: str | None = Field(
        default=None, description="The calendar's own name, as the feed gives it."
    )
    time_zone: str | None = Field(
        default=None, description="The calendar's time zone, as the feed gives it."
    )
    events_in_feed: int = Field(description="Events in the feed, a recurring series counted once.")
    read_only: bool = Field(default=True, description="Always True: a feed cannot be written.")


class FeedEvent(BaseModel):
    """One event, or one occurrence of a recurring event."""

    uid: str = Field(description="The event's iCalendar UID; occurrences of a series share it.")
    title: str = Field(description="The event's title.")
    start: str = Field(
        description="When it starts: a UTC date-time (2026-12-18T23:30:00Z), or a date for "
        "an all-day event."
    )
    end: str = Field(
        description="When it ends: a UTC date-time, or for an all-day event the day after "
        "its last day."
    )
    all_day: bool = Field(description="True for an all-day event.")
    busy: bool = Field(
        description="False when the event is marked free (does not block time), as all-day "
        "events often are."
    )
    tentative: bool = Field(default=False, description="True when the event is only tentative.")
    recurring: bool = Field(default=False, description="True for an occurrence of a series.")
    location: str | None = Field(default=None, description="Where it is.")


class FeedEventList(BaseModel):
    """Events in a time range, earliest first."""

    calendar: str = Field(description="What the config calls this calendar, such as Personal.")
    returned: int = Field(description="Number of events in this result.")
    more_available: bool = Field(description="True if more events fall in the range than returned.")
    events: list[FeedEvent] = Field(description="The events, earliest first.")

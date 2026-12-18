"""Typed results of the ``travel_`` tools."""

from pydantic import BaseModel, Field


class Place(BaseModel):
    """One of the user's named places."""

    name: str = Field(description="Its name in the config, such as home or office.")
    address: str = Field(description="Its address.")


class TravelStatus(BaseModel):
    """The user's places and how drive times are worked out."""

    base_url: str = Field(description="Address of the routing service.")
    token_source: str = Field(description="Where the routing service's API key was found.")
    places: list[Place] = Field(description="The user's named places.")
    working_from: str | None = Field(
        default=None,
        description="Where the user works unless they say otherwise today: the place drives "
        "start from and end at. None when not set.",
    )
    buffer_minutes: int = Field(description="Minutes added to each drive for parking and walking.")
    traffic: bool = Field(description="True when drive times allow for the expected traffic.")


class DriveTime(BaseModel):
    """How long a drive takes, and when to leave."""

    origin: str = Field(description="Where the drive starts: a place's name, or the address.")
    origin_address: str = Field(description="The address the drive starts from.")
    destination: str = Field(description="Where it ends: a place's name, or the address.")
    destination_address: str = Field(description="The address it ends at.")
    minutes: int = Field(description="Driving time, in the traffic expected when it is driven.")
    typical_minutes: int = Field(description="Driving time with no traffic.")
    distance_km: float = Field(description="Distance by road, in kilometers.")
    distance_miles: float = Field(description="Distance by road, in miles.")
    buffer_minutes: int = Field(description="Minutes to add for parking and walking in.")
    block_minutes: int = Field(description="Time to block for the drive: minutes plus buffer.")
    depart_at: str | None = Field(
        default=None, description="When the drive starts, UTC, when it was asked for."
    )
    arrive_by: str | None = Field(
        default=None, description="When it must arrive, UTC, when it was asked for."
    )
    leave_by: str | None = Field(
        default=None,
        description="When to leave to arrive on time, buffer included, UTC; with arrive_by.",
    )
    traffic_for: str = Field(
        description="Which traffic the time allows for: 'departure' (expected at the time "
        "of the drive), 'now' (the time was past or not given) or 'none'."
    )

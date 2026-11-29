"""When does a watch run next (8.1)? Simple schedules, worked out with the standard library.

    schedule = Schedule(every="week", weekday=6, hour=9, timezone="Europe/Berlin")  # Sundays 09:00
    next_run(schedule, after=now)   # the first such moment after `now`, in UTC

Three kinds, on purpose (no cron syntax to learn or to get wrong):
- **hour**: at the start of every hour (the fastest allowed: each run costs a query on the
  user's database, so a watch can't run every minute);
- **day**: every day at `hour` o'clock, in the owner's time zone;
- **week**: every week on `weekday` (Monday = 0 ... Sunday = 6) at `hour` o'clock.

The time zone matters because of daylight saving time: "09:00 in Berlin" is 08:00 UTC in winter
and 07:00 UTC in summer. So the wall-clock time is built in the owner's zone (`zoneinfo`, with the
`tzdata` package as its database) and only then turned into UTC, which is what the database
stores and compares. No database, no clock: `after` is passed in, so the tests choose the time.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

Every = Literal["hour", "day", "week"]


class Schedule(BaseModel):
    """How often a watch runs. `hour` and `weekday` are in the owner's time zone."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    every: Every
    hour: int = Field(default=9, ge=0, le=23, description="Daily and weekly: the hour (0-23)")
    weekday: int = Field(default=0, ge=0, le=6, description="Weekly: Monday 0 ... Sunday 6")
    timezone: str = Field(default="UTC", max_length=64, description="An IANA name: Europe/Berlin")

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:  # ValueError: "../x" and the like
            raise ValueError(f"Unknown time zone: {value!r}") from exc
        return value


def next_run(schedule: Schedule, after: datetime) -> datetime:
    """The first run strictly after `after` (a time with a zone), in UTC."""
    if after.tzinfo is None:
        raise ValueError("`after` needs a time zone")
    zone = ZoneInfo(schedule.timezone)
    local = after.astimezone(zone)
    if schedule.every == "hour":
        # The start of this local hour, then whole hours in UTC (where an hour is always an
        # hour, even on the night the clocks change).
        start = local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
        return start + timedelta(hours=1)
    step = 1 if schedule.every == "day" else 7
    day = local.date()
    if schedule.every == "week":
        day += timedelta(days=(schedule.weekday - day.weekday()) % 7)
    candidate = _at(day, schedule.hour, zone)
    while candidate <= after:
        day += timedelta(days=step)
        candidate = _at(day, schedule.hour, zone)
    return candidate


def _at(day: date, hour: int, zone: ZoneInfo) -> datetime:
    """`hour` o'clock on `day` in `zone`, as UTC. On the night the clocks go forward an hour
    that doesn't exist (02:00 in Berlin) is read with the offset from before the change, so it
    lands an hour later; on the night they go back, a repeated hour runs on its first pass."""
    return datetime(day.year, day.month, day.day, hour, tzinfo=zone).astimezone(UTC)

"""When a watch runs next (8.1, scheduler/schedule.py). No clock: `after` is chosen by each test.

29 November 2026 is a Sunday. In Berlin the clocks go forward on 29 March 2026 (CET +1 → CEST +2)
and back on 25 October 2026.
"""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from querymind.scheduler.schedule import Schedule, next_run


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_hourly_runs_at_the_start_of_the_next_hour() -> None:
    hourly = Schedule(every="hour")

    assert next_run(hourly, utc(2026, 11, 29, 10, 15)) == utc(2026, 11, 29, 11)
    assert next_run(hourly, utc(2026, 11, 29, 11)) == utc(2026, 11, 29, 12)  # strictly after


def test_hourly_follows_the_local_hour_in_a_half_hour_zone() -> None:
    # India is UTC+5:30: 10:15 UTC is 15:45 there, so the next local hour (16:00) is 10:30 UTC.
    assert next_run(Schedule(every="hour", timezone="Asia/Kolkata"), utc(2026, 11, 29, 10, 15)) == (
        utc(2026, 11, 29, 10, 30)
    )


def test_hourly_is_one_real_hour_on_the_night_the_clocks_go_forward() -> None:
    berlin = Schedule(every="hour", timezone="Europe/Berlin")

    # 00:30 UTC = 01:30 CET; one hour later is 01:00 UTC, which Berlin calls 03:00 CEST.
    assert next_run(berlin, utc(2026, 3, 29, 0, 30)) == utc(2026, 3, 29, 1)


def test_daily_at_nine_in_berlin() -> None:
    daily = Schedule(every="day", hour=9, timezone="Europe/Berlin")

    assert next_run(daily, utc(2026, 11, 29, 7)) == utc(2026, 11, 29, 8)  # 09:00 CET, same day
    assert next_run(daily, utc(2026, 11, 29, 8)) == utc(2026, 11, 30, 8)  # already done: tomorrow


def test_daily_keeps_the_local_hour_across_daylight_saving_time() -> None:
    daily = Schedule(every="day", hour=9, timezone="Europe/Berlin")

    # Saturday 09:00 CET was 08:00 UTC; Sunday 09:00 CEST is 07:00 UTC.
    assert next_run(daily, utc(2026, 3, 28, 8)) == utc(2026, 3, 29, 7)
    # And back in October: 09:00 CEST (07:00 UTC) on the 24th, 09:00 CET (08:00 UTC) on the 25th.
    assert next_run(daily, utc(2026, 10, 24, 7)) == utc(2026, 10, 25, 8)


def test_weekly_on_sunday_morning() -> None:
    sundays = Schedule(every="week", weekday=6, hour=9, timezone="Europe/Berlin")

    assert next_run(sundays, utc(2026, 11, 26, 12)) == utc(2026, 11, 29, 8)  # Thursday → Sunday
    assert next_run(sundays, utc(2026, 11, 29, 7)) == utc(2026, 11, 29, 8)  # Sunday, before nine
    assert next_run(sundays, utc(2026, 11, 29, 9)) == utc(2026, 12, 6, 8)  # Sunday, after nine


def test_weekly_on_monday_in_utc() -> None:
    mondays = Schedule(every="week", weekday=0, hour=6)

    assert next_run(mondays, utc(2026, 11, 29, 23)) == utc(2026, 11, 30, 6)


def test_an_unknown_time_zone_is_refused() -> None:
    with pytest.raises(ValidationError, match="Unknown time zone"):
        Schedule(every="day", timezone="Mars/Olympus_Mons")
    with pytest.raises(ValidationError, match="Unknown time zone"):
        Schedule(every="day", timezone="../../etc/passwd")


def test_out_of_range_and_unknown_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        Schedule(every="day", hour=24)
    with pytest.raises(ValidationError):
        Schedule(every="week", weekday=7)
    with pytest.raises(ValidationError):
        Schedule.model_validate({"every": "minute"})
    with pytest.raises(ValidationError):
        Schedule.model_validate({"every": "day", "cron": "* * * * *"})


def test_a_time_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        next_run(Schedule(every="hour"), datetime(2026, 11, 29, 10))

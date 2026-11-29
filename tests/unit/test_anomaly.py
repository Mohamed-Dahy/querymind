"""Is the newest point unusual (8.2, insights/anomaly.py)? On small hand-written series.

The done-when of 8.2: a planted anomaly fires, normal data doesn't. No database, no LLM.
"""

from collections.abc import Sequence
from datetime import date, timedelta

import pytest

from querymind.insights.anomaly import detect
from querymind.insights.charts import Point

# 20 ordinary days around 100: small ups and downs, nothing unusual.
NOISE = [3, -2, 4, -5, 1, 0, -3, 2, 5, -4, 2, -1, 3, -2, -4, 1, 0, 4, -3, 2]
NORMAL = [100.0 + n for n in NOISE]


def numbered(values: Sequence[float | None]) -> list[Point]:
    """Points 1, 2, 3, ... (like "week" or "month" numbers)."""
    return [(i + 1, v) for i, v in enumerate(values)]


def daily(values: Sequence[float | None], start: date = date(2024, 1, 1)) -> list[Point]:
    """One point a day from Monday 1 January 2024."""
    return [((start + timedelta(days=i)).isoformat(), v) for i, v in enumerate(values)]


def weekly_pattern(days: int) -> list[float | None]:
    """Busy weekdays (about 100) and quiet weekends (about 30), with a little noise."""
    noise = [2, -1, 3, -2, 1, -3, 2, 0, -2, 1, 3, -1]
    return [
        (30.0 if (date(2024, 1, 1) + timedelta(days=i)).weekday() >= 5 else 100.0)
        + noise[i % len(noise)]
        for i in range(days)
    ]


def test_a_planted_spike_fires_upwards() -> None:
    verdict = detect(numbered([*NORMAL, 160.0]))

    assert verdict.fired
    assert verdict.direction == "up"
    assert verdict.z is not None and verdict.z > 3
    assert verdict.expected == pytest.approx(100.15)
    assert "far above" in verdict.reason


def test_a_planted_drop_fires_downwards() -> None:
    verdict = detect(numbered([*NORMAL, 60.0]))

    assert verdict.fired
    assert verdict.direction == "down"


def test_a_normal_day_does_not_fire() -> None:
    verdict = detect(numbered([*NORMAL, 104.0]))

    assert not verdict.fired
    assert verdict.z is not None and abs(verdict.z) < 3
    assert "usual range" in verdict.reason


def test_the_threshold_decides_how_unusual_is_unusual() -> None:
    assert detect(numbered([*NORMAL, 104.0]), threshold=1.0).fired


def test_a_bad_tuesday_fires_only_against_other_tuesdays() -> None:
    values = weekly_pattern(30)  # 1-30 January 2024: the 30th is a Tuesday
    values[-1] = 60.0

    weekly = detect(daily(values))
    plain = detect(daily(values), weekly=False)

    assert weekly.fired and weekly.weekly and weekly.direction == "down"
    assert weekly.compared_with == 4  # the 2nd, 9th, 16th and 23rd
    assert "same weekday" in weekly.reason
    # Against every day (weekends included) 60 looks ordinary: the drop would be missed.
    assert not plain.fired


def test_a_quiet_sunday_is_normal_against_other_sundays() -> None:
    verdict = detect(daily(weekly_pattern(28)))  # ends on Sunday 28 January

    assert verdict.weekly
    assert not verdict.fired


def test_too_few_same_weekdays_fall_back_to_every_day() -> None:
    verdict = detect(daily(weekly_pattern(16)))  # Tuesday the 16th: only 2 Tuesdays before

    assert not verdict.weekly
    assert verdict.compared_with == 15


def test_monthly_dates_have_no_weekday_pattern() -> None:
    months = [(f"1997-{m:02d}-01", v) for m, v in zip(range(1, 13), NORMAL, strict=False)]

    verdict = detect([*months, ("1998-01-01", 104.0)])

    assert not verdict.weekly
    assert not verdict.fired


def test_too_little_history_never_fires() -> None:
    verdict = detect(numbered([100.0, 101.0, 99.0, 100.0, 500.0]))

    assert not verdict.fired
    assert verdict.reason == "Not enough history: 4 earlier points, 8 needed."


def test_a_flat_series_that_stays_flat_does_not_fire() -> None:
    verdict = detect(numbered([50.0] * 10))

    assert not verdict.fired
    assert verdict.reason == "Steady at 50, as before."


def test_a_flat_series_that_moves_fires_without_a_z() -> None:
    verdict = detect(numbered([50.0] * 9 + [70.0]))

    assert verdict.fired
    assert verdict.z is None
    assert verdict.direction == "up"


def test_nulls_in_the_history_are_skipped() -> None:
    values: list[float | None] = [*NORMAL[:10], None, None, *NORMAL[10:], 160.0]

    verdict = detect(numbered(values))

    assert verdict.fired
    assert verdict.compared_with == 20


def test_a_newest_point_without_a_value_is_not_checked() -> None:
    verdict = detect(numbered([*NORMAL, None]))

    assert not verdict.fired
    assert verdict.reason == "The newest point has no value."


def test_no_points_at_all() -> None:
    assert not detect([]).fired

"""Is the newest point of a time series unusual (8.2)? A z-score against its recent history.

    verdict = detect(points)          # [(x, value), ...] oldest first (charts.line_points)
    verdict.fired                     # True: tell the owner
    verdict.value, verdict.expected   # the newest value, and the usual one (the history's mean)
    verdict.z                         # how many standard deviations away; 3 or more fires

The idea: the history says what is normal. Its **mean** is the usual value, its **standard
deviation** (std) how far values usually wander from it. The **z-score** of the newest value is
its distance from the mean in stds: z = (value - mean) / std. In normal data a point 3 stds away
is very rare (well under 1%), so |z| >= 3 is "unusual" and fires.

**Weekly seasonality.** Daily sales are low every weekend: against all days, a normal Sunday
looks like a drop, and a bad Tuesday hides among the weekend lows. So for daily data with at
least 3 earlier same weekdays, the newest point is compared only with the same weekday (Tuesday
with the last Tuesdays).

It doesn't fire on: too little history (a z-score of 3 points means nothing); a flat series that
stays flat; a missing newest value. NULLs in the history are skipped. A flat series that moves
fires with no z (the std is 0: any move is new).

No database, no LLM: a pure function, so a planted anomaly can be tested on hand-written points.
"""

import statistics
from collections.abc import Sequence
from datetime import date
from itertools import pairwise
from typing import Literal

from pydantic import BaseModel, ConfigDict, JsonValue

from querymind.insights.change import format_number
from querymind.insights.charts import Point

THRESHOLD = 3.0  # |z| at or past this fires
MIN_HISTORY = 8  # earlier points needed (plain comparison)
WINDOW = 28  # only the recent past counts: the last 4 weeks of daily data
MIN_SEASONS = 3  # earlier same weekdays needed for the weekly comparison
SEASONS = 8  # at most this many earlier same weekdays


class Verdict(BaseModel):
    """What the check found about the newest point."""

    model_config = ConfigDict(frozen=True)

    fired: bool
    value: float | None  # the newest value
    expected: float | None  # the history's mean: the usual value
    z: float | None  # None: no history spread to measure with (or nothing to check)
    direction: Literal["up", "down"] | None  # set when it fired
    compared_with: int  # how many earlier points the newest was compared with
    weekly: bool  # compared with the same weekday only
    reason: str  # one plain sentence


def detect(
    points: Sequence[Point],
    *,
    threshold: float = THRESHOLD,
    min_history: int = MIN_HISTORY,
    weekly: bool = True,
) -> Verdict:
    """Check the newest of `points` (oldest first) against the ones before it.

    `weekly=False` turns the same-weekday comparison off (it only ever applies to daily dates).
    """
    if not points or points[-1][1] is None:
        return _quiet(None, None, 0, weekly=False, reason="The newest point has no value.")
    value = points[-1][1]
    earlier = points[:-1]
    same_day = _same_weekday(points) if weekly else None
    use_weekly = same_day is not None and len(same_day) >= MIN_SEASONS
    if use_weekly and same_day is not None:
        history = same_day[-SEASONS:]
    else:
        history = [y for _, y in earlier[-WINDOW:] if y is not None]
        if len(history) < min_history:
            return _quiet(
                value,
                None,
                len(history),
                weekly=False,
                reason=f"Not enough history: {len(history)} earlier points, {min_history} needed.",
            )

    expected = statistics.fmean(history)
    spread = statistics.stdev(history) if len(history) > 1 else 0.0
    if spread == 0:
        if value == expected:
            return _quiet(
                value,
                expected,
                len(history),
                weekly=use_weekly,
                reason=f"Steady at {format_number(value)}, as before.",
            )
        # Always the same until now: any move is new.
        return _fired(value, expected, None, len(history), weekly=use_weekly)

    z = (value - expected) / spread
    if abs(z) >= threshold:
        return _fired(value, expected, z, len(history), weekly=use_weekly)
    return Verdict(
        fired=False,
        value=value,
        expected=expected,
        z=z,
        direction=None,
        compared_with=len(history),
        weekly=use_weekly,
        reason=f"{format_number(value)} is within the usual range "
        f"(around {format_number(expected)}).",
    )


def _same_weekday(points: Sequence[Point]) -> list[float] | None:
    """The earlier values on the newest point's weekday, when the points are daily dates.
    None: not daily data (months, years, or not dates at all)."""
    days = [_day(x) for x, _ in points]
    if any(day is None for day in days) or len(days) < 2:
        return None
    known = [day for day in days if day is not None]
    gaps = [(b - a).days for a, b in pairwise(known)]
    if statistics.median(gaps) != 1:  # weekly or monthly points have no weekday pattern
        return None
    newest = known[-1].weekday()
    return [
        y
        for day, (_, y) in zip(known[:-1], points[:-1], strict=True)
        if day.weekday() == newest and y is not None
    ]


def _day(value: JsonValue) -> date | None:
    """An ISO date ("1997-07-04", or the date part of a timestamp), else None."""
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _fired(
    value: float, expected: float, z: float | None, compared_with: int, *, weekly: bool
) -> Verdict:
    direction: Literal["up", "down"] = "up" if value > expected else "down"
    where = "above" if direction == "up" else "below"
    usual = "the same weekday's usual" if weekly else "the usual"
    return Verdict(
        fired=True,
        value=value,
        expected=expected,
        z=z,
        direction=direction,
        compared_with=compared_with,
        weekly=weekly,
        reason=f"{format_number(value)} is far {where} {usual} {format_number(expected)}.",
    )


def _quiet(
    value: float | None,
    expected: float | None,
    compared_with: int,
    *,
    weekly: bool,
    reason: str,
) -> Verdict:
    return Verdict(
        fired=False,
        value=value,
        expected=expected,
        z=None,
        direction=None,
        compared_with=compared_with,
        weekly=weekly,
        reason=reason,
    )

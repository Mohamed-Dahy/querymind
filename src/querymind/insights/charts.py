"""Which chart fits a query result (7.1): chosen on the server, from the columns' real types.

    spec = pick_chart(result)        # a QueryResult (columns, rows, column_kinds, masked_columns)
    spec.kind                        # "line" | "bar" | "stacked_bar" | "none"
    spec.x, spec.series, spec.stack  # column positions; spec.reason says why there is no chart

The rules (moved here from the web's pickChart.ts, U1.5, plus the stacked bar):
- a time column (a date, or whole numbers in a column named year/month/…) + numbers → **line**,
  at most MAX_LINES series;
- one text column + one number column, at most MAX_BARS rows → **bar**;
- two text columns + one number column (a total split into parts: "sales per category per year")
  → **stacked bar**, if the bars and the parts are few enough to read;
- anything else (one row, no number, a hidden label, too many bars) → **none**, with a reason
  the web shows instead: the table says it better.

The spec names column positions, never values: the rows are already in the reply, so they aren't
sent twice, and the web formats labels in the reader's own language. No LLM, no database: a pure
function of the result, so it is cheap to test.
"""

import re
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from querymind.db.executor import ColumnKind, QueryResult

# More bars than this can't be read (or labelled) in an answer cell.
MAX_BARS = 30
# Lines past this many become a tangle; the rest stay in the table.
MAX_LINES = 3
# Parts per stacked bar: one per series colour the web has (useTokenColours: 4); past this,
# the colours can't be told apart.
MAX_PARTS = 4
# A whole-number column with one of these names is a period ("month 1-12", "order_year 1997").
_PERIOD_NAME = re.compile(
    r"^(year|quarter|month|week|day)$|_(year|quarter|month|week|day)$|^(year|month)_", re.I
)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


class ChartSpec(BaseModel):
    """The chart for a result, as column positions; `kind="none"` + `reason` when none fits."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["line", "bar", "stacked_bar", "none"]
    x: int | None = Field(default=None, description="The column along the axis (time or labels)")
    series: list[int] = Field(default=[], description="The number columns drawn (lines or bars)")
    stack: int | None = Field(
        default=None, description="Stacked bar only: the column whose values split each bar"
    )
    reason: str | None = Field(default=None, description="Why there is no chart (kind none)")


def _none(reason: str) -> ChartSpec:
    return ChartSpec(kind="none", reason=reason)


def pick_chart(result: QueryResult) -> ChartSpec:
    """The chart that fits `result`, or `kind="none"` with the reason."""
    columns, rows, masked = result.columns, result.rows, set(result.masked_columns)
    if len(rows) < 2:
        return _none("One row: the number says it all.")
    kinds = result.column_kinds or guess_kinds(len(columns), rows)

    time = next(
        (i for i, name in enumerate(columns) if _is_time(name, kinds[i], rows, i)),
        None,
    )
    # A hidden number is "***" for this user: never drawn.
    numbers = [
        i for i, kind in enumerate(kinds) if kind == "number" and i != time and i not in masked
    ]
    if not numbers:
        return _none("No numbers to draw.")
    if time is not None:
        return ChartSpec(kind="line", x=time, series=numbers[:MAX_LINES])

    # A column with no values at all labels nothing (the web's "empty" type).
    texts = [
        i
        for i, kind in enumerate(kinds)
        if kind == "text" and any(row[i] is not None for row in rows)
    ]
    if len(numbers) == 1 and len(texts) in (1, 2):
        # Every bar (or part) would be called "***" (U7.3): the table says which values are hidden.
        if masked & set(texts):
            return _none("The labels are hidden for your role.")
        if len(texts) == 1:
            if len(rows) > MAX_BARS:
                return _none(f"More than {MAX_BARS} bars would be too many to read.")
            return ChartSpec(kind="bar", x=texts[0], series=numbers)
        return _stacked(rows, texts[0], texts[1], numbers[0])
    return _none("No chart fits these columns; the table shows them all.")


Point = tuple[JsonValue, float | None]


def line_points(result: QueryResult, spec: ChartSpec, series: int) -> list[Point]:
    """One line's points, oldest first: (time value, number or None).

    The order is made here, not trusted from the SQL (rows come in any order without ORDER BY).
    Rows with no time value are left out; a value that isn't a number (NULL, or "***" for a
    hidden column) becomes None, so the maths can skip it."""
    if spec.kind != "line" or spec.x is None:
        return []
    x = spec.x
    points = [(row[x], as_number(row[series])) for row in result.rows if row[x] is not None]
    return sorted(points, key=lambda point: _order(point[0]))


def as_number(value: object) -> float | None:
    """A number as a float; anything else (NULL, text, "***", a bool) as None."""
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _order(value: JsonValue) -> tuple[int, float, str]:
    # Years and months are numbers (sorted as numbers: 9 before 10); dates are ISO text, which
    # sorts in time order as text.
    if isinstance(value, int | float) and not isinstance(value, bool):
        return (0, float(value), "")
    return (1, 0.0, str(value))


def _stacked(
    rows: Sequence[Sequence[JsonValue]], first: int, second: int, number: int
) -> ChartSpec:
    """Two label columns: the one with fewer different values splits the bars, the other is the
    axis ("category by year": years make the parts when there are fewer of them)."""
    distinct = {index: len({row[index] for row in rows}) for index in (first, second)}
    x, stack = (first, second) if distinct[first] >= distinct[second] else (second, first)
    if distinct[x] > MAX_BARS:
        return _none(f"More than {MAX_BARS} bars would be too many to read.")
    if distinct[stack] > MAX_PARTS:
        return _none(f"More than {MAX_PARTS} parts per bar would be too many to tell apart.")
    return ChartSpec(kind="stacked_bar", x=x, series=[number], stack=stack)


def _is_time(name: str, kind: ColumnKind, rows: Sequence[Sequence[JsonValue]], index: int) -> bool:
    """A date column, or whole numbers in a column named like a period ("month", "order_year")."""
    if kind in ("date", "datetime"):
        return True
    return (
        kind == "number"
        and _PERIOD_NAME.search(name) is not None
        and all(row[index] is None or _is_whole(row[index]) for row in rows)
    )


def _is_whole(value: JsonValue) -> bool:
    # bool is an int in Python: True is not a year.
    return (
        isinstance(value, int | float) and not isinstance(value, bool) and float(value).is_integer()
    )


def guess_kinds(width: int, rows: Sequence[Sequence[JsonValue]]) -> list[ColumnKind]:
    """Each column's kind from its values, when the database's types aren't known (a result
    built in a test or an eval). Same rules as the web's `inferColumnType`: nulls don't count,
    and one stray text value makes a column text."""
    return [_guess([row[index] for row in rows]) for index in range(width)]


def _guess(values: list[JsonValue]) -> ColumnKind:
    present = [value for value in values if value is not None]
    if present and all(isinstance(v, bool) for v in present):
        return "boolean"
    if present and all(isinstance(v, int | float) and not isinstance(v, bool) for v in present):
        return "number"
    if present and all(isinstance(v, str) and _ISO_DATE.match(v) for v in present):
        return "date"
    if present and all(
        isinstance(v, str) and (_ISO_DATE.match(v) or _ISO_DATETIME.match(v)) for v in present
    ):
        return "datetime"
    return "text"

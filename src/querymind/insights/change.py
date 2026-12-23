"""Why did a number change (7.2)? The breakdown maths, on rows the agent's SQL returned.

    breakdown = explain_change(result, request)   # QueryResult with 4 columns, a ChangeRequest
    breakdown.sentence    # "total_sales fell by 18% (1,000 → 820) from 1998-04 to 1998-05. Most of
                          #  the drop came from country USA (-130, 72% of it)."
    breakdown.dimensions  # each dimension's values, the biggest movers first; the best one first

The agent is asked (agent/prompts/change_analysis.py) for one row per value of 2 or 3 dimensions:

    dimension | value   | before | after
    country   | USA     | 400    | 270
    country   | Germany | 300    | 290
    category  | Dairy   | 250    | 180
    ...

For each dimension the values add up to the same total, so each dimension splits the same
change. A value's **contribution** is its own change (after - before); its **share** is that
contribution over the total change: 72% means "this value alone explains 72% of the drop". The
dimension that explains the change best is the one whose biggest mover has the largest share:
there, the change is concentrated in one place instead of spread thinly.

No LLM and no database here: a pure function, so it can be checked on a planted drop in a unit
test. The sentence is a template, so it can't misread the numbers.
"""

from collections import defaultdict
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from querymind.db.executor import QueryResult
from querymind.insights.charts import guess_kinds

# Columns the agent must return, in this order (the prompt says so; `shape_problem` checks it).
COLUMNS = ("dimension", "value", "before", "after")
# Values listed per dimension: the biggest movers (the table and chart show these).
TOP_VALUES = 5

Scalar = str | int | float


class ChangeRequest(BaseModel):
    """What to explain: a measure between two values of a time column of an earlier answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    measure: str = Field(min_length=1, max_length=100, description="The number column, e.g. sales")
    period_column: str = Field(
        min_length=1, max_length=100, description="The time column, e.g. order_month"
    )
    before: Scalar = Field(description="The earlier period, as the time column held it")
    after: Scalar = Field(description="The later period, as the time column held it")


class Contributor(BaseModel):
    """One value of a dimension, and how much of the change it explains."""

    model_config = ConfigDict(frozen=True)

    value: str
    before: float
    after: float
    change: float = Field(description="after - before")
    share: float | None = Field(
        description="change / the total change, e.g. 0.72; null when the total didn't change"
    )


class DimensionBreakdown(BaseModel):
    model_config = ConfigDict(frozen=True)

    dimension: str
    top_share: float | None = Field(description="The biggest mover's share: how concentrated")
    contributors: list[Contributor] = Field(description="The biggest movers first")


class ChangeBreakdown(BaseModel):
    """The whole explanation: totals, each dimension's movers, and one sentence."""

    model_config = ConfigDict(frozen=True)

    measure: str
    before_label: str
    after_label: str
    total_before: float
    total_after: float
    total_change: float
    percent_change: float | None = Field(description="null when the earlier total was 0")
    dimensions: list[DimensionBreakdown] = Field(description="The one that explains it best first")
    sentence: str


def shape_problem(result: QueryResult) -> str | None:
    """Why `result` can't be broken down (None: it can). Shown to the LLM to repair its SQL."""
    if result.columns != list(COLUMNS):
        return (
            f"The result must have exactly the columns {', '.join(COLUMNS)} in this order; "
            f"it has {', '.join(result.columns) or 'none'}."
        )
    kinds = result.column_kinds or guess_kinds(len(result.columns), result.rows)
    if kinds[2] != "number" or kinds[3] != "number":
        return "The before and after columns must be numbers (use 0 instead of NULL)."
    return None


def explain_change(result: QueryResult, request: ChangeRequest) -> ChangeBreakdown:
    """The breakdown of `request.measure`'s change, from rows shaped like COLUMNS.

    Raises:
        ValueError: the rows aren't shaped like COLUMNS (`shape_problem` says why).
    """
    problem = shape_problem(result)
    if problem is not None:
        raise ValueError(problem)
    by_dimension: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
    for dimension, value, before, after in result.rows:
        by_dimension[_text(dimension)].append((_text(value), _number(before), _number(after)))

    dimensions = [_dimension(name, rows) for name, rows in by_dimension.items()]
    # The best explanation first: the change most concentrated in one value.
    dimensions.sort(key=lambda d: -(abs(d.top_share) if d.top_share is not None else -1.0))
    total_before, total_after = _totals(by_dimension, dimensions)
    total_change = total_after - total_before
    percent = None if total_before == 0 else total_change / abs(total_before)
    breakdown = ChangeBreakdown(
        measure=request.measure,
        before_label=_text(request.before),
        after_label=_text(request.after),
        total_before=total_before,
        total_after=total_after,
        total_change=total_change,
        percent_change=percent,
        dimensions=dimensions,
        sentence="",
    )
    return breakdown.model_copy(update={"sentence": describe(breakdown)})


def _dimension(name: str, rows: Sequence[tuple[str, float, float]]) -> DimensionBreakdown:
    total_change = sum(after - before for _, before, after in rows)
    contributors = [
        Contributor(
            value=value,
            before=before,
            after=after,
            change=after - before,
            share=None if total_change == 0 else (after - before) / total_change,
        )
        for value, before, after in rows
    ]
    # Biggest movers first: the ones that went the way the total went, largest first; when the
    # total didn't move, the largest moves either way.
    if total_change == 0:
        contributors.sort(key=lambda c: -abs(c.change))
    else:
        contributors.sort(key=lambda c: -(c.change / total_change))
    top = contributors[0].share if contributors else None
    return DimensionBreakdown(dimension=name, top_share=top, contributors=contributors[:TOP_VALUES])


def _totals(
    by_dimension: dict[str, list[tuple[str, float, float]]],
    dimensions: Sequence[DimensionBreakdown],
) -> tuple[float, float]:
    """The totals before and after, from the best dimension's rows: every dimension splits the
    same total, and the best one is the one the sentence talks about."""
    if not dimensions:
        return 0.0, 0.0
    rows = by_dimension[dimensions[0].dimension]
    return float(sum(before for _, before, _ in rows)), float(sum(after for _, _, after in rows))


def describe(breakdown: ChangeBreakdown) -> str:
    """One plain sentence, written from the numbers (never by an LLM)."""
    period = f"from {breakdown.before_label} to {breakdown.after_label}"
    totals = f"({format_number(breakdown.total_before)} → {format_number(breakdown.total_after)})"
    if not breakdown.dimensions:
        return f"There were no rows to compare {period}."
    if breakdown.total_change == 0:
        return f"{breakdown.measure} didn't change {period} {totals}."
    went = "rose" if breakdown.total_change > 0 else "fell"
    move = "rise" if breakdown.total_change > 0 else "drop"
    size = (
        f"by {abs(breakdown.percent_change):.0%}"
        if breakdown.percent_change is not None
        else f"by {format_number(abs(breakdown.total_change))}"
    )
    first = f"{breakdown.measure} {went} {size} {totals} {period}."
    best = breakdown.dimensions[0]
    top = best.contributors[0]
    if top.share is None or top.share <= 0:
        return first
    return (
        f"{first} Most of the {move} came from {best.dimension} {top.value} "
        f"({_signed(top.change)}, {top.share:.0%} of it)."
    )


def format_number(value: float) -> str:
    """1234.5 → "1,234.5"; 1000.0 → "1,000"."""
    text = f"{value:,.2f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _signed(value: float) -> str:
    return f"+{format_number(value)}" if value > 0 else f"-{format_number(-value)}"


def _text(value: JsonValue) -> str:
    return "(empty)" if value is None else str(value)


def _number(value: JsonValue) -> float:
    # A NULL is "nothing" in that period (the prompt asks for 0, but a NULL can still slip in).
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0

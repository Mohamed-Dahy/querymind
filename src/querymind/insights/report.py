"""The words of a scheduled report (8.3): a template over the fresh result, with no LLM.

    report = describe_report("Weekly revenue", result, pick_chart(result), previous=41_200.0)
    report.headline   # "Weekly revenue: 43,700, up 6% since the last report."  (the inbox)
    report.short      # the same with no labels from the data                    (the email)
    report.value      # remembered on the watch, so the next report says "since the last report"

What it says depends on the result's shape (the chart picked for it, insights/charts.py):
- **one row**: its first number, and the change since the last report;
- **a line**: the newest point, and its change from the point before;
- **bars**: the total, its change since the last report, and the top 3 bars;
- anything else: how many rows came back (the inbox links to the full table).

`short` never names a value from the rows (a bar's label could be a customer's name): the email
says the number and its change, and the data stays in the app. A template can't misread the
numbers, costs nothing, and works when the workspace's LLM key is gone.
"""

from pydantic import BaseModel, ConfigDict

from querymind.db.executor import QueryResult
from querymind.insights.change import format_number
from querymind.insights.charts import ChartSpec, as_number, line_points

TOP = 3  # bars named in a report


class Report(BaseModel):
    """A report's words and the number to remember for the next one."""

    model_config = ConfigDict(frozen=True)

    headline: str  # for the inbox: may name labels from the rows
    short: str  # for email: the name, the number and its change, no labels
    value: float | None  # None: no single number to compare next time


def describe_report(
    name: str, result: QueryResult, chart: ChartSpec, *, previous: float | None
) -> Report:
    """The report for `result`; `previous` is the value the last report remembered."""
    if not result.rows:
        text = f"{name}: no rows this time."
        return Report(headline=text, short=text, value=None)
    if chart.kind == "line":
        return _line(name, result, chart)
    if chart.kind in ("bar", "stacked_bar") and chart.series:
        return _bars(name, result, chart, previous)
    if len(result.rows) == 1:
        number = next((as_number(v) for v in result.rows[0] if as_number(v) is not None), None)
        if number is not None:
            text = f"{name}: {format_number(number)}{_since(number, previous)}."
            return Report(headline=text, short=text, value=number)
    text = f"{name}: {result.row_count} rows."
    return Report(headline=text, short=text, value=None)


def _line(name: str, result: QueryResult, chart: ChartSpec) -> Report:
    points = [(x, y) for x, y in line_points(result, chart, chart.series[0]) if y is not None]
    if not points:
        text = f"{name}: no values this time."
        return Report(headline=text, short=text, value=None)
    x, value = points[-1]
    if len(points) == 1:
        return Report(
            headline=f"{name}: {format_number(value)} for {x}.",
            short=f"{name}: {format_number(value)}.",
            value=value,
        )
    before_x, before = points[-2]
    change = _change(value, before)
    return Report(
        headline=f"{name}: {format_number(value)} for {x}{change} from {before_x}.",
        short=f"{name}: {format_number(value)}{change} from the period before.",
        value=value,
    )


def _bars(name: str, result: QueryResult, chart: ChartSpec, previous: float | None) -> Report:
    series = chart.series[0]
    total = sum(n for row in result.rows if (n := as_number(row[series])) is not None)
    short = f"{name}: total {format_number(total)}{_since(total, previous)}."
    if chart.kind != "bar" or chart.x is None:
        return Report(headline=short, short=short, value=total)
    x = chart.x
    ranked = sorted(
        ((row[x], n) for row in result.rows if (n := as_number(row[series])) is not None),
        key=lambda bar: bar[1],
        reverse=True,
    )[:TOP]
    top = ", ".join(f"{label} {format_number(n)}" for label, n in ranked)
    return Report(headline=f"{short[:-1]}. Top: {top}.", short=short, value=total)


def _since(value: float, previous: float | None) -> str:
    change = _change(value, previous)
    return f"{change} since the last report" if change else ""


def _change(value: float, before: float | None) -> str:
    """ ", up 6%" / ", down 18%" / ", no change"; empty when there is nothing to compare with
    (no earlier value, or an earlier 0: a percentage of 0 means nothing)."""
    if before is None or before == 0:
        return ""
    if value == before:
        return ", no change"
    share = (value - before) / abs(before)
    word = "up" if share > 0 else "down"
    size = f"{abs(share):.0%}" if abs(share) >= 0.005 else "less than 1%"
    return f", {word} {size}"

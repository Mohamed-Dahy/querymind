"""Which chart fits a result (7.1, insights/charts.py), on small hand-written results.

No database, no LLM: pick_chart is a pure function.
"""

from typing import Any

import pytest
from pydantic import JsonValue

from querymind.db.executor import ColumnKind, QueryResult, kind_of
from querymind.insights.charts import (
    MAX_BARS,
    MAX_PARTS,
    ChartSpec,
    guess_kinds,
    line_points,
    pick_chart,
)


def result(
    columns: list[str],
    rows: list[list[Any]],
    kinds: list[ColumnKind] | None = None,
    masked: list[int] | None = None,
) -> QueryResult:
    return QueryResult(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=False,
        duration_ms=1,
        column_kinds=kinds or [],
        masked_columns=masked or [],
    )


def test_a_date_and_numbers_make_a_line_of_at_most_three_series() -> None:
    rows = [["1997-01-01", 1, 2, 3, 4], ["1997-02-01", 5, 6, 7, 8]]
    spec = pick_chart(result(["month_start", "a", "b", "c", "d"], rows))

    assert spec == ChartSpec(kind="line", x=0, series=[1, 2, 3])


def test_a_whole_number_column_named_like_a_period_is_time() -> None:
    spec = pick_chart(result(["order_year", "sales"], [[1997, 10.5], [1996, 8.0]]))

    assert (spec.kind, spec.x, spec.series) == ("line", 0, [1])


def test_the_databases_type_beats_a_guess() -> None:
    # "1997" as text would never be time; the database says the column is a date.
    rows = [["1997-07-04", 3], ["1997-07-05", 4]]
    assert pick_chart(result(["day", "n"], rows, kinds=["date", "number"])).kind == "line"
    assert pick_chart(result(["code", "n"], rows, kinds=["text", "number"])).kind == "bar"


def test_one_label_and_one_number_make_a_bar() -> None:
    rows = [["Beverages", 267868.18], ["Dairy", 234507.28], ["Grains", 95744.59]]

    assert pick_chart(result(["category", "sales"], rows)) == ChartSpec(kind="bar", x=0, series=[1])


def test_two_labels_and_a_number_make_a_stacked_bar_split_by_the_smaller_one() -> None:
    rows = [
        [cat, year, 1.0] for cat in ("Beverages", "Dairy", "Grains") for year in ("1997", "1998")
    ]
    spec = pick_chart(result(["category", "year_label", "sales"], rows))

    # 3 categories along the axis, each bar split into its 2 years.
    assert spec == ChartSpec(kind="stacked_bar", x=0, series=[2], stack=1)


@pytest.mark.parametrize(
    ("columns", "rows", "masked", "reason"),
    [
        (["n"], [[1]], [], "One row"),
        (["name", "city"], [["a", "x"], ["b", "y"]], [], "No numbers"),
        (["name", "n"], [[f"n{i}", i] for i in range(MAX_BARS + 1)], [], "More than 30 bars"),
        (["name", "n"], [["***", 1], ["***", 2]], [0], "hidden for your role"),
        (["a", "b", "c", "n"], [["x", "y", "z", 1], ["u", "v", "w", 2]], [], "No chart fits"),
    ],
    ids=["one row", "no number", "too many bars", "hidden labels", "3 labels"],
)
def test_no_chart_says_why(
    columns: list[str], rows: list[list[Any]], masked: list[int], reason: str
) -> None:
    spec = pick_chart(result(columns, rows, masked=masked))

    assert spec.kind == "none"
    assert spec.reason is not None and reason in spec.reason


def test_too_many_parts_per_bar_is_no_chart() -> None:
    rows = [[f"c{c}", f"p{p}", 1] for c in range(MAX_PARTS + 1) for p in range(MAX_PARTS + 1)]

    spec = pick_chart(result(["a", "b", "n"], rows))

    assert spec.kind == "none" and spec.reason is not None and "parts" in spec.reason


def test_a_hidden_number_is_never_drawn() -> None:
    spec = pick_chart(result(["name", "salary"], [["a", "***"], ["b", "***"]], masked=[1]))

    assert spec.kind == "none"


def test_guessing_needs_every_value_to_agree_and_ignores_nulls() -> None:
    rows: list[list[JsonValue]] = [[1, "1997-01-01", "x", True, None], [2.5, None, 3, False, None]]

    assert guess_kinds(5, rows) == ["number", "date", "text", "boolean", "text"]


@pytest.mark.parametrize(
    ("oid", "kind"),
    [
        (20, "number"),
        (1700, "number"),
        (1082, "date"),
        (1184, "datetime"),
        (16, "boolean"),
        (25, "text"),
    ],
)
def test_postgres_type_ids_map_to_kinds(oid: int, kind: str) -> None:
    assert kind_of(oid) == kind


def test_line_points_are_sorted_by_time_not_by_row_order() -> None:
    # Months as numbers sort as numbers (9 before 10); a NULL or hidden value becomes None.
    rows: list[list[Any]] = [[10, 100], [9, "***"], [1, 10], [2, None], [None, 5]]
    fresh = result(["month", "sales"], rows, kinds=["number", "number"])

    points = line_points(fresh, ChartSpec(kind="line", x=0, series=[1]), 1)

    assert points == [(1, 10.0), (2, None), (9, None), (10, 100.0)]


def test_line_points_of_iso_dates_and_of_a_chart_that_is_not_a_line() -> None:
    fresh = result(["day", "n"], [["1997-02-01", 2], ["1997-01-01", 1]])

    assert line_points(fresh, pick_chart(fresh), 1) == [("1997-01-01", 1.0), ("1997-02-01", 2.0)]
    assert line_points(fresh, ChartSpec(kind="none"), 1) == []

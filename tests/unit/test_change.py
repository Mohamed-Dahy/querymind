"""Why did it change (7.2, insights/change.py), on fake rows with a planted drop: no DB, no LLM.

The done-when of 7.2 ("works on a planted drop in the sample data") as Mohamed chose it: the
breakdown maths on hand-made rows, where we know which value caused the drop.
"""

from typing import Any

import pytest

from querymind.db.executor import QueryResult
from querymind.insights.change import (
    COLUMNS,
    ChangeRequest,
    explain_change,
    shape_problem,
)

REQUEST = ChangeRequest(
    measure="total_sales", period_column="order_month", before="1998-04", after="1998-05"
)


def rows_result(rows: list[list[Any]], columns: tuple[str, ...] = COLUMNS) -> QueryResult:
    return QueryResult(
        columns=list(columns), rows=rows, row_count=len(rows), truncated=False, duration_ms=1
    )


# The planted drop: total sales 2,000 → 1,000. By country, USA alone lost 700 of the 1,000.
# By category the drop is spread out (400 at most), so country explains it better.
PLANTED = [
    ["country", "USA", 1000, 300],
    ["country", "Germany", 500, 300],
    ["country", "France", 500, 400],
    ["category", "Dairy", 800, 500],
    ["category", "Beverages", 700, 300],
    ["category", "Grains", 500, 200],
]


def test_the_planted_drop_is_found_and_named() -> None:
    breakdown = explain_change(rows_result(PLANTED), REQUEST)

    assert (breakdown.total_before, breakdown.total_after, breakdown.total_change) == (
        2000,
        1000,
        -1000,
    )
    assert breakdown.percent_change == -0.5
    best = breakdown.dimensions[0]
    assert best.dimension == "country"  # concentrated beats spread out
    assert [(c.value, c.change, c.share) for c in best.contributors] == [
        ("USA", -700, 0.7),
        ("Germany", -200, 0.2),
        ("France", -100, 0.1),
    ]
    assert breakdown.sentence == (
        "total_sales fell by 50% (2,000 → 1,000) from 1998-04 to 1998-05. "
        "Most of the drop came from country USA (-700, 70% of it)."
    )


def test_a_rise_names_what_rose_most() -> None:
    rows = [["shipper", "Speedy", 100, 250], ["shipper", "United", 100, 110]]

    breakdown = explain_change(rows_result(rows), REQUEST)

    assert breakdown.sentence.startswith("total_sales rose by 80% (200 → 360)")
    assert "shipper Speedy (+150, 94% of it)" in breakdown.sentence


def test_no_change_divides_by_nothing() -> None:
    rows = [["city", "Berlin", 100, 150], ["city", "Paris", 100, 50]]

    breakdown = explain_change(rows_result(rows), REQUEST)

    assert breakdown.total_change == 0
    assert all(c.share is None for c in breakdown.dimensions[0].contributors)
    assert breakdown.sentence == "total_sales didn't change from 1998-04 to 1998-05 (200 → 200)."


def test_a_new_value_and_nulls_count_as_nothing_in_that_period() -> None:
    rows: list[list[Any]] = [
        ["product", "Chai", None, 40],
        ["product", "Tofu", 0, 10],
        ["product", "Ikura", 30, None],
    ]

    breakdown = explain_change(rows_result(rows), REQUEST)

    # 30 → 50: Chai was new (from nothing), Ikura disappeared.
    assert (breakdown.total_before, breakdown.total_after) == (30, 50)
    assert breakdown.dimensions[0].contributors[0].value == "Chai"


def test_from_zero_there_is_no_percentage() -> None:
    breakdown = explain_change(rows_result([["region", "North", 0, 25]]), REQUEST)

    assert breakdown.percent_change is None
    assert breakdown.sentence.startswith("total_sales rose by 25 (0 → 25)")


@pytest.mark.parametrize(
    ("columns", "rows", "problem"),
    [
        (("dim", "value", "before", "after"), [["a", "b", 1, 2]], "exactly the columns"),
        (COLUMNS, [["a", "b", "1", "2"]], "must be numbers"),
    ],
    ids=["wrong names", "text numbers"],
)
def test_a_wrong_shape_is_explained_for_the_repair(
    columns: tuple[str, ...], rows: list[list[Any]], problem: str
) -> None:
    result = rows_result(rows, columns)

    assert problem in (shape_problem(result) or "")
    with pytest.raises(ValueError, match=problem):
        explain_change(result, REQUEST)


def test_the_right_shape_has_no_problem() -> None:
    assert shape_problem(rows_result(PLANTED)) is None

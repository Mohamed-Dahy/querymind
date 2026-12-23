"""A scheduled report's words (8.3, insights/report.py), on small hand-written results.

No database, no LLM: a template over the rows.
"""

from typing import Any

from querymind.db.executor import QueryResult
from querymind.insights.charts import pick_chart
from querymind.insights.report import describe_report


def result(columns: list[str], rows: list[list[Any]]) -> QueryResult:
    return QueryResult(
        columns=columns, rows=rows, row_count=len(rows), truncated=False, duration_ms=1
    )


def report(columns: list[str], rows: list[list[Any]], previous: float | None = None) -> Any:
    fresh = result(columns, rows)
    return describe_report("Revenue", fresh, pick_chart(fresh), previous=previous)


def test_one_number_with_the_change_since_the_last_report() -> None:
    words = report(["revenue"], [[43_672.0]], previous=41_200.0)

    assert words.headline == "Revenue: 43,672, up 6% since the last report."
    assert words.short == words.headline
    assert words.value == 43_672.0


def test_the_first_report_has_nothing_to_compare_with() -> None:
    words = report(["revenue"], [[43_672.0]])

    assert words.headline == "Revenue: 43,672."


def test_a_change_of_less_than_one_percent_and_no_change() -> None:
    assert report(["r"], [[1001.0]], previous=1000.0).headline == (
        "Revenue: 1,001, up less than 1% since the last report."
    )
    assert report(["r"], [[1000.0]], previous=1000.0).headline == (
        "Revenue: 1,000, no change since the last report."
    )


def test_an_earlier_zero_gives_no_percentage() -> None:
    assert report(["r"], [[5.0]], previous=0.0).headline == "Revenue: 5."


def test_a_line_names_the_newest_point_and_its_change_in_order() -> None:
    # Out of order on purpose: the newest month is found by sorting, not by row order.
    words = report(["month", "sales"], [[2, 120.0], [3, 90.0], [1, 100.0]])

    assert words.headline == "Revenue: 90 for 3, down 25% from 2."
    assert words.short == "Revenue: 90, down 25% from the period before."
    assert words.value == 90.0


def test_bars_give_the_total_and_the_top_three_but_the_email_names_no_label() -> None:
    rows = [["Ana Trujillo", 50.0], ["Bólido", 300.0], ["Chop-suey", 120.0], ["Du monde", 30.0]]

    words = report(["customer", "sales"], rows, previous=400.0)

    assert words.headline == (
        "Revenue: total 500, up 25% since the last report. "
        "Top: Bólido 300, Chop-suey 120, Ana Trujillo 50."
    )
    assert words.short == "Revenue: total 500, up 25% since the last report."
    assert "Bólido" not in words.short
    assert words.value == 500.0


def test_no_rows_and_other_shapes() -> None:
    assert report(["revenue"], []).headline == "Revenue: no rows this time."
    two_texts = report(["a", "b"], [["x", "y"], ["z", "w"]])
    assert two_texts.headline == "Revenue: 2 rows."
    assert two_texts.value is None

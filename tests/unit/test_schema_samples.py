"""Sample rows are cut by Postgres, not Python (audit QM-01b): the SQL built per column."""

import pytest

from querymind.db.schema import (
    MAX_SAMPLE_CHARS,
    SAMPLE_READ_CHARS,
    Column,
    sample_column,
)


@pytest.mark.parametrize(
    "data_type",
    ["integer", "bigint", "double precision", "boolean", "date", "timestamp with time zone"],
)
def test_small_fixed_size_types_are_read_as_they_are(data_type: str) -> None:
    # Numbers stay numbers in the prompt (10248, not '10248').
    column = Column(name="order_id", data_type=data_type)
    assert sample_column(column).as_string(None) == '"order_id"'


@pytest.mark.parametrize(
    "data_type", ["text", "character varying", "character", "jsonb", "ARRAY", "USER-DEFINED", "xml"]
)
def test_any_other_type_is_cut_in_the_query(data_type: str) -> None:
    column = Column(name="notes", data_type=data_type)
    assert sample_column(column).as_string(None) == f'left("notes"::text, {SAMPLE_READ_CHARS})'


def test_a_numeric_stays_a_number_unless_it_is_huge() -> None:
    # numeric has no fixed size (thousands of digits): a giant value is sent as NULL.
    column = Column(name="unit_price", data_type="numeric")
    assert sample_column(column).as_string(None) == (
        f'CASE WHEN octet_length("unit_price"::text) <= {SAMPLE_READ_CHARS} THEN "unit_price" END'
    )


def test_binary_columns_are_not_read_at_all() -> None:
    assert sample_column(Column(name="photo", data_type="bytea")).as_string(None) == "NULL"


def test_column_names_are_quoted() -> None:
    column = Column(name='odd"name', data_type="text")
    assert sample_column(column).as_string(None).startswith('left("odd""name"::text')


def test_enough_is_read_to_still_see_a_value_was_long() -> None:
    # _format_value joins runs of spaces before cutting at MAX_SAMPLE_CHARS: reading more than
    # that keeps its "..." mark for a long value.
    assert SAMPLE_READ_CHARS > MAX_SAMPLE_CHARS

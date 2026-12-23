"""The result size limit (audit QM-01): the SQL that counts the bytes, the error, and its route.

No database: a mock connection. Postgres really counting and stopping a huge result is covered by
tests/integration/test_executor.py (CI).
"""

from types import SimpleNamespace
from typing import Any, get_args
from unittest.mock import MagicMock

import pytest
from psycopg import errors

from querymind.agent.graph import failed_attempt
from querymind.agent.pipeline import _error_from
from querymind.agent.prompts.sql_repair import ERROR_HINTS
from querymind.agent.schemas import SqlAttempt
from querymind.api.errors import error_response
from querymind.db.errors import QueryExecutionError, ResultTooLargeError
from querymind.db.executor import execute_query, size_checked
from querymind.safety.sql_validator import validate_sql

QUERY = validate_sql(
    "SELECT company_name, city FROM customers ORDER BY company_name",
    allowed_tables={"customers"},
    max_rows=10,
)


class CastError(errors.InvalidTextRepresentation):
    """What Postgres raises for a bad cast, with the primary message a real one carries."""

    def __init__(self, primary: str) -> None:
        super().__init__(primary)
        self._primary = primary

    @property
    def diag(self) -> Any:  # a real error reads it from the server's reply
        return SimpleNamespace(message_primary=self._primary)


def connection(*, rows: list[tuple[Any, ...]] | None = None, fails: Exception | None = None) -> Any:
    """A mock connection whose result cursor has two columns plus the size check's."""
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.description = [
        SimpleNamespace(name="company_name", type_code=25),
        SimpleNamespace(name="city", type_code=25),
        SimpleNamespace(name="querymind_size_check", type_code=20),
    ]
    if fails is not None:
        cursor.fetchmany.side_effect = fails
    else:
        cursor.fetchmany.return_value = rows or []
    return conn


# --- The SQL that counts --------------------------------------------------------------------------


def test_the_validated_sql_is_wrapped_unchanged_on_its_own_lines() -> None:
    text = size_checked(QUERY, 5_000_000).as_string(None)
    assert f"FROM (\n{QUERY.sql}\n) AS q" in text


def test_the_wrapper_counts_each_row_s_text_in_a_running_total() -> None:
    text = size_checked(QUERY, 123_456).as_string(None)
    assert "sum(octet_length(ROW(q.*)::text)) OVER running > 123456" in text
    assert "WINDOW running AS (ROWS UNBOUNDED PRECEDING)" in text
    # The error's value depends on the row: a constant one would fail every query when planned.
    assert "('querymind_result_too_large ' || sum(" in text
    assert text.count('"querymind_size_check"') == 1


def test_percent_signs_and_braces_in_the_sql_are_kept_as_they_are() -> None:
    like = validate_sql(
        "SELECT city FROM customers WHERE city LIKE '%a{b}%'",
        allowed_tables={"customers"},
        max_rows=10,
    )
    assert like.sql in size_checked(like, 10_000).as_string(None)


# --- The executor ---------------------------------------------------------------------------------


def test_the_size_check_column_is_not_part_of_the_result() -> None:
    conn = connection(rows=[("Alfreds", "Berlin", None)])
    result = execute_query(conn, QUERY, timeout_seconds=5, max_bytes=50_000)

    assert result.columns == ["company_name", "city"]
    assert result.rows == [["Alfreds", "Berlin"]]
    assert result.column_kinds == ["text", "text"]
    (sent,), _ = conn.cursor.return_value.__enter__.return_value.execute.call_args
    assert "> 50000" in sent.as_string(None)  # the caller's limit, not the default


def test_the_database_s_size_error_becomes_a_result_too_large_error() -> None:
    error = CastError('invalid input syntax for type bigint: "querymind_result_too_large 5000123"')
    with pytest.raises(ResultTooLargeError) as caught:
        execute_query(connection(fails=error), QUERY, timeout_seconds=5, max_bytes=5_000_000)

    assert "5 MB" in str(caught.value)  # for people
    assert "5,000,000 bytes" in caught.value.detail  # for the LLM, with what to do instead
    assert "aggregate" in caught.value.detail


def test_any_other_bad_cast_stays_a_database_error() -> None:
    error = CastError('invalid input syntax for type integer: "abc"')
    with pytest.raises(QueryExecutionError) as caught:
        execute_query(connection(fails=error), QUERY, timeout_seconds=5)
    assert not isinstance(caught.value, ResultTooLargeError)
    assert caught.value.detail == 'invalid input syntax for type integer: "abc"'


# --- Where the error goes -------------------------------------------------------------------------

TOO_LARGE = ResultTooLargeError("The result was too large.", detail="Over 5,000,000 bytes.")


def test_it_is_recorded_as_a_too_large_attempt_and_raised_back_the_same() -> None:
    attempt = failed_attempt("SELECT * FROM customers LIMIT 11", TOO_LARGE)
    assert attempt.error_kind == "too_large"
    assert attempt.detail == "Over 5,000,000 bytes."

    again = _error_from(attempt)
    assert isinstance(again, ResultTooLargeError)
    assert again.detail == TOO_LARGE.detail


def test_every_kind_of_failed_attempt_has_a_repair_hint() -> None:
    kinds = get_args(SqlAttempt.model_fields["error_kind"].annotation)
    assert set(ERROR_HINTS) == set(kinds)


def test_the_api_answers_422_with_its_own_code() -> None:
    status, body = error_response(TOO_LARGE)
    assert (status, body.error) == (422, "result_too_large")
    assert body.message == "The result was too large."

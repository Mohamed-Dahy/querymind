"""execute_query against the real Northwind database, as analyst_ro."""

import psycopg
import pytest

from querymind.config import get_settings
from querymind.db.errors import (
    QueryExecutionError,
    QueryTimeoutError,
    QueryTooHeavyError,
    ResultTooLargeError,
)
from querymind.db.executor import execute_query
from querymind.db.query_cost import cost_limits
from querymind.db.schema import introspect_schema
from querymind.safety import sql_validator
from querymind.safety.sql_validator import ValidatedQuery, validate_sql

pytestmark = pytest.mark.integration

NORTHWIND_TABLES = frozenset({"orders", "customers", "products", "order_details", "categories"})


def validated(sql: str, *, max_rows: int = 100) -> ValidatedQuery:
    return validate_sql(sql, allowed_tables=NORTHWIND_TABLES, max_rows=max_rows)


def forged(sql: str) -> ValidatedQuery:
    """Simulate a validator bug: SQL that never went through validate_sql.

    Uses the private key on purpose, to prove the layers *after* the validator still hold.
    """
    return ValidatedQuery(
        sql=sql, tables=frozenset(), max_rows=100, _key=sql_validator._VALIDATOR_KEY
    )


def test_returns_columns_and_json_safe_rows(ro_conn: psycopg.Connection) -> None:
    result = execute_query(
        ro_conn,
        validated(
            "SELECT order_id, order_date, freight, 1.5::numeric AS ratio "
            "FROM orders ORDER BY order_id LIMIT 2"
        ),
        timeout_seconds=5,
    )
    assert result.columns == ["order_id", "order_date", "freight", "ratio"]
    assert result.rows[0][:2] == [10248, "1996-07-04"]
    assert result.rows[0][3] == 1.5  # Decimal became float
    assert result.row_count == 2
    assert result.truncated is False
    assert result.duration_ms >= 0


def test_aggregate_matches_known_northwind_value(ro_conn: psycopg.Connection) -> None:
    result = execute_query(ro_conn, validated("SELECT count(*) FROM orders"), timeout_seconds=5)
    assert result.rows == [[830]]


def test_more_rows_than_max_are_cut_and_flagged(ro_conn: psycopg.Connection) -> None:
    result = execute_query(
        ro_conn, validated("SELECT * FROM orders", max_rows=5), timeout_seconds=5
    )
    assert result.row_count == 5
    assert len(result.rows) == 5
    assert result.truncated is True


def test_exactly_max_rows_is_not_truncated(ro_conn: psycopg.Connection) -> None:
    # 8 categories in Northwind, max_rows 8: everything fits, nothing was cut.
    result = execute_query(
        ro_conn, validated("SELECT * FROM categories", max_rows=8), timeout_seconds=5
    )
    assert result.row_count == 8
    assert result.truncated is False


def test_empty_result(ro_conn: psycopg.Connection) -> None:
    result = execute_query(
        ro_conn, validated("SELECT * FROM orders WHERE order_id < 0"), timeout_seconds=5
    )
    assert result.rows == []
    assert result.truncated is False
    assert "order_id" in result.columns  # columns are known even with no rows


def test_slow_query_times_out(ro_conn: psycopg.Connection) -> None:
    # pg_sleep is blocked by the validator, so use an allowed but very slow query.
    slow = validated("SELECT count(*) FROM generate_series(1, 1000000000) AS g(n)")
    with pytest.raises(QueryTimeoutError, match="longer than 1 s"):
        execute_query(ro_conn, slow, timeout_seconds=1)


def test_sql_error_has_a_clean_message(ro_conn: psycopg.Connection) -> None:
    with pytest.raises(QueryExecutionError) as info:
        execute_query(ro_conn, validated("SELECT no_such_column FROM orders"), timeout_seconds=5)
    assert info.value.detail == 'column "no_such_column" does not exist'
    assert str(info.value) == (
        'The database could not run the query: column "no_such_column" does not exist'
    )


def test_connection_is_usable_after_an_error(ro_conn: psycopg.Connection) -> None:
    with pytest.raises(QueryExecutionError):
        execute_query(ro_conn, validated("SELECT 1 / 0"), timeout_seconds=5)
    result = execute_query(ro_conn, validated("SELECT 1"), timeout_seconds=5)
    assert result.rows == [[1]]


def test_works_after_other_queries_on_the_same_connection(ro_conn: psycopg.Connection) -> None:
    # The CLI reuses one connection: introspection first, then queries.
    introspect_schema(ro_conn)
    result = execute_query(ro_conn, validated("SELECT count(*) FROM products"), timeout_seconds=5)
    assert result.rows == [[77]]


def test_timeout_does_not_stick_to_the_connection(ro_conn: psycopg.Connection) -> None:
    execute_query(ro_conn, validated("SELECT 1"), timeout_seconds=1)
    # SET LOCAL only lasts until the end of that query's transaction.
    [(timeout,)] = ro_conn.execute("SHOW statement_timeout").fetchall()
    assert timeout != "1s"


# --- Defense in depth: even SQL that skipped the validator can't write ---------------------


@pytest.mark.parametrize(
    ("sql", "stopped_by"),
    [
        # Layer: the server-side cursor and the size check's subquery (QM-01): both accept only a
        # query, and a data-modifying WITH is refused anywhere but the top level. DELETE and
        # UPDATE are non-reserved words in Postgres, so inside the subquery's brackets they are
        # read as a table name: the syntax error lands on the word after them.
        ("DELETE FROM orders", 'syntax error at or near "FROM"'),
        ("UPDATE products SET unit_price = 0", 'syntax error at or near "SET"'),
        (
            "WITH gone AS (DELETE FROM orders RETURNING *) SELECT count(*) FROM gone",
            "WITH clause containing a data-modifying statement must be at the top level",
        ),
        ("SELECT * INTO stolen FROM orders", "SELECT ... INTO is not allowed here"),
        # Layer: the READ ONLY transaction. A write disguised as a SELECT still fails.
        ("SELECT lo_create(0)", "cannot execute lo_create() in a read-only transaction"),
        # Layer: the role's privileges.
        ("SELECT * FROM pg_authid", "permission denied for table pg_authid"),
    ],
)
def test_writes_fail_even_without_the_validator(
    ro_conn: psycopg.Connection, sql: str, stopped_by: str
) -> None:
    with pytest.raises(QueryExecutionError) as info:
        execute_query(ro_conn, forged(sql), timeout_seconds=5)
    assert info.value.detail == stopped_by
    result = execute_query(ro_conn, validated("SELECT count(*) FROM orders"), timeout_seconds=5)
    assert result.rows == [[830]]  # nothing was deleted


# --- The query cost check (9.4), with the real planner -------------------------------------------

# Four tables crossed (830 x 2,155^3, about 8 trillion rows): far above QUERY_COST_MAX whatever the
# plan. Three were too close to the line: a parallel plan divides the estimate by about 2.4.
CROSS_JOIN_TOTAL = (
    "SELECT count(*) FROM orders, order_details AS a, order_details AS b, order_details AS c"
)


def test_a_cross_join_counted_in_full_is_refused_before_it_runs(
    ro_conn: psycopg.Connection,
) -> None:
    limits = cost_limits(get_settings())
    assert limits is not None
    with pytest.raises(QueryTooHeavyError):
        execute_query(ro_conn, validated(CROSS_JOIN_TOTAL), timeout_seconds=5, cost_limits=limits)
    # Refused at once, not after the timeout, and the connection is still usable.
    assert execute_query(ro_conn, validated("SELECT 1"), timeout_seconds=5).rows == [[1]]


def test_a_normal_query_has_a_small_estimate(ro_conn: psycopg.Connection) -> None:
    limits = cost_limits(get_settings())
    result = execute_query(
        ro_conn, validated("SELECT count(*) FROM orders"), timeout_seconds=5, cost_limits=limits
    )
    assert result.rows == [[830]]
    assert result.query_cost is not None and 0 < result.query_cost.total_cost < 1_000
    assert not result.heavy


def test_listing_rows_of_a_cross_join_is_cheap_because_the_limit_stops_it(
    ro_conn: psycopg.Connection,
) -> None:
    result = execute_query(
        ro_conn,
        validated("SELECT * FROM orders, order_details"),
        timeout_seconds=5,
        cost_limits=cost_limits(get_settings()),
    )
    assert result.row_count == 100


# --- The result size limit (audit QM-01): the database counts the bytes and stops ---------------


def test_one_huge_value_is_stopped_before_it_is_sent(ro_conn: psycopg.Connection) -> None:
    # One cell of about 16 kB (every ship name joined) against a 10 kB limit.
    names = validated("SELECT string_agg(ship_name, ',') AS names FROM orders")
    with pytest.raises(ResultTooLargeError):
        execute_query(ro_conn, names, timeout_seconds=5, max_bytes=10_000)
    # The transaction was rolled back: the connection still works.
    assert execute_query(ro_conn, validated("SELECT 1"), timeout_seconds=5).rows == [[1]]


def test_many_small_rows_over_the_limit_are_stopped(ro_conn: psycopg.Connection) -> None:
    with pytest.raises(ResultTooLargeError):
        execute_query(
            ro_conn, validated("SELECT * FROM orders"), timeout_seconds=5, max_bytes=5_000
        )


def test_the_same_rows_under_the_limit_come_back_whole(ro_conn: psycopg.Connection) -> None:
    result = execute_query(
        ro_conn, validated("SELECT * FROM orders"), timeout_seconds=5, max_bytes=1_000_000
    )
    assert result.row_count == 100
    assert "querymind_size_check" not in result.columns
    assert all(len(row) == len(result.columns) for row in result.rows)


def test_the_size_check_keeps_the_order_and_the_column_kinds(ro_conn: psycopg.Connection) -> None:
    result = execute_query(
        ro_conn,
        validated("SELECT order_id, order_date FROM orders ORDER BY order_id DESC", max_rows=3),
        timeout_seconds=5,
    )
    assert [row[0] for row in result.rows] == [11077, 11076, 11075]
    assert result.column_kinds == ["number", "date"]
    assert result.truncated


@pytest.mark.parametrize(
    ("sql", "columns", "rows"),
    [
        ("SELECT 1 + 1", ["?column?"], [[2]]),  # an unnamed column
        ("WITH t AS (SELECT count(*) AS n FROM orders) SELECT n FROM t", ["n"], [[830]]),
        (  # the same name twice
            "SELECT o.order_id, d.order_id FROM orders AS o "
            "JOIN order_details AS d ON d.order_id = o.order_id ORDER BY o.order_id, d.product_id "
            "LIMIT 1",
            ["order_id", "order_id"],
            [[10248, 10248]],
        ),
    ],
)
def test_any_select_still_runs_inside_the_size_check(
    ro_conn: psycopg.Connection, sql: str, columns: list[str], rows: list[list[int]]
) -> None:
    result = execute_query(ro_conn, validated(sql), timeout_seconds=5)
    assert result.columns == columns
    assert result.rows == rows

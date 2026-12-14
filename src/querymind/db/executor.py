"""Run a validated query as the read-only role, with a timeout and a row cap.

    with connect_readonly(settings) as conn:
        result = execute_query(conn, validated, timeout_seconds=10)
    result.columns, result.rows, result.truncated

Safety layers applied here, on top of the validator (CLAUDE.md §8.1 and §8.3):
  - only a `ValidatedQuery` is accepted, never a plain string;
  - the transaction is READ ONLY, even if the role's default were ever changed;
  - `SET LOCAL statement_timeout` stops long queries (and is reset when the transaction ends);
  - `querymind.scope` is set for this transaction only: whose rows the database's row-level
    security policies let through (5.3, safety/row_scope.py; None = every row);
  - the planner's estimate is checked first (9.4, db/query_cost.py): a far too heavy query is
    refused before it runs, a heavy one is flagged for a warning;
  - a server-side cursor sends at most `max_rows + 1` rows over the network, whatever the SQL;
  - those rows may add up to at most `max_bytes` (audit QM-01): the database counts them and stops
    before sending the row that would go past it, so no query can fill the API's memory;
  - psycopg errors become our own QueryError types with short, user-safe messages.
"""

import datetime as dt
import logging
import time
import uuid
from decimal import Decimal
from typing import Literal

import psycopg
from psycopg import errors, sql
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from querymind.config import DEFAULT_MAX_RESULT_BYTES
from querymind.db.errors import (
    QueryExecutionError,
    QueryTimeoutError,
    QueryTooHeavyError,
    ResultTooLargeError,
)
from querymind.db.query_cost import CostLimits, QueryCost, explain, judge
from querymind.safety.row_scope import SCOPE_SETTING, RowScope, scope_value
from querymind.safety.sql_validator import ValidatedQuery

logger = logging.getLogger(__name__)

# What a column holds, for charts (7.1): from Postgres' own type, not guessed from the values.
ColumnKind = Literal["number", "date", "datetime", "boolean", "text"]

# Postgres type ids (`pg_type.oid`, fixed for built-in types) → kind. Anything else is text.
_KIND_OF_OID: dict[int, ColumnKind] = {
    16: "boolean",  # bool
    20: "number",  # int8 / bigint (COUNT(*) gives this)
    21: "number",  # int2
    23: "number",  # int4
    700: "number",  # float4
    701: "number",  # float8
    790: "number",  # money
    1700: "number",  # numeric (SUM, AVG of numerics)
    1082: "date",  # date
    1114: "datetime",  # timestamp
    1184: "datetime",  # timestamptz
}


# QM-01: the size check's extra last column (dropped before the rows are returned), and the words
# its error carries, so it can be told apart from any other database error.
_SIZE_COLUMN = "querymind_size_check"
_SIZE_MARKER = "querymind_result_too_large"


def kind_of(type_oid: int) -> ColumnKind:
    """A result column's kind from its Postgres type id (`cursor.description[i].type_code`)."""
    return _KIND_OF_OID.get(type_oid, "text")


class QueryResult(BaseModel):
    """What a query returned, ready to send as JSON (API, UI, LLM summary)."""

    model_config = ConfigDict(frozen=True)

    columns: list[str]
    rows: list[list[JsonValue]]
    row_count: int  # rows returned here (at most max_rows)
    truncated: bool  # True if more rows existed and were cut off
    duration_ms: int
    # Positions in `columns` whose values are personal data, masked for this user (5.4).
    masked_columns: list[int] = []
    # The row tags that limited these rows (5.3, U7.2): the user's scope, when the SQL read a table
    # with row security. None: nothing was limited. Set by the pipeline, which knows the schema.
    row_scope: list[str] | None = None
    # One kind per column (7.1), from the database's types. Empty when the result wasn't read
    # from a cursor (tests, old saved data): then charts guess from the values instead.
    column_kinds: list[ColumnKind] = []
    # The planner's estimate (9.4), when it was checked; for the log and the audit. `heavy` is
    # set when it was above the warning line: the user is told it may be slow. Neither is part
    # of the result's JSON (`exclude`): they describe the query, not its rows.
    query_cost: QueryCost | None = Field(default=None, exclude=True)
    heavy: bool = Field(default=False, exclude=True)


def execute_query(
    conn: psycopg.Connection,
    query: ValidatedQuery,
    *,
    timeout_seconds: int,
    row_scope: RowScope = None,
    cost_limits: CostLimits | None = None,
    max_bytes: int = DEFAULT_MAX_RESULT_BYTES,
) -> QueryResult:
    """Run `query` on `conn` (a read-only connection) and return its rows as JSON-safe values.

    `row_scope` (5.3): the rows this user may see, for the database's row-level security; None =
    every row (evals, scripts, an admin). The API always passes the user's own.
    `cost_limits` (9.4): check the planner's estimate first; None = no check (scripts, tests).
    `max_bytes` (QM-01): the most bytes the rows may add up to; always checked.

    Raises:
        TypeError: `query` is not a ValidatedQuery (e.g. a plain SQL string).
        QueryTooHeavyError: the estimate is above `cost_limits.refuse_above`; nothing ran.
        QueryTimeoutError: it ran longer than `timeout_seconds`.
        ResultTooLargeError: the rows add up to more than `max_bytes`.
        QueryExecutionError: Postgres reported any other error.
    """
    # mypy already rejects a plain string; this also catches it at runtime (e.g. untyped code).
    if not isinstance(query, ValidatedQuery):
        raise TypeError(f"execute_query needs a ValidatedQuery, got {type(query).__name__}")

    started = time.perf_counter()
    cost: QueryCost | None = None
    try:
        # One transaction per query: committed if it works, rolled back on any error, so the
        # connection is clean for the next query either way.
        with conn.transaction():
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute(
                sql.SQL("SET LOCAL statement_timeout = {}").format(
                    sql.Literal(f"{timeout_seconds}s")
                )
            )
            # 5.3: whose rows. Set in *every* transaction, "every row" too, so a scope can't
            # come from the connection's default or from an earlier query. `true` = local to
            # this transaction; the value is a parameter, never part of the SQL text.
            conn.execute("SELECT set_config(%s, %s, true)", (SCOPE_SETTING, scope_value(row_scope)))
            # 9.4: after the scope (row security changes the plan), before anything runs.
            if cost_limits is not None:
                cost = _estimate(conn, query)
                if cost is not None and judge(cost, cost_limits) == "refuse":
                    raise _too_heavy(cost)
            # A *named* cursor lives on the server (DECLARE ... CURSOR): rows only cross the
            # network when we fetch them, so we never receive more than max_rows + 1.
            with conn.cursor(name="querymind_result") as cursor:
                cursor.execute(size_checked(query, max_bytes))
                raw_rows = cursor.fetchmany(query.max_rows + 1)
                # The last column is the size check's (always NULL here): not part of the answer.
                described = (cursor.description or [])[:-1]
                columns = [column.name for column in described]
                kinds = [kind_of(column.type_code) for column in described]
    except QueryTooHeavyError:
        logger.warning(
            "query refused as too heavy",
            extra={"sql": query.sql, "total_cost": cost.total_cost if cost else None},
        )
        raise
    except errors.QueryCanceled as exc:
        logger.warning("query timed out", extra={"sql": query.sql, "timeout_s": timeout_seconds})
        raise QueryTimeoutError(
            f"The query took longer than {timeout_seconds} s and was stopped."
        ) from exc
    except psycopg.Error as exc:
        detail = _postgres_message(exc)
        if isinstance(exc, errors.InvalidTextRepresentation) and _SIZE_MARKER in detail:
            logger.warning(
                "query result too large", extra={"sql": query.sql, "max_bytes": max_bytes}
            )
            raise _too_large(max_bytes) from exc
        logger.warning("query failed", extra={"sql": query.sql, "detail": detail})
        raise QueryExecutionError(
            f"The database could not run the query: {detail}", detail=detail
        ) from exc

    truncated = len(raw_rows) > query.max_rows
    rows = [[to_json_value(value) for value in row[:-1]] for row in raw_rows[: query.max_rows]]
    duration_ms = round((time.perf_counter() - started) * 1000)
    logger.info(
        "query executed",
        extra={
            "tables": sorted(query.tables),
            "row_count": len(rows),
            "truncated": truncated,
            "duration_ms": duration_ms,
            "total_cost": cost.total_cost if cost else None,
        },
    )
    return QueryResult(
        columns=columns,
        rows=rows,
        row_count=len(rows),
        truncated=truncated,
        duration_ms=duration_ms,
        column_kinds=kinds,
        query_cost=cost,
        heavy=cost is not None and cost_limits is not None and judge(cost, cost_limits) == "warn",
    )


def size_checked(query: ValidatedQuery, max_bytes: int) -> sql.Composed:
    """`query` wrapped so the database itself refuses to send more than `max_bytes` (QM-01).

    Each row's text form (what Postgres sends) is measured, and a running total kept in the
    result's own order. The row that takes the total past `max_bytes` makes the database raise
    an error instead of sending it: a cast of words to a number, the only way plain SQL can
    raise, which must depend on the row (a constant one would fail when the query is planned).
    So no huge value, and no pile of rows, ever reaches this process.

    The validator always adds a LIMIT, so the inner query's ORDER BY and row cap stay as they
    were. The newlines keep the closing bracket out of any comment (the validator drops those).
    """
    return sql.SQL(
        "SELECT q.*, CASE WHEN sum(octet_length(ROW(q.*)::text)) OVER running > {limit}"
        " THEN ({marker} || sum(octet_length(ROW(q.*)::text)) OVER running)::bigint"
        " END AS {column}\n"
        "FROM (\n{inner}\n) AS q\n"
        "WINDOW running AS (ROWS UNBOUNDED PRECEDING)"
    ).format(
        limit=sql.Literal(max_bytes),
        marker=sql.Literal(f"{_SIZE_MARKER} "),
        column=sql.Identifier(_SIZE_COLUMN),
        inner=sql.SQL(query.sql),  # the validated SQL, unchanged
    )


def _estimate(conn: psycopg.Connection, query: ValidatedQuery) -> QueryCost | None:
    """The planner's estimate, or None if its reply can't be read (then the query runs unchecked,
    still under the timeout: an odd EXPLAIN mustn't block every answer). Database errors are
    raised: the query itself would fail the same way."""
    try:
        return explain(conn, query)
    except ValueError as exc:
        logger.warning("query cost unknown", extra={"reason": str(exc)})
        return None


def _too_heavy(cost: QueryCost) -> QueryTooHeavyError:
    """The refusal: a message for people, and a detail that tells the LLM how to fix it."""
    rows = f"{cost.plan_rows:,}"
    return QueryTooHeavyError(
        "The query would take too much work on the database, so it wasn't run.",
        detail=f"The planner estimates a cost of {cost.total_cost:,.0f} and {rows} result rows, "
        "far above the limit: probably a missing join condition (a cross join). Join every table "
        "on its key, filter, or aggregate before returning rows.",
    )


def _too_large(max_bytes: int) -> ResultTooLargeError:
    """The refusal: a message for people, and a detail that tells the LLM how to fix it."""
    return ResultTooLargeError(
        f"The result was too large to send (over {max_bytes / 1_000_000:g} MB), so it was stopped.",
        detail=f"The rows add up to more than {max_bytes:,} bytes. Return fewer or shorter "
        "columns, or aggregate (GROUP BY, count, sum) instead of listing long values.",
    )


def to_json_value(value: object) -> JsonValue:
    """Convert one database value to something JSON can hold.

    Decimal → float, dates/times → ISO text, intervals → text like '3 days, 0:00:00',
    UUID → text, arrays → lists, raw bytes → a size note (never the bytes themselves).
    """
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dt.date | dt.time):  # dt.datetime is a dt.date too
        return value.isoformat()
    if isinstance(value, dt.timedelta | uuid.UUID):
        return str(value)
    if isinstance(value, bytes | memoryview):
        return f"<binary, {len(value)} bytes>"
    if isinstance(value, list | tuple):
        return [to_json_value(item) for item in value]
    if isinstance(value, dict):  # json / jsonb columns
        return {str(key): to_json_value(item) for key, item in value.items()}
    return str(value)


def _postgres_message(exc: psycopg.Error) -> str:
    """Postgres's short primary message, without connection details or internal context."""
    primary = exc.diag.message_primary if exc.diag else None
    return primary or type(exc).__name__

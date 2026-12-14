"""The query cost check (9.4): reading EXPLAIN, the limits, and where the executor runs it.

No database: a fake connection records the statements in order. The real planner on a real cross
join is covered by tests/integration/test_executor.py.
"""

from contextlib import nullcontext
from typing import Any, NamedTuple
from uuid import uuid4

import pytest
from psycopg import sql
from pydantic import SecretStr

from querymind.agent.confidence import score_confidence
from querymind.agent.events import AttemptFailedEvent, TraceBuilder
from querymind.agent.registry import database_settings
from querymind.agent.sanity import check_result
from querymind.agent.schemas import AnswerSummary, AskResult, SqlAttempt
from querymind.api.schemas import AskResponse
from querymind.config import DEFAULT_MAX_RESULT_BYTES, Settings
from querymind.db.errors import QueryTooHeavyError
from querymind.db.executor import QueryResult, execute_query, size_checked
from querymind.db.query_cost import CostLimits, QueryCost, cost_limits, judge, parse_plan
from querymind.safety.sql_validator import validate_sql

LIMITS = CostLimits(warn_above=1_000, refuse_above=100_000)


class Column(NamedTuple):
    """One entry of `cursor.description`: what the executor reads of it."""

    name: str
    type_code: int


def plan(total: float, rows: int = 10) -> list[dict[str, Any]]:
    """What `EXPLAIN (FORMAT JSON)` returns (psycopg reads the json into Python)."""
    return [{"Plan": {"Node Type": "Seq Scan", "Total Cost": total, "Plan Rows": rows}}]


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "postgres_host": "127.0.0.1",
        "postgres_port": 5433,
        "postgres_db": "northwind",
        "postgres_admin_user": "admin",
        "postgres_admin_password": SecretStr("x"),
        "analyst_ro_user": "analyst_ro",
        "analyst_ro_password": SecretStr("x"),
        "llm_provider": "groq",
        "groq_api_key": SecretStr("gsk_test"),
        "groq_model": "openai/gpt-oss-120b",
    }
    return Settings.model_validate(values | overrides)


# --- Reading the plan, and the verdict ----------------------------------------------------------


def test_the_top_node_s_estimates_are_read() -> None:
    assert parse_plan(plan(1234.5, rows=77)) == QueryCost(total_cost=1234.5, plan_rows=77)


@pytest.mark.parametrize(
    "bad", [[], {}, [1], [{"Plan": None}], [{"Plan": {"Total Cost": "x", "Plan Rows": 1}}]]
)
def test_anything_else_is_not_a_plan(bad: Any) -> None:
    with pytest.raises(ValueError):
        parse_plan(bad)


@pytest.mark.parametrize(
    ("total", "verdict"),
    [(10, "ok"), (1_000, "ok"), (1_001, "warn"), (100_000, "warn"), (100_001, "refuse")],
)
def test_the_verdict_follows_the_two_lines(total: float, verdict: str) -> None:
    assert judge(QueryCost(total_cost=total, plan_rows=1), LIMITS) == verdict


def test_without_a_refuse_line_it_only_warns() -> None:
    warn_only = CostLimits(warn_above=1_000, refuse_above=None)
    assert judge(QueryCost(total_cost=1e15, plan_rows=1), warn_only) == "warn"


def test_the_limits_come_from_the_settings_and_can_be_turned_off() -> None:
    assert cost_limits(settings()) == CostLimits(warn_above=100_000, refuse_above=10_000_000)
    assert cost_limits(settings(query_cost_check=False)) is None


def test_users_own_databases_only_warn() -> None:
    limits = cost_limits(database_settings(settings()))
    assert limits == CostLimits(warn_above=100_000, refuse_above=None)


# --- Where the executor runs it ------------------------------------------------------------------


class FakeCursor:
    """The result cursor: logs the SQL it runs, and returns one row plus the size check's column
    (QM-01), which the executor drops."""

    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.description = [Column("n", 20), Column("querymind_size_check", 20)]

    def __enter__(self) -> "FakeCursor":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, query: sql.Composable) -> None:
        self.log.append(f"cursor: {query.as_string(None)}")

    def fetchmany(self, _size: int) -> list[tuple[Any, ...]]:
        return [(91, None)]


class FakeConnection:
    """Records every statement, and answers EXPLAIN with `explained`."""

    def __init__(self, explained: Any) -> None:
        self.log: list[str] = []
        self.explained = explained

    def transaction(self) -> Any:
        return nullcontext()

    def execute(self, query: Any, _params: Any = None) -> "FakeConnection":
        text = query if isinstance(query, str) else "SET LOCAL statement_timeout"
        self.log.append(text)
        return self

    def fetchone(self) -> tuple[Any, ...]:
        return (self.explained,)

    def cursor(self, name: str) -> FakeCursor:
        return FakeCursor(self.log)


QUERY = validate_sql(
    "SELECT count(*) AS n FROM customers", allowed_tables={"customers"}, max_rows=1000
)
# What the result cursor runs: the query inside the size check (QM-01).
RUN = f"cursor: {size_checked(QUERY, DEFAULT_MAX_RESULT_BYTES).as_string(None)}"


def run(conn: FakeConnection, limits: CostLimits | None = LIMITS) -> QueryResult:
    return execute_query(conn, QUERY, timeout_seconds=10, cost_limits=limits)  # type: ignore[arg-type]


def test_explain_runs_after_the_row_scope_and_before_the_query() -> None:
    conn = FakeConnection(plan(10))
    run(conn)
    explain = f"EXPLAIN (FORMAT JSON) {QUERY.sql}"
    assert conn.log.index(explain) > conn.log.index("SELECT set_config(%s, %s, true)")
    assert conn.log.index(explain) < conn.log.index(RUN)


def test_a_too_heavy_query_never_runs() -> None:
    conn = FakeConnection(plan(5_000_000, rows=10**9))
    with pytest.raises(QueryTooHeavyError) as caught:
        run(conn)
    assert RUN not in conn.log
    assert "5,000,000" in caught.value.detail  # the LLM sees the estimate
    assert "join" in caught.value.detail


def test_a_heavy_query_runs_and_is_flagged() -> None:
    result = run(FakeConnection(plan(50_000, rows=1234)))
    assert result.rows == [[91]]
    assert result.heavy
    assert result.query_cost == QueryCost(total_cost=50_000, plan_rows=1234)


def test_the_estimate_is_not_part_of_the_result_s_json() -> None:
    dumped = run(FakeConnection(plan(50_000))).model_dump()
    assert "query_cost" not in dumped and "heavy" not in dumped


def test_without_limits_nothing_is_explained() -> None:
    conn = FakeConnection(plan(10))
    result = run(conn, limits=None)
    assert not any(line.startswith("EXPLAIN") for line in conn.log)
    assert result.query_cost is None and not result.heavy


def test_an_unreadable_plan_lets_the_query_run_unchecked() -> None:
    result = run(FakeConnection("not a plan"))
    assert result.rows == [[91]]
    assert result.query_cost is None


# --- What the user sees --------------------------------------------------------------------------

HEAVY = QueryResult(
    columns=["n"],
    rows=[[91]],
    row_count=1,
    truncated=False,
    duration_ms=2,
    query_cost=QueryCost(total_cost=50_000, plan_rows=1234),
    heavy=True,
)


def test_a_heavy_result_gets_a_warning_with_the_estimate() -> None:
    (warning,) = check_result(HEAVY)
    assert warning.code == "heavy_query"
    assert "1,234 rows" in warning.message


def test_a_heavy_query_doesn_t_lower_the_confidence() -> None:
    confidence = score_confidence(
        failed_attempts=[], warnings=check_result(HEAVY), truncated=False, self_assessment=None
    )
    assert confidence.level == "high"
    assert confidence.reasons == ()


# --- A too heavy attempt is reported like any failed try (/ask and /ask/stream) ----------------

TOO_HEAVY = SqlAttempt(
    sql="SELECT count(*) FROM orders, orders AS b LIMIT 1001",
    error_kind="too_heavy",
    message="The query would take too much work on the database, so it wasn't run.",
    detail="The planner estimates a cost of 30,000,000.",
)


def test_the_reply_lists_a_too_heavy_try() -> None:
    result = AskResult(
        question="q",
        sql="SELECT 1 LIMIT 1001",
        explanation="",
        result=HEAVY,
        answer=AnswerSummary(text="1.", from_llm=True),
        confidence=score_confidence(
            failed_attempts=[TOO_HEAVY], warnings=[], truncated=False, self_assessment=None
        ),
        failed_attempts=(TOO_HEAVY,),
    )
    reply = AskResponse.from_result(result, conversation_id=uuid4())
    assert [a.kind for a in reply.attempts] == ["too_heavy"]


def test_the_stream_reports_a_too_heavy_try() -> None:
    builder = TraceBuilder(total_tables=2)
    builder.events("tasks", {"id": "t1", "name": "run_sql", "input": {}, "triggers": []})
    events = builder.events(
        "tasks",
        {"id": "t1", "name": "run_sql", "error": None, "result": {"attempts": [TOO_HEAVY]}},
    )
    failed = [e for e in events if isinstance(e, AttemptFailedEvent)]
    assert [e.kind for e in failed] == ["too_heavy"]

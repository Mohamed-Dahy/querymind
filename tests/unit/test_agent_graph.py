"""The agent graph with a fake LLM and a stubbed executor: no DB, no network.

Wiring (2.1), the self-correction loop (2.2) and the sanity check (2.3). The real DB + graph
path is covered by tests/integration/test_pipeline.py.
"""

from collections import deque
from typing import Any, cast
from unittest.mock import MagicMock

import psycopg
import pytest
from pydantic import BaseModel, SecretStr

from querymind.agent import graph as graph_module
from querymind.agent.graph import build_graph, turn_from
from querymind.agent.schemas import AnswerSummary, Clarification, SqlAttempt, SqlDraft
from querymind.agent.state import AgentContext, AgentState
from querymind.config import Settings
from querymind.db.errors import (
    DatabaseUnavailableError,
    QueryExecutionError,
    QueryTimeoutError,
    QueryTooHeavyError,
    ResultTooLargeError,
)
from querymind.db.executor import QueryResult
from querymind.db.query_cost import CostLimits
from querymind.llm import LLMOutputError, LLMProviderError
from querymind.llm.fake import FakeLLMProvider
from querymind.safety.sql_validator import ValidatedQuery

RESULT = QueryResult(columns=["n"], rows=[[91]], row_count=1, truncated=False, duration_ms=2)
EMPTY = QueryResult(columns=["n"], rows=[], row_count=0, truncated=False, duration_ms=2)
DOUBLED = QueryResult(
    columns=["city"], rows=[["Berlin"], ["Berlin"]], row_count=2, truncated=False, duration_ms=2
)
NEGATIVE = QueryResult(
    columns=["total_sales"], rows=[[-5.0]], row_count=1, truncated=False, duration_ms=2
)
START: AgentState = {
    "question": "How many customers are there?",
    "schema_text": "Table customers (customer_id text PK, ...)",
    "table_names": ["customers", "orders"],
}
ROUND_ERROR = "function round(double precision, integer) does not exist"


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
        "max_rows": 1000,
        "max_sql_attempts": 3,
    }
    return Settings.model_validate(values | overrides)


class StubExecutor:
    """Stands in for execute_query: records each query; answers with the next queued reply
    (a result to return, or an error to raise), and RESULT once the queue is empty."""

    def __init__(self) -> None:
        self.queries: list[ValidatedQuery] = []
        self.replies: deque[QueryResult | Exception] = deque()
        self.scopes: list[tuple[str, ...] | None] = []  # the row scope of each query (5.3)
        self.cost_limits: list[CostLimits | None] = []  # the cost check asked for (9.4)
        self.max_bytes: list[int | None] = []  # the result size limit asked for (QM-01)

    def __call__(
        self,
        conn: psycopg.Connection,
        query: ValidatedQuery,
        *,
        timeout_seconds: int,
        row_scope: tuple[str, ...] | None = None,
        cost_limits: CostLimits | None = None,
        max_bytes: int | None = None,
    ) -> QueryResult:
        self.queries.append(query)
        self.cost_limits.append(cost_limits)
        self.max_bytes.append(max_bytes)
        self.scopes.append(row_scope)
        reply = self.replies.popleft() if self.replies else RESULT
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def executor(monkeypatch: pytest.MonkeyPatch) -> StubExecutor:
    stub = StubExecutor()
    monkeypatch.setattr(graph_module, "execute_query", stub)
    return stub


def context(llm: FakeLLMProvider, connect: MagicMock | None = None, **options: Any) -> AgentContext:
    attempts = options.pop("max_sql_attempts", 3)
    return AgentContext(
        llm=llm,
        settings=settings(max_sql_attempts=attempts),
        connect=connect or MagicMock(),
        **options,
    )


def draft(sql: str) -> SqlDraft:
    return SqlDraft(sql=sql, explanation="Counts the customers.", tables_used=["customers"])


GOOD = draft("SELECT count(*) AS n FROM customers")


def answering_llm() -> FakeLLMProvider:
    """A fake LLM that writes a count query, then summarizes it."""
    return FakeLLMProvider([GOOD, "There are 91."])


def db_error(detail: str = ROUND_ERROR) -> QueryExecutionError:
    return QueryExecutionError(f"The database could not run the query: {detail}", detail=detail)


# --- Wiring (2.1) ----------------------------------------------------------------------------


def test_nodes_run_in_order_and_fill_the_state(executor: StubExecutor) -> None:
    steps = [
        next(iter(update))  # "updates" mode yields {node name: fields it returned}
        for update in build_graph().stream(
            START, context=context(answering_llm()), stream_mode="updates"
        )
    ]
    assert steps == [
        "retrieve_schema",  # 3.3; with no retriever it only records "whole schema"
        "generate_sql",
        "run_sql",
        "check_result",
        "summarize",
        "remember",
    ]

    final = build_graph().invoke(START, context=context(answering_llm()))
    assert final["sql"] == "SELECT COUNT(*) AS n FROM customers LIMIT 1001"  # the validated SQL
    assert final["explanation"] == "Counts the customers."
    assert final["result"] == RESULT
    assert final["answer"] == AnswerSummary(text="There are 91.", from_llm=True)
    assert final.get("attempts", []) == []  # right first time
    assert final["warnings"] == []  # and nothing looks wrong


def test_only_validated_sql_reaches_the_executor(executor: StubExecutor) -> None:
    build_graph().invoke(START, context=context(answering_llm()))
    (query,) = executor.queries
    assert isinstance(query, ValidatedQuery)
    assert query.sql.endswith("LIMIT 1001")


def test_unsafe_sql_stops_before_any_connection(executor: StubExecutor) -> None:
    llm = FakeLLMProvider([draft("DELETE FROM customers")])
    connect = MagicMock()
    final = build_graph().invoke(START, context=context(llm, connect, max_sql_attempts=1))
    connect.assert_not_called()  # validation comes first: no connection is even opened
    assert executor.queries == []
    assert "result" not in final  # gave up (1 attempt allowed): Pipeline.ask raises
    assert final["attempts"][0].error_kind == "unsafe"
    assert len(llm.calls) == 1  # and no summary call


def test_the_connection_is_closed_after_running(executor: StubExecutor) -> None:
    connect = MagicMock()
    build_graph().invoke(START, context=context(answering_llm(), connect))
    connect.assert_called_once()
    connect.return_value.__exit__.assert_called_once()  # the `with` block closed it


def test_summary_can_be_skipped(executor: StubExecutor) -> None:
    llm = FakeLLMProvider([GOOD])
    final = build_graph().invoke(START, context=context(llm, summarize_answer=False))
    assert final["answer"] == AnswerSummary(text="n: 91", from_llm=False)
    assert len(llm.calls) == 1  # only the SQL call


def test_state_holds_only_saveable_values(executor: StubExecutor) -> None:
    # Phase 2.6 saves the state between turns. A connection can't be saved, and a reloaded
    # ValidatedQuery would carry the validator's stamp without having been validated.
    executor.replies.append(db_error())  # so the state also holds an attempt
    llm = FakeLLMProvider([GOOD, GOOD, "There are 91."])
    final = build_graph().invoke(START, context=context(llm))
    for key, value in final.items():
        assert value is None or isinstance(value, str | bool | list | BaseModel), key
        assert not isinstance(value, ValidatedQuery), key
    assert all(isinstance(a, SqlAttempt) for a in final["attempts"])


def test_diagram_shows_the_nodes_and_edges() -> None:
    mermaid = build_graph().get_graph().draw_mermaid()
    for edge in [
        "__start__ --> retrieve_schema",  # 3.3: pick the tables first
        "retrieve_schema -.-> generate_sql",
        "retrieve_schema -.-> run_sql",  # 9.2: a cache hit already has its SQL
        "generate_sql -.-> run_sql",
        "generate_sql -.-> remember",  # it refused or asked back: no SQL runs
        "run_sql -.-> check_result",  # dotted = a conditional edge (one of these is taken)
        "run_sql -.-> repair_sql",
        "run_sql -.-> summarize",
        "run_sql -.-> remember",  # every try failed
        "run_sql -.-> generate_sql",  # 9.2: the reused SQL failed today's checks
        "check_result -.-> summarize",
        "check_result -.-> repair_sql",
        "repair_sql -.-> run_sql",  # the self-correction loop
        "generate_sql -.-> repair_sql",  # 11.4: no SQL, only why: retry with the whole schema
        "repair_sql -.-> repair_sql",  # 11.4: a repair that wrote no SQL gets the wide retry
        "summarize --> remember",
        "remember --> __end__",  # every turn is written to the history (2.6)
    ]:
        assert edge in mermaid


# --- Self-correction (2.2) -------------------------------------------------------------------


def test_database_error_is_sent_back_and_fixed(executor: StubExecutor) -> None:
    executor.replies.append(db_error())
    llm = FakeLLMProvider([draft("SELECT freight AS n FROM orders"), GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))

    assert final["result"] == RESULT
    (attempt,) = final["attempts"]
    assert attempt.error_kind == "db_error"
    assert attempt.detail == ROUND_ERROR
    # The SQL recorded is the one that really ran: validated, with its LIMIT.
    assert attempt.sql == "SELECT freight AS n FROM orders LIMIT 1001"
    # Calls: generate, repair, summary. The repair prompt shows the failed SQL and the error.
    generate_call, repair_call, _summary = llm.calls
    assert "earlier queries" not in generate_call.prompt
    assert attempt.sql in repair_call.prompt
    assert f"PostgreSQL returned an error: {ROUND_ERROR}" in repair_call.prompt
    assert "Table customers" in repair_call.prompt  # the schema is still there


def test_unsafe_sql_is_sent_back_with_the_reason(executor: StubExecutor) -> None:
    llm = FakeLLMProvider([draft("DELETE FROM customers"), GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert final["result"] == RESULT
    assert executor.queries[0].sql.startswith("SELECT COUNT(*)")  # only the fixed one ran
    repair_prompt = llm.calls[1].prompt
    assert "The safety check rejected it:" in repair_prompt
    assert "DELETE FROM customers" in repair_prompt


def test_timeout_asks_for_a_simpler_query(executor: StubExecutor) -> None:
    executor.replies.append(QueryTimeoutError("The query took longer than 10 s and was stopped."))
    llm = FakeLLMProvider([GOOD, GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert final["attempts"][0].error_kind == "timeout"
    assert "Write a simpler, faster query" in llm.calls[1].prompt


def test_a_repaired_query_is_validated_again(executor: StubExecutor) -> None:
    # The repair is a new draft: it gets no free pass. Here it's unsafe, so it never runs.
    executor.replies.append(db_error())
    llm = FakeLLMProvider([GOOD, draft("DROP TABLE customers"), GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert [a.error_kind for a in final["attempts"]] == ["db_error", "unsafe"]
    assert len(executor.queries) == 2  # the first and the third; the DROP never reached it
    # The third prompt lists both failures, in order.
    third = llm.calls[2].prompt
    assert third.index("Attempt 1:") < third.index("Attempt 2:")


def test_gives_up_after_max_attempts(executor: StubExecutor) -> None:
    executor.replies.extend([db_error(), db_error(), db_error()])
    llm = FakeLLMProvider([GOOD, GOOD, GOOD])
    final = build_graph().invoke(START, context=context(llm))
    assert "result" not in final
    assert len(final["attempts"]) == 3
    assert len(llm.calls) == 3  # generate + 2 repairs, and no summary


def test_one_attempt_means_no_repair(executor: StubExecutor) -> None:
    executor.replies.append(db_error())
    llm = FakeLLMProvider([GOOD])
    final = build_graph().invoke(START, context=context(llm, max_sql_attempts=1))
    assert len(final["attempts"]) == 1
    assert len(llm.calls) == 1


@pytest.mark.parametrize(
    "error", [LLMProviderError("429 rate limited"), LLMOutputError("not the schema")]
)
def test_llm_errors_are_not_retried_by_the_loop(executor: StubExecutor, error: Exception) -> None:
    # A failing LLM isn't fixed by asking it again right away: the run ends (the eval backs off).
    executor.replies.append(db_error())
    llm = FakeLLMProvider([GOOD, error])
    with pytest.raises(type(error)):
        build_graph().invoke(START, context=context(llm))
    assert len(llm.calls) == 2


def test_database_down_is_not_retried_by_the_loop(executor: StubExecutor) -> None:
    connect = MagicMock(side_effect=DatabaseUnavailableError("Could not connect to the database."))
    llm = FakeLLMProvider([GOOD])
    with pytest.raises(DatabaseUnavailableError):
        build_graph().invoke(START, context=context(llm, connect))
    assert len(llm.calls) == 1  # no repair: different SQL won't bring the database back


# --- Sanity check (2.3) ----------------------------------------------------------------------


def test_an_empty_result_gets_one_repair(executor: StubExecutor) -> None:
    executor.replies.append(EMPTY)  # then RESULT
    llm = FakeLLMProvider([GOOD, GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert final["result"] == RESULT
    assert final["warnings"] == []  # the repaired result looks fine
    (suspicious,) = final["attempts"]
    assert suspicious.error_kind == "suspicious"
    assert "It ran, but the result looks wrong: The query ran but returned no rows" in (
        llm.calls[1].prompt
    )


def test_still_empty_after_the_repair_is_answered_with_a_warning(executor: StubExecutor) -> None:
    # "Which products were never ordered?" can truly be empty: one repair, then we answer.
    executor.replies.extend([EMPTY, EMPTY])
    llm = FakeLLMProvider([GOOD, GOOD])
    final = build_graph().invoke(START, context=context(llm))
    assert final["result"] == EMPTY
    assert [w.code for w in final["warnings"]] == ["empty"]
    # Generate + ONE repair. No second sanity repair, and no summary call: an empty result
    # gets the templated answer (Phase 1 rule).
    assert len(llm.calls) == 2


def test_duplicate_rows_get_one_repair(executor: StubExecutor) -> None:
    executor.replies.append(DOUBLED)
    llm = FakeLLMProvider([GOOD, GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert final["result"] == RESULT
    assert "a join multiplied rows" in llm.calls[1].prompt


def test_a_negative_total_is_only_a_warning(executor: StubExecutor) -> None:
    executor.replies.append(NEGATIVE)
    llm = FakeLLMProvider([GOOD, "Total sales: -5."])
    final = build_graph().invoke(START, context=context(llm))
    assert [w.code for w in final["warnings"]] == ["negative_total"]
    assert final.get("attempts", []) == []  # no repair
    assert len(llm.calls) == 2


def test_a_failed_repair_keeps_the_first_result(executor: StubExecutor) -> None:
    # Empty result → repair → the repairs fail in the database → answer the empty result.
    executor.replies.extend([EMPTY, db_error(), db_error()])
    llm = FakeLLMProvider([GOOD, GOOD, GOOD])
    final = build_graph().invoke(START, context=context(llm))
    assert final["result"] == EMPTY
    assert final["sql"] == "SELECT COUNT(*) AS n FROM customers LIMIT 1001"  # its own SQL
    assert [w.code for w in final["warnings"]] == ["empty"]
    assert [a.error_kind for a in final["attempts"]] == ["suspicious", "db_error", "db_error"]
    assert final["answer"].from_llm is False  # empty → templated answer


def test_no_sanity_repair_without_tries_left(executor: StubExecutor) -> None:
    executor.replies.append(EMPTY)
    llm = FakeLLMProvider([GOOD])
    final = build_graph().invoke(START, context=context(llm, max_sql_attempts=1))
    assert [w.code for w in final["warnings"]] == ["empty"]
    assert len(llm.calls) == 1  # no repair: the one allowed query was used


# --- Clarify or refuse (2.4) -----------------------------------------------------------------

ASKS = SqlDraft(
    sql="",
    explanation="",
    tables_used=[],
    clarification=Clarification(question="Best by what?", options=["revenue", "orders"]),
)
REFUSES = SqlDraft(sql="", explanation="", tables_used=[], refusal="I can only read data.")


@pytest.mark.parametrize("reply", [ASKS, REFUSES], ids=["clarification", "refusal"])
def test_asking_back_or_refusing_runs_no_sql(executor: StubExecutor, reply: SqlDraft) -> None:
    connect = MagicMock()
    final = build_graph().invoke(START, context=context(FakeLLMProvider([reply]), connect))
    assert final["draft"] == reply
    assert "result" not in final
    connect.assert_not_called()
    assert executor.queries == []


def test_a_refusal_wins_over_sql_in_the_same_draft(executor: StubExecutor) -> None:
    both = SqlDraft(sql="SELECT 1", explanation="", tables_used=[], refusal="No.")
    build_graph().invoke(START, context=context(FakeLLMProvider([both])))
    assert executor.queries == []


def test_a_repair_that_asks_back_ends_the_run(executor: StubExecutor) -> None:
    executor.replies.append(db_error())
    final = build_graph().invoke(START, context=context(FakeLLMProvider([GOOD, ASKS])))
    assert final["draft"] == ASKS
    assert "result" not in final  # Pipeline.ask returns the clarifying question


def test_a_repair_that_asks_back_keeps_an_earlier_result(executor: StubExecutor) -> None:
    executor.replies.append(EMPTY)  # suspicious → repair → the LLM asks back instead
    final = build_graph().invoke(START, context=context(FakeLLMProvider([GOOD, ASKS])))
    assert final["result"] == EMPTY  # answered with the result we have, and its warning
    assert [w.code for w in final["warnings"]] == ["empty"]


def test_tables_used_are_what_the_query_read_not_what_it_was_shown(
    executor: StubExecutor,
) -> None:
    query = draft("SELECT c.company_name FROM customers AS c JOIN orders AS o ON TRUE")
    final = build_graph().invoke(START, context=context(FakeLLMProvider([query, "Done."])))

    assert final["tables_used"] == ["customers", "orders"]


def test_tables_used_leave_out_a_cte_s_own_name(executor: StubExecutor) -> None:
    query = draft("WITH big AS (SELECT * FROM orders) SELECT * FROM big")
    final = build_graph().invoke(START, context=context(FakeLLMProvider([query, "Done."])))

    assert final["tables_used"] == ["orders"]


def test_tables_used_follow_the_query_that_ran_after_a_repair(executor: StubExecutor) -> None:
    executor.replies.append(db_error())
    llm = FakeLLMProvider(
        [draft("SELECT 1 FROM orders"), draft("SELECT 1 FROM customers"), "Done."]
    )
    final = build_graph().invoke(START, context=context(llm))

    assert final["tables_used"] == ["customers"]


def test_a_failed_repair_keeps_the_tables_of_the_query_it_kept(executor: StubExecutor) -> None:
    # Empty result → repair → the repairs fail in the database → the empty result is what's kept.
    executor.replies.extend([EMPTY, db_error(), db_error()])
    repair = draft("SELECT 1 FROM customers")
    llm = FakeLLMProvider([draft("SELECT 1 FROM orders"), repair, repair])
    final = build_graph().invoke(START, context=context(llm))

    assert final["tables_used"] == ["orders"]


# --- The query cost check (9.4) ---------------------------------------------------------------


def test_the_cost_limits_from_the_settings_reach_the_executor(executor: StubExecutor) -> None:
    build_graph().invoke(START, context=context(answering_llm()))
    assert executor.cost_limits == [CostLimits(warn_above=100_000, refuse_above=10_000_000)]


def test_a_too_heavy_query_is_sent_back_and_fixed(executor: StubExecutor) -> None:
    detail = "The planner estimates a cost of 9,000,000,000: probably a missing join condition."
    executor.replies.append(QueryTooHeavyError("Too much work.", detail=detail))
    llm = FakeLLMProvider([draft("SELECT 1 AS n FROM orders, customers"), GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))

    assert final["result"] == RESULT
    (attempt,) = final["attempts"]
    assert attempt.error_kind == "too_heavy"
    assert detail in llm.calls[1].prompt  # the repair sees why


def test_the_result_size_limit_from_the_settings_reaches_the_executor(
    executor: StubExecutor,
) -> None:
    build_graph().invoke(START, context=context(answering_llm()))
    assert executor.max_bytes == [5_000_000]  # MAX_RESULT_BYTES' default


def test_a_too_large_result_is_sent_back_and_fixed(executor: StubExecutor) -> None:
    detail = "The rows add up to more than 5,000,000 bytes."
    executor.replies.append(ResultTooLargeError("Too large.", detail=detail))
    llm = FakeLLMProvider([draft("SELECT * FROM orders"), GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))

    assert final["result"] == RESULT
    (attempt,) = final["attempts"]
    assert attempt.error_kind == "too_large"
    assert detail in llm.calls[1].prompt  # the repair sees why
    assert "too large to send" in llm.calls[1].prompt  # and the hint for this kind


def test_a_heavy_result_is_answered_with_a_warning_and_no_repair(executor: StubExecutor) -> None:
    executor.replies.append(RESULT.model_copy(update={"heavy": True}))
    llm = FakeLLMProvider([GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert [w.code for w in final["warnings"]] == ["heavy_query"]
    assert final.get("attempts", []) == []


# --- No SQL, only why (11.4) ----------------------------------------------------------------

NO_SQL = SqlDraft(
    sql="",
    explanation="No table in the schema records sales of products.",
    tables_used=[],
)
# The texts retrieval would have chosen: the first try's, the repair's, and the whole schema.
NARROW = "Table categories (category_id smallint PK, ...)"
NEIGHBOURS = NARROW + "\nTable products (product_id smallint PK, ...)"
WHOLE = NEIGHBOURS + "\nTable orders (order_id smallint PK, order_date date, ...)"
RETRIEVED: AgentState = START | {
    "schema_text": NARROW,
    "repair_schema_text": NEIGHBOURS,
    "wide_schema_text": WHOLE,
}


def test_no_sql_gets_one_repair_that_sees_the_whole_schema(executor: StubExecutor) -> None:
    llm = FakeLLMProvider([NO_SQL, GOOD, "91."])
    final = build_graph().invoke(RETRIEVED, context=context(llm))

    assert final["result"] == RESULT
    (attempt,) = final["attempts"]
    assert (attempt.error_kind, attempt.sql) == ("no_sql", "")
    assert attempt.detail == NO_SQL.explanation
    generate_call, repair_call, _summary = llm.calls
    assert "Table orders" not in generate_call.prompt
    assert "Table orders" in repair_call.prompt  # not only the neighbours: everything
    assert "You wrote no SQL." in repair_call.prompt
    assert NO_SQL.explanation in repair_call.prompt
    assert len(executor.queries) == 1  # the no-SQL try ran nothing


def test_a_database_error_repair_still_sees_only_the_neighbours(executor: StubExecutor) -> None:
    executor.replies.append(db_error())
    llm = FakeLLMProvider([GOOD, GOOD, "91."])
    build_graph().invoke(RETRIEVED, context=context(llm))
    repair_prompt = llm.calls[1].prompt
    assert "Table products" in repair_prompt
    assert "Table orders" not in repair_prompt


def test_no_sql_from_the_whole_schema_ends_the_run(executor: StubExecutor) -> None:
    # The second no-SQL reply came from every table: the data isn't there. No third try, even
    # with one left: Pipeline.ask answers with the explanation.
    llm = FakeLLMProvider([NO_SQL, NO_SQL])
    final = build_graph().invoke(RETRIEVED, context=context(llm))

    assert "result" not in final
    assert final["draft"].no_sql
    assert [a.error_kind for a in final["attempts"]] == ["no_sql", "no_sql"]
    assert len(llm.calls) == 2
    assert executor.queries == []
    assert final["history"][-1].kind == "refusal"
    assert final["history"][-1].reply == NO_SQL.explanation


def test_no_sql_without_tries_left_ends_the_run(executor: StubExecutor) -> None:
    llm = FakeLLMProvider([NO_SQL])
    final = build_graph().invoke(RETRIEVED, context=context(llm, max_sql_attempts=1))
    assert "result" not in final
    assert len(llm.calls) == 1


def test_a_repair_with_no_sql_gets_the_wide_retry(executor: StubExecutor) -> None:
    # A database error, then the repair (neighbours) writes no SQL: one more try, on everything.
    executor.replies.append(db_error())
    llm = FakeLLMProvider([GOOD, NO_SQL, GOOD, "91."])
    final = build_graph().invoke(RETRIEVED, context=context(llm))

    assert final["result"] == RESULT
    assert [a.error_kind for a in final["attempts"]] == ["db_error", "no_sql"]
    assert "Table orders" not in llm.calls[1].prompt
    assert "Table orders" in llm.calls[2].prompt


def test_no_sql_after_a_suspicious_result_keeps_that_result(executor: StubExecutor) -> None:
    executor.replies.append(EMPTY)  # suspicious → repair → no SQL, and no try left
    llm = FakeLLMProvider([GOOD, NO_SQL, "None."])
    final = build_graph().invoke(RETRIEVED, context=context(llm, max_sql_attempts=2))
    assert final["result"] == EMPTY
    assert [a.error_kind for a in final["attempts"]] == ["suspicious", "no_sql"]
    # The answer is the query that ran, not the empty draft, and the history keeps it as one.
    assert final["sql"] == final["attempts"][0].sql != ""
    assert final["explanation"] != final["draft"].explanation
    assert turn_from(cast(AgentState, final)).kind == "answer"


def test_without_retrieval_the_retry_sees_the_schema_it_had(executor: StubExecutor) -> None:
    llm = FakeLLMProvider([NO_SQL, GOOD, "91."])
    final = build_graph().invoke(START, context=context(llm))
    assert final["result"] == RESULT
    assert START["schema_text"] in llm.calls[1].prompt

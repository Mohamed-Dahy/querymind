""" "Why did it change?" runs (7.2): the agent gets the breakdown's instructions, a wrong shape is
repaired once, and the API turns the rows into the breakdown. Fake LLM, stub executor: no DB.
"""

from collections.abc import Generator
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from querymind.agent.events import AgentEvent, Finished
from querymind.agent.schemas import AgentReply, AskResult, SqlDraft
from querymind.api.main import create_app
from querymind.api.schemas import AskResponse, with_breakdown
from querymind.db.executor import QueryResult
from querymind.insights.change import COLUMNS, ChangeRequest
from tests.auth_helpers import signed_in
from tests.unit.test_api import RESULT
from tests.unit.test_api_stream import events_of
from tests.unit.test_conversation import TOP_CUSTOMERS, StubExecutor, executor, pipeline_with

__all__ = ["executor"]  # the fixture, used by name below

CHANGE = ChangeRequest(
    measure="total_sales", period_column="order_month", before="1998-04", after="1998-05"
)
QUESTION = "Why did total_sales change from Apr 1998 to May 1998?"
BREAKDOWN_ROWS = QueryResult(
    columns=list(COLUMNS),
    rows=[["country", "USA", 1000, 300], ["country", "Germany", 500, 300]],
    row_count=2,
    truncated=False,
    duration_ms=2,
)
BREAKDOWN_SQL = SqlDraft(
    sql="SELECT 'customer' AS dimension, company_name AS value, 1 AS before, 2 AS after "
    "FROM customers",
    explanation="Sales per customer in both months.",
    tables_used=["customers"],
)


def test_a_change_run_asks_for_the_breakdown_and_writes_no_summary(
    executor: StubExecutor,
) -> None:
    executor.replies.append(BREAKDOWN_ROWS)
    pipeline, llm = pipeline_with(BREAKDOWN_SQL)

    reply = pipeline.ask(QUESTION, conversation_id="c1", change=CHANGE)

    assert isinstance(reply, AskResult)
    assert reply.question == QUESTION  # what the user saw, not the instructions
    (call,) = llm.calls  # one LLM call: the SQL. No summary: the breakdown writes the sentence
    assert "UNION ALL" in call.prompt and "order_month = '1998-04'" in call.prompt
    assert reply.result.columns == list(COLUMNS)


def test_rows_of_another_shape_get_one_repair_that_says_what_is_wrong(
    executor: StubExecutor,
) -> None:
    executor.replies.extend([TOP_CUSTOMERS, BREAKDOWN_ROWS])
    pipeline, llm = pipeline_with(BREAKDOWN_SQL, BREAKDOWN_SQL)

    reply = pipeline.ask(QUESTION, conversation_id="c1", change=CHANGE)

    assert isinstance(reply, AskResult)
    assert len(executor.queries) == 2
    assert [a.error_kind for a in reply.failed_attempts] == ["suspicious"]
    assert "exactly the columns dimension, value, before, after" in llm.calls[1].prompt


def test_an_ordinary_question_gets_no_breakdown_instructions(executor: StubExecutor) -> None:
    pipeline, llm = pipeline_with(BREAKDOWN_SQL)

    pipeline.ask("Top customers?", conversation_id="c1", summarize_answer=False)

    assert "UNION ALL" not in llm.calls[0].prompt


def response_with(result: QueryResult) -> AskResponse:
    return AskResponse.from_result(
        RESULT.model_copy(update={"result": result}), conversation_id=uuid4()
    )


def test_with_breakdown_replaces_the_answer_with_the_breakdowns_sentence() -> None:
    response = with_breakdown(response_with(BREAKDOWN_ROWS), CHANGE)

    assert isinstance(response, AskResponse) and response.change is not None
    assert response.answer == response.change.sentence
    # 1,500 → 600: USA lost 700 of the 900.
    assert response.answer.startswith("total_sales fell by 60% (1,500 → 600)")
    assert response.answer_from_llm is False


@pytest.mark.parametrize("change", [CHANGE, None], ids=["wrong shape", "ordinary question"])
def test_with_breakdown_leaves_anything_else_as_it_was(change: ChangeRequest | None) -> None:
    plain = response_with(TOP_CUSTOMERS)

    assert with_breakdown(plain, change) == plain


class ChangePipeline:
    """Streams one reply, and notes the `change` the route handed it."""

    def __init__(self) -> None:
        self.changes: list[Any] = []

    def ask(self, question: str, **kw: Any) -> AgentReply:
        raise AssertionError("not used")

    def stream(self, question: str, **kw: Any) -> Generator[AgentEvent | Finished]:
        self.changes.append(kw.get("change"))
        yield Finished(RESULT.model_copy(update={"result": BREAKDOWN_ROWS}))


def test_the_change_route_streams_the_breakdown() -> None:
    pipeline = ChangePipeline()
    body = {
        "question": QUESTION,
        "conversation_id": str(uuid4()),
        "change": CHANGE.model_dump(),
    }
    with TestClient(signed_in(create_app(pipeline=pipeline))) as client:
        response = client.post("/ask/change/stream", json=body)

    final = events_of(response)[-1]
    assert final["type"] == "final"
    assert final["reply"]["change"]["dimensions"][0]["contributors"][0]["value"] == "USA"
    assert pipeline.changes == [CHANGE]


def test_the_change_route_needs_the_earlier_conversation() -> None:
    body = {"question": QUESTION, "change": CHANGE.model_dump()}
    with TestClient(
        signed_in(create_app(pipeline=ChangePipeline())),
        raise_server_exceptions=False,
    ) as client:
        response = client.post("/ask/change/stream", json=body)

    assert response.status_code == 422

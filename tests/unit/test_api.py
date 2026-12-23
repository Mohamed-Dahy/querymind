"""The HTTP API with a fake pipeline: routes, response shape, and clean errors. No DB, no LLM."""

import logging
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from querymind import __version__
from querymind.agent.schemas import (
    AgentReply,
    AnswerSource,
    AnswerSummary,
    AskResult,
    Clarification,
    ClarificationRequest,
    Confidence,
    LLMUsage,
    Refusal,
    SanityWarning,
)
from querymind.api.main import create_app
from querymind.api.schemas import AskResponse, SavedTurnResponse
from querymind.db.errors import DatabaseUnavailableError, QueryExecutionError, QueryTimeoutError
from querymind.db.executor import QueryResult
from querymind.llm import LLMOutputError, LLMProvider, LLMProviderError, LLMRateLimitError
from querymind.logging_setup import JsonFormatter
from querymind.safety.errors import UnsafeSqlError
from tests.auth_helpers import signed_in

HIGH = Confidence(level="high", reasons=(), points=0)
USAGE = LLMUsage(
    provider="groq",
    model="openai/gpt-oss-20b",
    own_key=False,
    llm_calls=2,
    input_tokens=1200,
    output_tokens=300,
    cost_usd=0.00018,
)
USAGE_JSON = {
    "provider": "groq",
    "model": "openai/gpt-oss-20b",
    "own_key": False,
    "llm_calls": 2,
    "input_tokens": 1200,
    "output_tokens": 300,
    "cost_usd": 0.00018,
    "route": None,  # 9.3: no routing
    "small_model": None,
}

RESULT = AskResult(
    question="How many customers are there?",
    sql="SELECT count(*) AS customer_count FROM customers LIMIT 1001",
    explanation="Counts the customers.",
    result=QueryResult(
        columns=["customer_count"], rows=[[91]], row_count=1, truncated=False, duration_ms=3
    ),
    answer=AnswerSummary(text="There are 91 customers.", from_llm=True),
    confidence=HIGH,
    usage=USAGE,
)


class FakePipeline:
    """Returns `reply` (RESULT by default), or raises `error`. Records what was asked."""

    def __init__(self, error: Exception | None = None, reply: AgentReply = RESULT) -> None:
        self.error = error
        self.reply = reply
        self.questions: list[str] = []
        self.conversation_ids: list[str | None] = []

    def ask(
        self,
        question: str,
        *,
        conversation_id: str | None = None,
        llm: LLMProvider | None = None,
        allowed_tables: frozenset[str] | None = None,
        mask_pii: bool = False,
        row_scope: tuple[str, ...] | None = None,
    ) -> AgentReply:
        self.questions.append(question)
        self.conversation_ids.append(conversation_id)
        if self.error is not None:
            raise self.error
        return self.reply


def client_for(pipeline: FakePipeline) -> TestClient:
    # raise_server_exceptions=False: behave like a real server, which answers 500 instead of
    # crashing the test when a route raises an unexpected error.
    return TestClient(signed_in(create_app(pipeline=pipeline)), raise_server_exceptions=False)


def test_ask_returns_answer_sql_and_rows() -> None:
    pipeline = FakePipeline()
    with client_for(pipeline) as client:
        response = client.post("/ask", json={"question": "  How many customers are there?  "})
    assert response.status_code == 200
    body = response.json()
    # No id sent: the API starts a conversation, and tells the pipeline and the client its id.
    assert pipeline.conversation_ids == [body.pop("conversation_id")]
    assert body == {
        "kind": "answer",
        "question": "How many customers are there?",
        "answer": "There are 91 customers.",
        "answer_from_llm": True,
        "sql": "SELECT count(*) AS customer_count FROM customers LIMIT 1001",
        "explanation": "Counts the customers.",
        "columns": ["customer_count"],
        "rows": [[91]],
        "row_count": 1,
        "truncated": False,
        "masked_columns": [],
        "row_scope": None,  # U7.2: not limited (no scope here)
        "warnings": [],
        "confidence": "high",
        "confidence_reasons": [],
        # Added for the web UI's drawer (U2.2); optional, so other clients aren't affected.
        "attempts": [],
        "schema_selection": None,
        "tables_used": [],
        "sources": [],  # which database it came from (2026-11-08)
        "search_question": None,
        "example_questions": [],
        "sql_attempts": 1,
        "duration_ms": None,
        "usage": USAGE_JSON,  # 5.8b: which model, whose key, tokens, cost
        # 7.1: the server's chart choice (one number: none, and why).
        "chart": {
            "kind": "none",
            "x": None,
            "series": [],
            "stack": None,
            "reason": "One row: the number says it all.",
        },
        "change": None,  # 7.2: only a "Why did it change?" answer has a breakdown
        "turn": None,  # 8.1: no history store in this app, so the turn wasn't saved
        "trace_url": None,  # 9.1: tracing is off (no Langfuse keys)
        "cache": None,  # 9.2: written for this question, not reused
    }
    assert pipeline.questions == ["How many customers are there?"]  # whitespace stripped


def test_warnings_are_sent_without_the_llm_hint() -> None:
    warning = SanityWarning(
        code="duplicate_rows",
        message="Some rows appear more than once.",
        detail="2 of the 4 rows are exact duplicates... use DISTINCT.",
    )
    response = AskResponse.from_result(
        RESULT.model_copy(update={"warnings": (warning,)}), conversation_id=uuid4()
    )
    assert [w.model_dump() for w in response.warnings] == [
        {"code": "duplicate_rows", "message": "Some rows appear more than once."}
    ]


def test_the_reply_says_which_database_answered() -> None:
    source = AnswerSource(database="chinook", description="Our online music store.")
    response = AskResponse.from_result(
        RESULT.model_copy(update={"sources": (source,)}), conversation_id=uuid4()
    )
    assert [s.model_dump() for s in response.sources] == [
        {"database": "chinook", "description": "Our online music store."}
    ]


def test_a_turn_saved_before_sources_existed_comes_back_with_none() -> None:
    # Saved replies are JSON written by older versions: the browser must still get a list.
    reply = AskResponse.from_result(RESULT, conversation_id=uuid4()).model_dump(mode="json")
    del reply["sources"]

    turn = SavedTurnResponse.model_validate(
        {"n": 1, "created_at": "2026-11-01T10:00:00Z", "reply": reply, "trace": []}
    )

    assert turn.model_dump(mode="json")["reply"]["sources"] == []


def test_health() -> None:
    with client_for(FakePipeline()) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"question": ""}, "question: String should have at least 1 character"),
        ({"question": "   "}, "question: String should have at least 1 character"),
        ({"question": "x" * 1001}, "question: String should have at most 1000 characters"),
        ({}, "question: Field required"),
        ({"question": 42}, "question: Input should be a valid string"),
        (
            {"question": "And in 1997?", "conversation_id": "not-an-id"},
            "conversation_id: Input should be a valid UUID, invalid character: found `n` at 0",
        ),
    ],
)
def test_invalid_requests_get_a_clean_422(body: dict[str, object], message: str) -> None:
    pipeline = FakePipeline()
    with client_for(pipeline) as client:
        response = client.post("/ask", json=body)
    assert response.status_code == 422
    assert response.json() == {"error": "invalid_request", "message": message}
    assert pipeline.questions == []  # never reached the pipeline


@pytest.mark.parametrize(
    ("error", "status", "code", "message"),
    [
        (UnsafeSqlError("Only SELECT queries are allowed."), 422, "unsafe_sql",
         "Only SELECT queries are allowed."),
        (QueryTimeoutError("The query took longer than 10 s and was stopped."), 504,
         "query_timeout", "The query took longer than 10 s and was stopped."),
        (QueryExecutionError("The database could not run the query: x", detail="x"), 502,
         "query_failed", "The database could not run the query: x"),
        (DatabaseUnavailableError("Could not connect to the database. Please try again later."),
         503, "db_unavailable", "Could not connect to the database. Please try again later."),
        (LLMProviderError("groq request failed: rate limited"), 502, "llm_unavailable",
         "The AI provider did not respond (network or outage)."),
        (LLMRateLimitError("groq rate limit: 429"), 429, "llm_rate_limited",
         "The AI provider's usage limit was reached. Please try again later."),
        (LLMOutputError("groq output did not match the schema"), 502, "llm_bad_output",
         "The AI model declined or answered in the wrong format. Try rewording it."),
    ],
)  # fmt: skip
def test_known_errors_map_to_clean_responses(
    error: Exception, status: int, code: str, message: str
) -> None:
    with client_for(FakePipeline(error)) as client:
        response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == status
    assert response.json() == {"error": code, "message": message}


def test_a_rate_limit_says_how_long_to_wait_rounded_up() -> None:
    vendor = "groq rate limit: Error code: 429 - Limit 100000, Used 99000 on model openai/gpt-oss"
    error = LLMRateLimitError(vendor, retry_after_seconds=17.2)
    with client_for(FakePipeline(error)) as client:
        response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "18"
    assert response.json() == {
        "error": "llm_rate_limited",
        "message": "The AI provider's usage limit was reached. Please try again later.",
        "retry_after_seconds": 18,
    }
    assert "groq" not in response.text and "Limit 100000" not in response.text


def test_a_rate_limit_without_a_wait_has_no_header() -> None:
    with client_for(FakePipeline(LLMRateLimitError("gemini rate limit"))) as client:
        response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 429
    assert "retry-after" not in response.headers


def test_llm_vendor_details_stay_in_the_server_log(caplog: pytest.LogCaptureFixture) -> None:
    raw = "groq request failed: Error code: 400 - {'error': {'code': 'json_validate_failed'}}"
    with caplog.at_level(logging.WARNING), client_for(FakePipeline(LLMOutputError(raw))) as client:
        response = client.post("/ask", json={"question": "anything"})
    assert response.json()["error"] == "llm_bad_output"
    assert "json_validate_failed" not in response.text
    assert any(getattr(r, "detail", None) == raw for r in caplog.records)  # kept for debugging


def test_unexpected_errors_never_leak_details(caplog: pytest.LogCaptureFixture) -> None:
    secret = "password=hunter2 at /srv/app/db.py line 42"
    with caplog.at_level(logging.ERROR), client_for(FakePipeline(KeyError(secret))) as client:
        response = client.post("/ask", json={"question": "anything"})
    assert response.status_code == 500
    assert response.json() == {
        "error": "internal_error",
        "message": "Something went wrong. Please try again.",
    }
    assert "hunter2" not in response.text
    assert "unhandled error" in caplog.text  # ...but the server log has it, for debugging


def test_an_unknown_route_has_the_same_error_shape() -> None:
    # Audit QM-18: Starlette's own 404 used to be FastAPI's {"detail": "Not Found"}.
    with client_for(FakePipeline()) as client:
        response = client.get("/no-such-route")
    assert response.status_code == 404
    assert response.json() == {"error": "not_found", "message": "There is no such API route."}


def test_a_wrong_method_has_the_same_error_shape_and_says_what_is_allowed() -> None:
    with client_for(FakePipeline()) as client:
        response = client.delete("/health")
    assert response.status_code == 405
    assert response.json() == {
        "error": "method_not_allowed",
        "message": "This route doesn't take that method.",
    }
    assert response.headers["allow"] == "GET"  # the exception's header is kept


def test_openapi_docs_describe_the_endpoints() -> None:
    with client_for(FakePipeline()) as client:
        spec = client.get("/openapi.json").json()
        docs_page = client.get("/docs")
    assert docs_page.status_code == 200
    assert {"/ask", "/ask/stream", "/health", "/conversations"} <= set(spec["paths"])
    assert set(spec["paths"]["/ask"]["post"]["responses"]) >= {"200", "422", "502", "504"}


DOCS_PATHS = ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"]


def test_with_docs_off_the_api_map_is_gone_and_the_api_still_works() -> None:
    # Audit QM-C1: what APP_ENV=prod does at startup. A public server shouldn't hand out a
    # map of every route; an unknown path's 404 is all anyone gets.
    app = signed_in(create_app(pipeline=FakePipeline(), show_docs=False))
    with TestClient(app) as client:
        replies = [client.get(path) for path in DOCS_PATHS]
        health = client.get("/health").status_code
    statuses = [reply.status_code for reply in replies]
    bodies = [reply.json() for reply in replies]

    assert statuses == [404, 404, 404, 404]
    assert {body["error"] for body in bodies} == {"not_found"}
    assert health == 200
    assert "/ask" in app.openapi()["paths"]  # export_openapi.py still builds the schema


def test_docs_are_on_by_default() -> None:
    with client_for(FakePipeline()) as client:
        statuses = [client.get(path).status_code for path in DOCS_PATHS]

    assert statuses == [200, 200, 200, 200]


def test_json_log_lines_include_extra_fields() -> None:
    record = logging.makeLogRecord(
        {"name": "querymind.audit", "levelname": "INFO", "msg": "ask", "outcome": "ok"}
    )
    line = JsonFormatter().format(record)
    assert '"message": "ask"' in line
    assert '"outcome": "ok"' in line
    assert '"logger": "querymind.audit"' in line


def test_a_clarifying_question_is_a_200_with_its_options() -> None:
    clarification = Clarification(
        question="Best by what?", options=["by total revenue", "by number of orders"]
    )
    reply = ClarificationRequest(
        question="Best customers?", clarification=clarification, usage=USAGE
    )
    with client_for(FakePipeline(reply=reply)) as client:
        response = client.post("/ask", json={"question": "Best customers?"})
    assert response.status_code == 200  # not an error: the agent is asking back
    body = response.json()
    UUID(body.pop("conversation_id"))  # every kind of reply carries the conversation
    assert body == {
        "kind": "clarification",
        "question": "Best customers?",
        "clarifying_question": "Best by what?",
        "options": ["by total revenue", "by number of orders"],
        "usage": USAGE_JSON,  # asking back cost LLM calls too
        "trace_url": None,
    }


def test_a_refusal_is_a_200_with_its_message() -> None:
    reply = Refusal(question="Delete all orders", message="I can only read data.", usage=USAGE)
    with client_for(FakePipeline(reply=reply)) as client:
        response = client.post("/ask", json={"question": "Delete all orders"})
    assert response.status_code == 200
    body = response.json()
    UUID(body.pop("conversation_id"))
    assert body == {
        "kind": "refusal",
        "question": "Delete all orders",
        "message": "I can only read data.",
        "usage": USAGE_JSON,
        "trace_url": None,
    }


def test_a_follow_up_continues_the_same_conversation() -> None:
    pipeline = FakePipeline()
    conversation = str(uuid4())
    with client_for(pipeline) as client:
        response = client.post(
            "/ask", json={"question": "Only for 1997", "conversation_id": conversation}
        )
    assert response.status_code == 200
    assert response.json()["conversation_id"] == conversation
    assert pipeline.conversation_ids == [conversation]


def test_each_new_conversation_gets_its_own_id() -> None:
    pipeline = FakePipeline()
    with client_for(pipeline) as client:
        first = client.post("/ask", json={"question": "q1"}).json()["conversation_id"]
        second = client.post("/ask", json={"question": "q2"}).json()["conversation_id"]
    assert first != second

"""A dashboard from one sentence (7.3): the plan, the tables it may see, and POST /boards/plan.

Fake LLM and stub schema: no DB, no network.
"""

from typing import Any

from fastapi.testclient import TestClient

from querymind.api.main import create_app
from querymind.insights.board import MAX_QUESTIONS, BoardPlan, outline, plan_board
from querymind.llm import LLMProvider
from querymind.llm.fake import FakeLLMProvider
from querymind.store.audit import AuditEntry
from tests.auth_helpers import signed_in
from tests.unit.test_conversation import SCHEMA, StubExecutor, executor, pipeline_with

__all__ = ["executor"]  # the fixture, used by name below

SALES = BoardPlan(
    title="Sales overview",
    questions=["Total sales per month", "Sales per category", "Top 10 customers by sales"],
)


def test_the_plan_sees_table_and_column_names_only() -> None:
    llm = FakeLLMProvider([SALES])

    plan = plan_board(llm, "  build me a sales overview ", SCHEMA)

    assert plan == SALES
    (call,) = llm.calls
    assert "customers: company_name" in call.prompt and "orders: order_date" in call.prompt
    assert call.prompt.endswith("The dashboard the user wants: build me a sales overview")


def test_a_long_plan_is_cut_and_blank_or_repeated_questions_dropped() -> None:
    questions = [f"Question {n}" for n in range(1, 9)]
    offered = BoardPlan(title="Big", questions=["Question 1", "  ", "question 1", *questions])

    plan = plan_board(FakeLLMProvider([offered]), "everything", SCHEMA)

    assert plan.questions == questions[:MAX_QUESTIONS]


def test_the_outline_lists_tables_in_order() -> None:
    assert outline(SCHEMA).splitlines() == ["customers: company_name", "orders: order_date"]


def test_the_pipeline_plans_on_the_users_own_tables_only(executor: StubExecutor) -> None:
    pipeline, llm = pipeline_with(SALES)

    pipeline.plan_board("sales overview", allowed_tables=frozenset({"orders"}))

    assert "orders: order_date" in llm.calls[0].prompt
    assert "customers" not in llm.calls[0].prompt  # 5.2: a table this role can't use


class FakePlanner:
    def __init__(self) -> None:
        self.requests: list[str] = []

    def plan_board(
        self,
        request: str,
        *,
        llm: LLMProvider | None = None,
        allowed_tables: frozenset[str] | None = None,
    ) -> BoardPlan:
        self.requests.append(request)
        return SALES


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    def record(self, entry: AuditEntry) -> None:
        self.entries.append(entry)


def client(planner: Any, audit: FakeAudit | None = None, *, logged_in: bool = True) -> TestClient:
    app = create_app(pipeline=planner, audit=audit)  # type: ignore[arg-type]
    return TestClient(signed_in(app) if logged_in else app, raise_server_exceptions=False)


def test_post_boards_plan_returns_the_plan_and_audits_it() -> None:
    planner, audit = FakePlanner(), FakeAudit()
    with client(planner, audit) as api:
        response = api.post("/boards/plan", json={"request": "Build me a sales overview"})

    assert response.status_code == 200
    assert response.json() == {"title": "Sales overview", "questions": SALES.questions}
    (line,) = audit.entries
    assert (line.action, line.outcome, line.question) == (
        "ask",
        "board_plan",
        "Build me a sales overview",
    )
    assert line.detail is not None and line.detail.startswith("Sales overview: Total sales")


def test_boards_need_a_login_and_a_request() -> None:
    with client(FakePlanner(), logged_in=False) as api:
        assert api.post("/boards/plan", json={"request": "sales"}).status_code == 401
    with client(FakePlanner()) as api:
        assert api.post("/boards/plan", json={"request": ""}).status_code == 422

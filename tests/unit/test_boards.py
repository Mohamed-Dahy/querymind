"""A dashboard from one sentence (7.3): the plan, the tables it may see, and POST /boards/plan.

Fake LLM and stub schema: no DB, no network.
"""

from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from querymind.api.main import create_app
from querymind.api.ratelimit import RateLimits
from querymind.config import Settings
from querymind.insights.board import MAX_QUESTIONS, BoardPlan, outline, plan_board
from querymind.llm import LLMProvider
from querymind.llm.fake import FakeLLMProvider
from querymind.llm.workspace import WorkspaceLLMs
from querymind.store.audit import AuditEntry
from tests.auth_helpers import TEST_USER, signed_in
from tests.unit.test_conversation import SCHEMA, StubExecutor, executor, pipeline_with
from tests.unit.test_llm_keys import GROQ_KEY, MemoryKeys, build, one_question_for_everyone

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


# --- Boards on the demo key (11.2): off on the live demo, where the free quota can't run one ---


def board_app(keys: MemoryKeys, limits: RateLimits | None = None) -> TestClient:
    app = create_app(
        pipeline=FakePlanner(),  # type: ignore[arg-type]
        llm_keys=keys,  # type: ignore[arg-type]
        workspace_llms=WorkspaceLLMs(keys, keys, build=build),  # type: ignore[arg-type]
        limits=limits,
        boards_on_demo_key=False,
    )
    return TestClient(signed_in(app), raise_server_exceptions=False)


def test_a_board_on_the_demo_key_needs_an_own_key_and_uses_up_no_limit() -> None:
    limits = one_question_for_everyone()
    with board_app(MemoryKeys(), limits) as api:
        response = api.post("/boards/plan", json={"request": "Build me a sales overview"})

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "board_needs_own_key" and "Settings → Key" in body["message"]
    # Refused before the limits: the one question for everyone is still there.
    limits.check_question(TEST_USER.user_id, demo_key=True)


def test_a_workspace_with_its_own_key_still_builds_boards() -> None:
    keys = MemoryKeys()
    keys.save(TEST_USER.workspace_id, "groq", "openai/gpt-oss-120b", SecretStr(GROQ_KEY))
    with board_app(keys) as api:
        response = api.post("/boards/plan", json={"request": "Build me a sales overview"})

    assert response.status_code == 200 and response.json()["title"] == "Sales overview"


def test_boards_run_on_the_demo_key_by_default() -> None:
    # BOARDS_ON_DEMO_KEY defaults to on (dev, evals); only the live demo turns it off.
    assert Settings.model_fields["boards_on_demo_key"].default is True
    with client(FakePlanner()) as api:
        assert api.post("/boards/plan", json={"request": "sales"}).status_code == 200

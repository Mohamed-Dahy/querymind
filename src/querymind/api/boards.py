"""A dashboard from one sentence (7.3): POST /boards/plan.

    POST /boards/plan {request: "build me a sales overview", connection_id?}
      -> {title: "Sales overview", questions: ["Total sales per month", ...]}   (2 to 6)

Only the plan: one LLM call that sees the names of the tables this user may use (5.2). The web
then asks each question like any other (POST /ask/stream), so every chart on the board went
through the validator, the limits, row scope and masking, and has its own audit line. Planning
counts as a question for the rate limits (5.6) and is audited too: an "ask" line with the outcome
"board_plan" and the plan in its detail (no new audit action, so no database change).
With BOARDS_ON_DEMO_KEY off (the live demo, 11.2), only a workspace with its own LLM key may plan
one.
"""

import time
from typing import Annotated, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from querymind.agent.registry import PipelineRegistry
from querymind.api import audit_trail
from querymind.api.deps import (
    CurrentUser,
    TableAccess,
    allowed_tables,
    get_audit,
    get_pipelines,
    get_workspace_llms,
    limit_questions,
    require_board_key,
)
from querymind.api.routes import _own_database, _workspace_llm
from querymind.api.schemas import ErrorResponse
from querymind.insights.board import MAX_QUESTIONS, BoardPlan
from querymind.llm import LLMProvider
from querymind.llm.workspace import WorkspaceLLMs
from querymind.store.audit import AuditEntry, AuditStore

router = APIRouter(prefix="/boards", tags=["questions"])


class PlansBoards(Protocol):
    """What this route needs from a pipeline (agent/pipeline.py has it)."""

    def plan_board(
        self,
        request: str,
        *,
        llm: LLMProvider | None = None,
        allowed_tables: frozenset[str] | None = None,
    ) -> BoardPlan: ...


def get_board_planner(request: Request) -> PlansBoards:
    """The demo database's pipeline, created at startup (main.py)."""
    planner: PlansBoards = request.app.state.pipeline
    return planner


class BoardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request: str = Field(
        min_length=1,
        max_length=300,
        description="The dashboard you want, in one sentence",
        examples=["Build me a sales overview"],
    )
    connection_id: UUID | None = Field(
        default=None, description="One of the workspace's own databases; leave out for the demo"
    )


class BoardPlanResponse(BaseModel):
    title: str
    questions: list[str] = Field(
        description=f"Ask each one (POST /ask/stream) for one chart; at most {MAX_QUESTIONS}"
    )


@router.post(
    "/plan",
    response_model=BoardPlanResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Not logged in"},
        403: {"model": ErrorResponse, "description": "No table of this database is yours to use"},
        409: {
            "model": ErrorResponse,
            "description": "Your own database, or a board where the demo key can't run one (11.2), "
            "needs your own LLM key",
        },
        422: {"model": ErrorResponse, "description": "An empty or too long request"},
        429: {"model": ErrorResponse, "description": "Too many questions: wait Retry-After"},
        502: {"model": ErrorResponse, "description": "The LLM failed"},
    },
    # In this order: a board refused for want of a key uses up none of the limits.
    dependencies=[Depends(require_board_key), Depends(limit_questions)],
)
def plan_board(
    body: BoardRequest,
    user: CurrentUser,
    planner: Annotated[PlansBoards, Depends(get_board_planner)],
    audit: Annotated[AuditStore | None, Depends(get_audit)],
    llms: Annotated[WorkspaceLLMs | None, Depends(get_workspace_llms)],
    pipelines: Annotated[PipelineRegistry | None, Depends(get_pipelines)],
    access: TableAccess,
) -> BoardPlanResponse:
    """Plan a dashboard: its title and the questions to ask, one chart each."""
    started = time.perf_counter()
    database = body.connection_id
    try:
        llm = _workspace_llm(llms, user)  # 5.8: the workspace's own key, or None (the demo's)
        chosen: PlansBoards = (
            planner if database is None else _own_database(pipelines, user, database, llm)
        )
        plan = chosen.plan_board(
            body.request, llm=llm, allowed_tables=allowed_tables(access, user, database)
        )
    except Exception as exc:
        line = audit_trail.for_error(
            exc,
            action="ask",
            user=user,
            question=body.request,
            started=started,
            connection_id=database,
        )
        audit_trail.write(audit, line)
        raise
    audit_trail.write(
        audit,
        AuditEntry(
            action="ask",
            outcome="board_plan",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            connection_id=database,
            question=body.request,
            detail=f"{plan.title}: " + " | ".join(plan.questions),
            duration_ms=audit_trail.elapsed_ms(started),
        ),
    )
    return BoardPlanResponse(title=plan.title, questions=plan.questions)

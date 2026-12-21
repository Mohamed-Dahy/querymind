"""The HTTP endpoints: POST /ask, POST /ask/stream, POST /ask/change/stream and GET /health."""

import logging
import time
from collections.abc import Generator, Sequence
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends
from fastapi.sse import EventSourceResponse

from querymind import __version__
from querymind.agent.events import AgentEvent, Finished, SqlEvent
from querymind.agent.pipeline import LearnedExamples, Pipeline
from querymind.agent.registry import OwnKeyRequiredError, PipelineRegistry
from querymind.agent.schemas import LearnedExample
from querymind.api import audit_trail
from querymind.api.deps import (
    AnswersQuestions,
    CurrentUser,
    RowScopes,
    StreamsAnswers,
    TableAccess,
    allowed_tables,
    get_audit,
    get_feedback_store,
    get_pipeline,
    get_pipelines,
    get_store,
    get_streaming_pipeline,
    get_tracer,
    get_workspace_llms,
    limit_questions,
    masks_pii,
    owner_of,
    row_scope_of,
)
from querymind.api.errors import error_response
from querymind.api.schemas import (
    AskReply,
    AskRequest,
    AskResponse,
    ChangeAskRequest,
    ClarificationResponse,
    ErrorEvent,
    ErrorResponse,
    FinalEvent,
    HealthResponse,
    RefusalResponse,
    StreamEvent,
    reply_from,
    with_breakdown,
)
from querymind.auth.tokens import AuthUser
from querymind.insights.change import ChangeRequest
from querymind.llm import LLMProvider
from querymind.llm.tracing import RunTrace, Tracer
from querymind.llm.workspace import WorkspaceLLMs
from querymind.store.audit import AuditEntry, AuditStore
from querymind.store.conversations import ConversationStore, Owner
from querymind.store.errors import ConversationOtherDatabaseError, StoreError, StoreUnavailableError
from querymind.store.feedback import FeedbackStore

logger = logging.getLogger(__name__)

router = APIRouter()

type OpenRuns = list[Generator[AgentEvent | Finished]]


def close_runs_when_the_response_ends() -> Generator[OpenRuns]:
    """Closes the route's pipeline run when the response ends, however it ended.

    A client going away only cancels the response: FastAPI doesn't close a sync generator, so the
    run would wait, half-read, holding its conversation's lock, until Python collects it (165 s
    in a real test). FastAPI runs this dependency's clean-up as soon as the response has ended, and
    after the step working now, so the run isn't still executing.
    """
    runs: OpenRuns = []
    yield runs
    for run in runs:
        run.close()


def _database_for(
    store: ConversationStore | None, request: AskRequest, owner: Owner
) -> UUID | None:
    """Which database the question runs on (None = the demo), checking the conversation first.

    A follow-up only continues your own conversation (someone else's id is a 404, before the agent
    loads any of its turns), and stays on its conversation's database (5.11): asking it about
    another one is a 409. A new conversation runs where the request says.
    """
    if store is not None and request.conversation_id is not None:
        exists, database = store.database_of(request.conversation_id, owner=owner)
        if exists:
            if request.connection_id is not None and request.connection_id != database:
                raise ConversationOtherDatabaseError(
                    "This conversation is about another database. Start a new conversation to ask "
                    "this one."
                )
            return database
    return request.connection_id


def _own_database(
    pipelines: PipelineRegistry | None, user: AuthUser, database: UUID, llm: LLMProvider | None
) -> Pipeline:
    """The pipeline of one of the workspace's own databases. Only with the workspace's own key.

    Raises:
        OwnKeyRequiredError: no LLM key saved (409).
        ConnectionNotFoundError: not this workspace's database (404).
    """
    if llm is None:
        raise OwnKeyRequiredError(
            "Questions on your own database run on your own LLM key: an admin can save one in "
            "Settings."
        )
    if pipelines is None:
        raise StoreUnavailableError("Saved databases aren't available on this server.")
    return pipelines.for_database(user.workspace_id, database)


def _workspace_llm(llms: WorkspaceLLMs | None, user: AuthUser) -> LLMProvider | None:
    """The LLM for this user's question: their workspace's own key (5.8), or None for the demo
    key in .env. Called inside the route's `try`, so a key that can't be read still gets the
    question's audit line (§8.7), like every other failure."""
    return llms.provider_for(user.workspace_id) if llms is not None else None


def _save(
    store: ConversationStore | None,
    conversation_id: UUID,
    owner: Owner,
    reply: AskResponse | ClarificationResponse | RefusalResponse,
    trace: Sequence[AgentEvent] = (),
    database: UUID | None = None,
) -> int | None:
    """Save a finished turn; its number, or None when it wasn't saved. A failure is logged and
    goes no further: the answer is already paid for, so it must still reach the user, even though
    a reload won't find it."""
    if store is None:
        return None
    try:
        return store.save_turn(
            conversation_id,
            owner=owner,
            question=reply.question,
            kind=reply.kind,
            sql=reply.sql if isinstance(reply, AskResponse) else None,
            reply=reply.model_dump(mode="json"),
            trace=[event.model_dump(mode="json") for event in trace],
            connection_id=database,
        )
    except StoreError:
        logger.warning("turn not saved", extra={"conversation_id": str(conversation_id)})
        return None


def _numbered(
    reply: AskResponse | ClarificationResponse | RefusalResponse, turn: int | None
) -> AskResponse | ClarificationResponse | RefusalResponse:
    """An answer with its saved turn number (8.1: what a watch is made from). The saved copy
    doesn't carry it: a saved turn has its own `n`."""
    if isinstance(reply, AskResponse) and turn is not None:
        return reply.model_copy(update={"turn": turn})
    return reply


def _start_trace(
    tracer: Tracer,
    question: str,
    user: AuthUser,
    conversation_id: UUID,
    database: UUID | None,
    llm: LLMProvider | None,
) -> RunTrace | None:
    """This question's trace (9.1), or None when tracing is off. A run on the workspace's own key
    or own database is private: Langfuse gets its numbers, never its text (llm/tracing.py)."""
    return tracer.start(
        question=question,
        user_id=str(user.user_id),
        workspace_id=str(user.workspace_id),
        conversation_id=str(conversation_id),
        database="demo" if database is None else str(database),
        private=llm is not None or database is not None,
    )


def _optional(**arguments: object) -> dict[str, object]:
    """The run's optional arguments that are set (9.1 `trace`, 9.5 `learned_examples`): as with
    `change`, only the real Pipeline takes them, and they're None wherever a test's fake
    pipeline answers (no tracer, no feedback store)."""
    return {name: value for name, value in arguments.items() if value is not None}


def _learned(
    feedback: FeedbackStore | None, user: AuthUser, database: UUID | None
) -> LearnedExamples | None:
    """9.5: (question, how many) → this workspace's learned examples for this database. Bound
    here: the pipeline is shared by every workspace, the asker's workspace is known only here."""
    if feedback is None:
        return None

    def find(question: str, limit: int) -> list[LearnedExample]:
        return feedback.examples_for(user.workspace_id, database, question, limit=limit)

    return find


def _with_trace(
    reply: AskResponse | ClarificationResponse | RefusalResponse, trace: RunTrace | None
) -> AskResponse | ClarificationResponse | RefusalResponse:
    """End the trace with how the question ended, and link the reply to it. After saving: the
    saved copy has no link (only the Langfuse project's members can open one anyway)."""
    if trace is None:
        return reply
    if isinstance(reply, AskResponse):
        trace.end(outcome=reply.kind, answer=reply.answer, sql=reply.sql)
    elif isinstance(reply, ClarificationResponse):
        trace.end(outcome=reply.kind, answer=reply.clarifying_question)
    else:
        trace.end(outcome=reply.kind, answer=reply.message)
    return reply.model_copy(update={"trace_url": trace.url})


def _end_trace_on_error(trace: RunTrace | None, exc: Exception) -> None:
    if trace is not None:
        trace.end(outcome=error_response(exc)[1].error)


# Documented in OpenAPI so API users know every error shape in advance (handlers in main.py).
_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Not logged in"},
    404: {"model": ErrorResponse, "description": "The conversation isn't yours, or doesn't exist"},
    422: {"model": ErrorResponse, "description": "Invalid question, or unsafe generated SQL"},
    429: {"model": ErrorResponse, "description": "Too many questions, or the LLM's usage limit"},
    502: {"model": ErrorResponse, "description": "The LLM or the database failed"},
    503: {"model": ErrorResponse, "description": "The database is not reachable"},
    504: {"model": ErrorResponse, "description": "The query took too long"},
}


@router.post(
    "/ask",
    response_model=AskReply,
    responses=_ERRORS,
    tags=["questions"],
    dependencies=[Depends(limit_questions)],  # 5.6: 429 when over a limit
)
def ask(
    request: AskRequest,
    user: CurrentUser,
    pipeline: Annotated[AnswersQuestions, Depends(get_pipeline)],
    store: Annotated[ConversationStore | None, Depends(get_store)],
    audit: Annotated[AuditStore | None, Depends(get_audit)],
    llms: Annotated[WorkspaceLLMs | None, Depends(get_workspace_llms)],
    pipelines: Annotated[PipelineRegistry | None, Depends(get_pipelines)],
    access: TableAccess,
    scopes: RowScopes,
    tracer: Annotated[Tracer, Depends(get_tracer)],
    feedback: Annotated[FeedbackStore | None, Depends(get_feedback_store)],
) -> AskResponse | ClarificationResponse | RefusalResponse:
    """Answer a question about the data: the answer, the SQL that ran, and the rows.

    Or, with `kind` = "clarification", a question back with options (the question was
    ambiguous), or with `kind` = "refusal", why QueryMind won't do it (e.g. change data).

    Every reply has a `conversation_id`: send it with the next question to follow up on this
    one ("now only for 1997"). Without one, a new conversation starts.
    """
    # A plain `def` (not `async def`): the pipeline blocks on the database and the LLM, so
    # FastAPI runs it in a worker thread and the server stays free for other requests.
    started = time.perf_counter()
    owner = owner_of(user)
    conversation_id = request.conversation_id or uuid4()
    database = request.connection_id
    trace: RunTrace | None = None
    try:
        database = _database_for(store, request, owner)  # 5.11: None = the demo
        llm = _workspace_llm(llms, user)  # 5.8: the workspace's own key, or None (demo)
        chosen: AnswersQuestions = (
            pipeline if database is None else _own_database(pipelines, user, database, llm)
        )
        trace = _start_trace(tracer, request.question, user, conversation_id, database, llm)
        reply = chosen.ask(
            request.question,
            conversation_id=str(conversation_id),
            llm=llm,
            allowed_tables=allowed_tables(access, user, database),  # 5.2
            mask_pii=masks_pii(user),  # 5.4
            row_scope=row_scope_of(scopes, user),  # 5.3
            **_optional(trace=trace, learned_examples=_learned(feedback, user, database)),
        )
    except Exception as exc:
        _end_trace_on_error(trace, exc)
        # Every question gets its audit line (5.5), however it ended. Then the usual error reply.
        line = audit_trail.for_error(
            exc,
            action="ask",
            user=user,
            question=request.question,
            started=started,
            conversation_id=conversation_id,
            connection_id=database,
            trace_id=trace.trace_id if trace else None,
        )
        audit_trail.write(audit, line)
        raise
    response = reply_from(reply, conversation_id=conversation_id)
    turn = _save(store, conversation_id, owner, response, database=database)
    response = _with_trace(_numbered(response, turn), trace)
    line = audit_trail.for_reply(
        response,
        user=user,
        conversation_id=conversation_id,
        started=started,
        connection_id=database,
        trace_id=trace.trace_id if trace else None,
    )
    audit_trail.write(audit, line)
    return response


@router.post(
    "/ask/stream",
    response_class=EventSourceResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Not logged in"},
        422: {"model": ErrorResponse, "description": "Invalid question"},
        429: {
            "model": ErrorResponse,
            "description": "Too many questions: wait Retry-After seconds",
        },
    },
    tags=["questions"],
    # Checked before the stream starts, so an over-limit answer is a plain HTTP 429, not an event.
    dependencies=[Depends(limit_questions)],
)
def ask_stream(
    request: AskRequest,
    user: CurrentUser,
    pipeline: Annotated[StreamsAnswers, Depends(get_streaming_pipeline)],
    runs: Annotated[OpenRuns, Depends(close_runs_when_the_response_ends)],
    store: Annotated[ConversationStore | None, Depends(get_store)],
    audit: Annotated[AuditStore | None, Depends(get_audit)],
    llms: Annotated[WorkspaceLLMs | None, Depends(get_workspace_llms)],
    pipelines: Annotated[PipelineRegistry | None, Depends(get_pipelines)],
    access: TableAccess,
    scopes: RowScopes,
    tracer: Annotated[Tracer, Depends(get_tracer)],
    feedback: Annotated[FeedbackStore | None, Depends(get_feedback_store)],
) -> Generator[StreamEvent]:
    """The same as `POST /ask`, reporting each step as it happens (Server-Sent Events).

    Each event is one JSON object with a `type`. The last is `final` (the `POST /ask` reply) or
    `error` (its error body): the status is already sent, so a failed run still answers 200.

    Closing the connection stops the run after the step working now, and nothing is saved (the
    audit log says `cancelled`).
    """
    # A plain `def`, as in `ask` above: FastAPI runs each step of this generator in a worker thread.
    yield from _stream_answer(
        request,
        user,
        pipeline,
        runs,
        store,
        audit,
        llms,
        pipelines,
        access,
        scopes,
        change=None,
        tracer=tracer,
        feedback=feedback,
    )


@router.post(
    "/ask/change/stream",
    response_class=EventSourceResponse,
    responses={
        401: {"model": ErrorResponse, "description": "Not logged in"},
        422: {"model": ErrorResponse, "description": "Invalid question or periods"},
        429: {
            "model": ErrorResponse,
            "description": "Too many questions: wait Retry-After seconds",
        },
    },
    tags=["questions"],
    dependencies=[Depends(limit_questions)],  # a question like any other (5.6)
)
def ask_change_stream(
    request: ChangeAskRequest,
    user: CurrentUser,
    pipeline: Annotated[StreamsAnswers, Depends(get_streaming_pipeline)],
    runs: Annotated[OpenRuns, Depends(close_runs_when_the_response_ends)],
    store: Annotated[ConversationStore | None, Depends(get_store)],
    audit: Annotated[AuditStore | None, Depends(get_audit)],
    llms: Annotated[WorkspaceLLMs | None, Depends(get_workspace_llms)],
    pipelines: Annotated[PipelineRegistry | None, Depends(get_pipelines)],
    access: TableAccess,
    scopes: RowScopes,
    tracer: Annotated[Tracer, Depends(get_tracer)],
    feedback: Annotated[FeedbackStore | None, Depends(get_feedback_store)],
) -> Generator[StreamEvent]:
    """ "Why did it change?" (7.2): a follow-up that splits an earlier answer's change between two
    periods by 2-3 dimensions, streamed like `POST /ask/stream`.

    Send the earlier answer's `conversation_id`, its measure and time column, and the two
    periods. The `final` reply's `change` holds the breakdown (each dimension's biggest movers,
    the best one first) and `answer` is its sentence. The SQL is validated and limited like any
    question's. If the agent's rows can't be broken down, the reply is a plain answer with a
    warning and `change` null.
    """
    yield from _stream_answer(
        request,
        user,
        pipeline,
        runs,
        store,
        audit,
        llms,
        pipelines,
        access,
        scopes,
        change=request.change,
        tracer=tracer,
        feedback=feedback,
    )


def _stream_answer(
    request: AskRequest,
    user: AuthUser,
    pipeline: StreamsAnswers,
    runs: OpenRuns,
    store: ConversationStore | None,
    audit: AuditStore | None,
    llms: WorkspaceLLMs | None,
    pipelines: PipelineRegistry | None,
    access: TableAccess,
    scopes: RowScopes,
    *,
    change: ChangeRequest | None,
    tracer: Tracer,
    feedback: FeedbackStore | None = None,
) -> Generator[StreamEvent]:
    """The body of both streaming routes: run, save, audit, reply; errors as an error event."""
    started = time.perf_counter()
    owner = owner_of(user)
    conversation_id = request.conversation_id or uuid4()
    written = False  # the audit line, once per question (5.5)
    steps: list[AgentEvent] = []  # the events sent so far (a stop's audit line reads its SQL)
    database = request.connection_id
    trace: RunTrace | None = None
    try:
        # A 404, a 409 (other database, no own key) or an unreadable key arrive as the error event.
        database = _database_for(store, request, owner)
        llm = _workspace_llm(llms, user)
        chosen: StreamsAnswers = (
            pipeline if database is None else _own_database(pipelines, user, database, llm)
        )
        # 7.2: only a "Why did it change?" run passes `change` (only the real Pipeline takes it;
        # an ordinary question's call is the same as before 7.2).
        extra: dict[str, Any] = {"change": change} if change is not None else {}
        trace = _start_trace(tracer, request.question, user, conversation_id, database, llm)
        extra |= _optional(trace=trace, learned_examples=_learned(feedback, user, database))
        run = chosen.stream(
            request.question,
            conversation_id=str(conversation_id),
            llm=llm,
            allowed_tables=allowed_tables(access, user, database),  # 5.2
            mask_pii=masks_pii(user),  # 5.4
            row_scope=row_scope_of(scopes, user),  # 5.3
            **extra,
        )
        runs.append(run)
        for event in run:
            if isinstance(event, Finished):
                response = with_breakdown(
                    reply_from(event.reply, conversation_id=conversation_id), change
                )
                # Saved before the answer goes out, so a reload right after it finds the turn.
                turn = _save(store, conversation_id, owner, response, steps, database=database)
                response = _with_trace(_numbered(response, turn), trace)
                line = audit_trail.for_reply(
                    response,
                    user=user,
                    conversation_id=conversation_id,
                    started=started,
                    connection_id=database,
                    trace_id=trace.trace_id if trace else None,
                )
                audit_trail.write(audit, line)
                written = True
                yield FinalEvent(reply=response)
            else:
                steps.append(event)
                yield event
    except Exception as exc:
        _end_trace_on_error(trace, exc)
        line = audit_trail.for_error(
            exc,
            action="ask",
            user=user,
            question=request.question,
            started=started,
            conversation_id=conversation_id,
            connection_id=database,
            trace_id=trace.trace_id if trace else None,
        )
        audit_trail.write(audit, line)
        written = True
        _, body = error_response(exc)
        yield ErrorEvent(error=body)
    finally:
        # The client went away mid-run (Stop, a closed tab): the generator is closed here.
        # The SQL the stream had shown so far goes on the line too (QM-15): it may have run.
        if not written:
            if trace is not None:
                trace.end(outcome="cancelled")
            audit_trail.write(
                audit,
                AuditEntry(
                    action="ask",
                    outcome="cancelled",
                    user_id=user.user_id,
                    workspace_id=user.workspace_id,
                    email=user.email,
                    conversation_id=conversation_id,
                    connection_id=database,
                    question=request.question,
                    sql=_last_drafted_sql(steps),
                    duration_ms=audit_trail.elapsed_ms(started),
                    trace_id=trace.trace_id if trace else None,
                ),
            )


def _last_drafted_sql(steps: list[AgentEvent]) -> str | None:
    """The newest SQL the stream sent (a `sql` event per attempt), or None before the first."""
    return next((event.sql for event in reversed(steps) if isinstance(event, SqlEvent)), None)


@router.get("/health", response_model=HealthResponse, tags=["ops"])
async def health() -> HealthResponse:
    """Liveness check: the server is up. It doesn't touch the DB or LLM (see DEV_GUIDE).

    `async def` (audit QM-13): it runs on the event loop, not in a worker thread, so it still
    answers when slow requests hold every thread (the container healthcheck must not fail then).
    """
    return HealthResponse(status="ok", version=__version__)

"""Request and response bodies of the HTTP API (they also define the OpenAPI docs at /docs)."""

import unicodedata
from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from querymind.agent.events import (
    AttemptFailedEvent,
    CheckedEvent,
    ExamplesEvent,
    RewriteEvent,
    SchemaEvent,
    SqlEvent,
    StepEvent,
    ValidatedEvent,
)
from querymind.agent.schemas import (
    AgentReply,
    AnswerSource,
    AskResult,
    ClarificationRequest,
    ConfidenceLevel,
    LLMUsage,
    ShownSchema,
)
from querymind.api.ratelimit import LimitName
from querymind.db.executor import QueryResult
from querymind.insights.change import ChangeBreakdown, ChangeRequest, explain_change, shape_problem
from querymind.insights.charts import ChartSpec, pick_chart
from querymind.scheduler.schedule import Schedule
from querymind.store.conversations import ConversationSummary, SavedQuestion, TableQuestion
from querymind.store.watches import InboxItem, Watch, WatchKind


class AskRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    question: str = Field(
        min_length=1,
        max_length=1000,
        description="A question about the data, in plain language",
        examples=["Which 5 products are the most expensive?"],
    )
    conversation_id: UUID | None = Field(
        default=None,
        description="Continue this conversation (from an earlier reply), so follow-ups like "
        '"now only for 1997" work. Leave it out to start a new one.',
    )
    connection_id: UUID | None = Field(
        default=None,
        description="Ask one of the workspace's own databases (GET /connections). Leave it out for "
        "the demo database. A follow-up stays on its conversation's database.",
    )


class ChangeAskRequest(AskRequest):
    """ "Why did it change?" (7.2): a follow-up on an earlier answer, with what to explain."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    conversation_id: UUID = Field(
        description="The conversation of the earlier answer: its SQL defines the measure"
    )
    change: ChangeRequest


class ResultWarning(BaseModel):
    """A sign that the result may be wrong although the query ran (see agent/sanity.py)."""

    code: str = Field(examples=["duplicate_rows"])
    message: str = Field(
        examples=["Some rows appear more than once, which can mean a join counted things twice."]
    )


class FailedAttempt(BaseModel):
    """A SQL try that failed or looked wrong before the answer. No hint written for the LLM."""

    sql: str
    # too_heavy: 9.4; too_large: audit QM-01
    kind: Literal["unsafe", "db_error", "timeout", "suspicious", "too_heavy", "too_large"]
    message: str


class CacheInfo(BaseModel):
    """9.2: this answer's SQL was reused from an earlier question (no LLM call)."""

    similarity: float = Field(description="1 = the same question; less = a close paraphrase")
    saved_usd: float | None = Field(
        description="What answering it the first time cost: what this answer saved (list price)"
    )


class AskResponse(BaseModel):
    """The answer, plus everything needed to check it: the SQL that ran and its rows."""

    kind: Literal["answer"] = "answer"
    question: str
    conversation_id: UUID = Field(description="Send it with the next question to follow up")
    answer: str = Field(description="Plain-language answer")
    answer_from_llm: bool = Field(
        description="False if the LLM's answer was replaced by a safe templated one"
    )
    sql: str = Field(description="The validated SQL that actually ran")
    explanation: str = Field(description="What the SQL does, in plain words")
    columns: list[str]
    rows: list[list[JsonValue]]
    row_count: int
    truncated: bool = Field(description="True if more rows existed than the row limit")
    masked_columns: list[int] = Field(
        default=[],
        description="Positions in `columns` holding personal data, masked for you (shown as ***)",
    )
    row_scope: list[str] | None = Field(
        default=None,
        description="The row tags these rows were limited to (your row scope, where the database's "
        "row security applied); null = not limited",
    )
    warnings: list[ResultWarning] = Field(
        default=[], description="Signs the result may be wrong (empty, duplicated rows...)"
    )
    confidence: ConfidenceLevel = Field(description="How sure QueryMind is: high, medium or low")
    confidence_reasons: list[str] = Field(
        description="Why it isn't high (empty when it is)",
        examples=[["It needed 1 repair to get this result."]],
    )
    # How it got here: what the "Show your work" drawer shows (UI U2).
    attempts: list[FailedAttempt] = Field(default=[], description="The tries before this answer")
    schema_selection: ShownSchema | None = Field(
        default=None, description="Which tables the LLM was shown"
    )
    tables_used: list[str] = Field(
        default=[], description="The tables the SQL that ran really read"
    )
    sources: list[AnswerSource] = Field(
        default=[],
        description="The databases the answer came from: those whose tables the SQL read",
    )
    search_question: str | None = Field(
        default=None, description="A follow-up as the standalone question that was searched"
    )
    example_questions: list[str] = Field(
        default=[], description="The solved example questions shown to the LLM"
    )
    sql_attempts: int | None = Field(default=None, description="SQL queries tried, this one too")
    duration_ms: int | None = Field(default=None, description="How long the whole run took")
    usage: LLMUsage | None = Field(
        default=None, description="Which model answered, on whose key, its tokens and cost"
    )
    chart: ChartSpec | None = Field(
        default=None,
        description="The chart that fits these rows, as column positions (7.1); kind 'none' says "
        "why there is none. Null on answers saved before 7.1",
    )
    change: ChangeBreakdown | None = Field(
        default=None,
        description='"Why did it change?" (7.2, POST /ask/change/stream): the breakdown, its '
        "sentence is `answer`. Null on every other answer",
    )
    turn: int | None = Field(
        default=None,
        description="This answer's turn number in its conversation, from 1: what a re-run or a "
        "watch (POST /watches) names. Null when history is off (the turn wasn't saved)",
    )
    cache: CacheInfo | None = Field(
        default=None,
        description="9.2: set when the SQL came from the answer cache: it was checked and run "
        "again now, as you, and the answer is the template's. Null: written for this question",
    )
    trace_url: str | None = Field(
        default=None,
        description="This question's trace in Langfuse (9.1): only its project's members can open "
        "it. Null when tracing is off",
    )

    @classmethod
    def from_result(cls, result: AskResult, *, conversation_id: UUID) -> "AskResponse":
        return cls(
            question=result.question,
            conversation_id=conversation_id,
            answer=result.answer.text,
            answer_from_llm=result.answer.from_llm,
            sql=result.sql,
            explanation=result.explanation,
            columns=result.result.columns,
            rows=result.result.rows,
            row_count=result.result.row_count,
            truncated=result.result.truncated,
            masked_columns=result.result.masked_columns,
            row_scope=result.result.row_scope,
            # Only code + message: a warning's `detail` is a hint written for the LLM.
            warnings=[ResultWarning(code=w.code, message=w.message) for w in result.warnings],
            confidence=result.confidence.level,
            confidence_reasons=list(result.confidence.reasons),
            attempts=[
                FailedAttempt(sql=a.sql, kind=a.error_kind, message=a.message)
                for a in result.failed_attempts
            ],
            schema_selection=result.schema_selection,
            tables_used=list(result.tables_used),
            sources=list(result.sources),
            search_question=result.search_question,
            cache=(
                CacheInfo(similarity=result.cache.similarity, saved_usd=result.cache.saved_usd)
                if result.cache is not None
                else None
            ),
            example_questions=list(result.example_questions),
            sql_attempts=result.sql_attempts,
            duration_ms=result.duration_ms,
            usage=result.usage,
            chart=pick_chart(result.result),
        )


class ClarificationResponse(BaseModel):
    """The question had several reasonable meanings: pick one, then ask again."""

    kind: Literal["clarification"] = "clarification"
    question: str
    conversation_id: UUID = Field(description="Send it with the next question to follow up")
    clarifying_question: str = Field(examples=['How would you define "best" customers?'])
    options: list[str] = Field(examples=[["by total revenue", "by number of orders"]])
    usage: LLMUsage | None = Field(
        default=None, description="Which model answered, on whose key, its tokens and cost"
    )
    trace_url: str | None = Field(
        default=None,
        description="This question's trace in Langfuse (9.1): only its project's members can open "
        "it. Null when tracing is off",
    )

    @classmethod
    def from_request(
        cls, request: ClarificationRequest, *, conversation_id: UUID
    ) -> "ClarificationResponse":
        return cls(
            question=request.question,
            conversation_id=conversation_id,
            clarifying_question=request.clarification.question,
            options=request.clarification.options,
            usage=request.usage,
        )


class RefusalResponse(BaseModel):
    """QueryMind won't do this (e.g. change data). Nothing in the database was changed."""

    kind: Literal["refusal"] = "refusal"
    question: str
    conversation_id: UUID = Field(description="Send it with the next question to follow up")
    message: str = Field(examples=["I can only read data, not change it."])
    usage: LLMUsage | None = Field(
        default=None, description="Which model answered, on whose key, its tokens and cost"
    )
    trace_url: str | None = Field(
        default=None,
        description="This question's trace in Langfuse (9.1): only its project's members can open "
        "it. Null when tracing is off",
    )


# The body of a successful POST /ask: `kind` tells which of the three it is.
AskReply = Annotated[
    AskResponse | ClarificationResponse | RefusalResponse, Field(discriminator="kind")
]


def reply_from(
    reply: AgentReply, *, conversation_id: UUID
) -> AskResponse | ClarificationResponse | RefusalResponse:
    """The agent's reply as the matching API body, with the conversation to continue."""
    if isinstance(reply, AskResult):
        return AskResponse.from_result(reply, conversation_id=conversation_id)
    if isinstance(reply, ClarificationRequest):
        return ClarificationResponse.from_request(reply, conversation_id=conversation_id)
    return RefusalResponse(
        question=reply.question,
        conversation_id=conversation_id,
        message=reply.message,
        usage=reply.usage,
    )


def with_breakdown(
    response: AskResponse | ClarificationResponse | RefusalResponse,
    change: ChangeRequest | None,
) -> AskResponse | ClarificationResponse | RefusalResponse:
    """For a "Why did it change?" answer (7.2): the breakdown of its rows, and its sentence as
    the answer. Anything else is returned as it is: an ordinary question, the agent asking back,
    or rows the breakdown can't read (the answer then keeps its `change_shape` warning)."""
    if change is None or not isinstance(response, AskResponse):
        return response
    result = QueryResult(
        columns=response.columns,
        rows=response.rows,
        row_count=response.row_count,
        truncated=response.truncated,
        duration_ms=0,
        masked_columns=response.masked_columns,
    )
    if shape_problem(result) is not None:
        return response
    breakdown = explain_change(result, change)
    return response.model_copy(
        update={"change": breakdown, "answer": breakdown.sentence, "answer_from_llm": False}
    )


class ErrorResponse(BaseModel):
    """Every error has the same shape: a stable code for programs, a message for people."""

    error: str = Field(description="Stable error code, e.g. unsafe_sql", examples=["unsafe_sql"])
    message: str = Field(examples=["Only SELECT queries are allowed."])
    retry_after_seconds: int | None = Field(
        default=None,
        description="Seconds to wait before retrying (llm_rate_limited, if the provider said)",
        examples=[18],
    )
    limit: LimitName | None = Field(
        default=None,
        description="Which of QueryMind's limits was reached (rate_limited only)",
        examples=["questions_minute"],
    )


class FinalEvent(BaseModel):
    """The last event of a good run: exactly what `POST /ask` replies."""

    type: Literal["final"] = "final"
    reply: AskReply


class ErrorEvent(BaseModel):
    """The last event of a failed run: exactly what `POST /ask` sends with its error status."""

    type: Literal["error"] = "error"
    error: ErrorResponse


# One line of `POST /ask/stream`: `type` tells which it is. It ends with `final` or `error`.
StreamEvent = Annotated[
    StepEvent
    | SchemaEvent
    | RewriteEvent
    | ExamplesEvent
    | SqlEvent
    | ValidatedEvent
    | AttemptFailedEvent
    | CheckedEvent
    | FinalEvent
    | ErrorEvent,
    Field(discriminator="type"),
]


class ConversationList(BaseModel):
    """One page of saved conversations."""

    conversations: list[ConversationSummary]
    has_more: bool = Field(description="True if another page exists")


class SavedTurnResponse(BaseModel):
    """One saved question and what came back. An answer's `rows` is empty: they aren't stored, and
    `row_count` says how many there were. Re-run the turn for fresh rows."""

    n: int = Field(description="This turn's number in the conversation, from 1")
    created_at: datetime
    reply: AskReply
    trace: list[
        Annotated[
            StepEvent
            | SchemaEvent
            | RewriteEvent
            | ExamplesEvent
            | SqlEvent
            | ValidatedEvent
            | AttemptFailedEvent
            | CheckedEvent,
            Field(discriminator="type"),
        ]
    ] = Field(description="The steps of that run; empty if it didn't stream")


class ConversationDetail(ConversationSummary):
    """A saved conversation with its turns, oldest first."""

    saved_turns: list[SavedTurnResponse]


class ConversationUpdate(BaseModel):
    """What can change in a conversation. Anything else in the body is refused."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=200)
    pinned: bool | None = None

    @model_validator(mode="after")
    def _says_what_to_change(self) -> Self:
        if self.title is None and self.pinned is None:
            raise ValueError("send a title or pinned")
        return self


class TableQuestionList(BaseModel):
    """Recent saved questions whose SQL read a table, newest first."""

    questions: list[TableQuestion]


class SavedQuestionList(BaseModel):
    """The saved questions, newest first."""

    questions: list[SavedQuestion]


class SavedQuestionCreate(BaseModel):
    """A question to keep. The same limits as asking it, because it will be asked again."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=1000)


class RerunResponse(BaseModel):
    """Fresh rows from a saved answer's SQL. They may no longer match the saved answer's words."""

    columns: list[str]
    rows: list[list[JsonValue]]
    row_count: int
    truncated: bool = Field(description="True if more rows existed than the row limit")
    masked_columns: list[int] = Field(
        default=[],
        description="Positions in `columns` holding personal data, masked for you (shown as ***)",
    )
    row_scope: list[str] | None = Field(
        default=None,
        description="The row tags these rows were limited to (your row scope, where the database's "
        "row security applied); null = not limited",
    )
    ran_at: datetime = Field(description="When these rows were read")
    chart: ChartSpec | None = Field(
        default=None, description="The chart that fits the fresh rows (7.1), as in AskResponse"
    )


class HealthResponse(BaseModel):
    status: str = Field(examples=["ok"])
    version: str


# --- Watches and the alerts inbox (8.1) ---


# Unicode categories: control characters (Cc: \n, \t, NUL…), line and paragraph separators.
_NOT_IN_A_NAME = frozenset({"Cc", "Zl", "Zp"})


class WatchCreate(BaseModel):
    """Make a watch from a saved answer. Only which answer: its question, SQL and database are
    read on the server from the saved turn, never sent by the client."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    conversation_id: UUID
    n: int = Field(ge=1, description="The answer's turn number (`turn` on the reply)")
    kind: WatchKind = Field(
        description="alert: tell me when the newest value is unusual (a line chart only); "
        "report: send me the numbers on a schedule"
    )
    name: str = Field(min_length=1, max_length=100, examples=["Monthly sales"])
    schedule: Schedule
    email: bool = Field(default=False, description="Also email me (once my address is checked)")

    @field_validator("name")
    @classmethod
    def _one_line(cls, name: str) -> str:
        """The name goes into email subjects and inbox titles: control characters and line
        breaks are refused (a subject can't hold a line break; audit QM-11). Accents, emoji and
        other text are fine."""
        if any(unicodedata.category(c) in _NOT_IN_A_NAME for c in name):
            raise ValueError("the name can't contain line breaks or control characters")
        return name


class WatchList(BaseModel):
    watches: list[Watch]


class InboxList(BaseModel):
    items: list[InboxItem] = Field(description="The newest items first (at most 100)")
    unread: int = Field(description="How many of all items are unread")

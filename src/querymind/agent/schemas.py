"""Pydantic models for what the LLM must return. The provider validates its answer against these.

The `Field(description=...)` texts are sent to the LLM as part of the JSON schema, so they
work like extra instructions for each field.
"""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from querymind.db.executor import QueryResult

MAX_OPTIONS = 4

ConfidenceLevel = Literal["high", "medium", "low"]

# Why one SQL try failed (SqlAttempt), as the API and the event stream report it too.
# "suspicious" = it ran, but the result looked wrong (an empty result, duplicate rows).
# "too_heavy" (9.4) = refused before running: the planner's estimate was far too high.
# "too_large" (audit QM-01) = it ran, but its rows added up to more than MAX_RESULT_BYTES.
# "no_sql" (11.4) = the LLM wrote no SQL, only why; nothing ran.
type AttemptKind = Literal[
    "unsafe", "db_error", "timeout", "suspicious", "too_heavy", "too_large", "no_sql"
]


class Clarification(BaseModel):
    """A question back to the user, when theirs has several reasonable meanings (2.4)."""

    model_config = ConfigDict(str_strip_whitespace=True, frozen=True)

    question: str = Field(description="A short question asking which meaning the user wants")
    options: list[str] = Field(
        description="2 to 4 short phrases, one per meaning, each finishing the user's question, "
        "e.g. 'by total revenue', 'by number of orders'"
    )

    def memory_text(self) -> str:
        """How this question back reads in the conversation's history, live or restored."""
        return f"{self.question} Options: {'; '.join(self.options)}"

    @field_validator("options")
    @classmethod
    def _clean_options(cls, options: list[str]) -> list[str]:
        """Drop blanks and repeats, keep at most 4: the UI shows one button per option."""
        cleaned = list(dict.fromkeys(o.strip() for o in options if o.strip()))
        return cleaned[:MAX_OPTIONS]


class SqlDraft(BaseModel):
    """The LLM's reply to a question: a SQL *draft*, or a clarifying question, or a refusal.

    A draft is not trusted until the validator checks it. The decision fields come first, so
    the LLM decides whether to ask or refuse before it writes any SQL.
    """

    model_config = ConfigDict(str_strip_whitespace=True)

    refusal: str | None = Field(
        default=None,
        description="Only if the user asks to change data or settings (insert, update, delete, "
        "create, drop...): one polite sentence saying you can only read data. Otherwise null",
    )
    clarification: Clarification | None = Field(
        default=None,
        description="Only if the question has several reasonable meanings that give clearly "
        "different answers and the schema doesn't settle it. Otherwise null",
    )
    sql: str = Field(
        description="One PostgreSQL SELECT statement that answers the question. Empty if "
        "refusal or clarification is set"
    )
    explanation: str = Field(
        description="One or two plain sentences, for a business user, on what the query does"
    )
    # Reported by the LLM, so only informative: the validator (1.3) finds the real tables itself.
    tables_used: list[str] = Field(description="Names of the tables the query reads")
    # One signal of the confidence score (2.5): the LLM's own view, filled in the same call.
    self_assessment: ConfidenceLevel | None = Field(
        default=None,
        description="How sure you are that the query answers the question as the user meant "
        "it: high, medium (some guessing), or low (a lot of guessing). Null if no SQL",
    )

    @model_validator(mode="after")
    def _has_an_answer(self) -> Self:
        """No SQL is fine when the LLM asks or refuses instead, or says why it can't write any
        (`no_sql`, 11.4). A reply with nothing in it at all is an LLMOutputError."""
        if self.no_sql and not self.explanation:
            raise ValueError("sql and explanation are empty, and no clarification or refusal")
        return self

    @property
    def wants_sql(self) -> bool:
        """False when the LLM refuses or asks back (refusal wins, then clarification)."""
        return self.refusal is None and self.clarification is None

    @property
    def no_sql(self) -> bool:
        """The LLM should have written SQL but only explained why it couldn't (11.4).

        Usually retrieval left out a table the question needs ("no table records sales"), so
        the graph retries with the whole schema before the explanation reaches the user.
        """
        return self.wants_sql and not self.sql


class AnswerSummary(BaseModel):
    """The plain-language answer, and whether it came from the LLM or the safe fallback."""

    model_config = ConfigDict(frozen=True)

    text: str
    # False = the LLM's answer was replaced (it used numbers not in the result, or the LLM
    # failed), and `text` is a templated sentence built from the data.
    from_llm: bool
    # Set only when grounding replaced the LLM's answer: its own sentence and the numbers in
    # it that matched nothing. Kept off every output (`exclude`: never sent, saved or logged,
    # as the sentence is written from the rows, audit QM-16); the answer-quality eval
    # (evals/quality.py) judges this sentence rather than the template.
    rejected_text: str | None = Field(default=None, exclude=True, repr=False)
    ungrounded: tuple[str, ...] = Field(default=(), exclude=True, repr=False)


class SanityWarning(BaseModel):
    """A sign that a result may be wrong although the query ran (agent/sanity.py)."""

    model_config = ConfigDict(frozen=True)

    # change_shape (7.2): a "Why did it change?" result without the breakdown's 4 columns.
    # heavy_query (9.4): the planner expected a lot of work; the answer may be slow, not wrong.
    code: Literal[
        "empty",
        "duplicate_rows",
        "negative_total",
        "absurd_magnitude",
        "change_shape",
        "heavy_query",
    ]
    message: str  # for people: shown under the answer
    detail: str  # for the LLM: what to check when it repairs the query


class SqlAttempt(BaseModel):
    """One SQL try that failed: shown to the LLM so it can fix it, and kept for the audit."""

    model_config = ConfigDict(frozen=True)

    sql: str  # the validated SQL if it passed the validator, else the LLM's draft ("" if no_sql)
    error_kind: AttemptKind
    message: str  # for people: what the API would show
    detail: str  # for the LLM: the validator's reason, or Postgres's own short message


class Confidence(BaseModel):
    """How sure QueryMind is of an answer, and why (scored in agent/confidence.py)."""

    model_config = ConfigDict(frozen=True)

    level: ConfidenceLevel
    reasons: tuple[str, ...]  # one plain sentence per signal that lowered it; empty when high
    points: int


class ShownSchema(BaseModel):
    """Which tables the LLM saw, for people. SchemaSelection's raw fallback `reason` stays out."""

    model_config = ConfigDict(frozen=True)

    mode: Literal["full", "retrieved", "fallback"]
    tables: list[str]  # in the prompt
    total_tables: int  # in the database: "retrieved 4 of 13 tables"
    search: str = ""  # the search that ran: vector, keyword, hybrid, hybrid_rerank


class AnswerSource(BaseModel):
    """Which database an answer came from: a semantic layer whose tables the SQL read.

    One Postgres database can hold several (Northwind and Chinook share one), so it's said in
    code, from the SQL's tables, never left to the LLM. Seen 2026-11-03: "How many employees?"
    read Chinook's `employee`, not Northwind's `employees`, and nothing said so.
    """

    model_config = ConfigDict(frozen=True)

    database: str  # the layer's name, e.g. "chinook"
    description: str  # what it is about, e.g. "Our online music store (tracks, albums, ...)."


class LLMUsage(BaseModel):
    """What one question cost on the LLM (5.8b): which model, on whose key, and its tokens."""

    model_config = ConfigDict(frozen=True)

    provider: str = Field(description="The LLM provider, e.g. groq")
    model: str = Field(description="The provider's model id, e.g. openai/gpt-oss-20b")
    own_key: bool = Field(description="True: the workspace's own key; false: QueryMind's demo key")
    llm_calls: int = Field(description="LLM calls in this run (a repair or a summary is one more)")
    input_tokens: int | None = Field(description="Prompt tokens, all calls; null = not reported")
    output_tokens: int | None = Field(
        description="Answer tokens (reasoning included), all calls; null = not reported"
    )
    cost_usd: float | None = Field(
        description="At list price, in US dollars; null = a model QueryMind has no price for"
    )
    route: Literal["easy", "hard"] | None = Field(
        default=None,
        description="9.3: how the demo key routed the question. easy: the small model wrote the "
        "SQL; hard: the strong one (`model`). Null: no routing (own key, or routing off)",
    )
    small_model: str | None = Field(
        default=None,
        description="9.3: the small model's id when routing is on (it also writes the summary)",
    )


class CacheHit(BaseModel):
    """9.2: this answer's SQL came from the answer cache (cache/answer_cache.py), not the LLM."""

    model_config = ConfigDict(frozen=True)

    entry_id: str  # the cache entry, so a wrong answer can drop it (9.5)
    similarity: float  # 1.0 = the same question; less = a close paraphrase
    saved_usd: float | None  # what answering it the first time cost: what this hit saved


class AskResult(BaseModel):
    """Everything one question produced: what ran, what came back, and the answer."""

    model_config = ConfigDict(frozen=True)

    question: str
    sql: str  # the validated SQL that actually ran (with its LIMIT), not the LLM's draft
    explanation: str
    result: QueryResult
    answer: AnswerSummary
    # The tries that failed or looked wrong before this answer (empty = right first time).
    failed_attempts: tuple[SqlAttempt, ...] = ()
    sql_attempts: int = 1  # SQL queries tried for this answer, including the one shown
    warnings: tuple[SanityWarning, ...] = ()  # signs the result may still be wrong
    confidence: Confidence
    # How it got here (U2.1), for the "Show your work" drawer.
    schema_selection: ShownSchema | None = None
    tables_used: tuple[str, ...] = ()  # what the SQL that ran read; fewer than it was shown, often
    sources: tuple[AnswerSource, ...] = ()  # the databases those tables belong to
    search_question: str | None = (
        None  # the follow-up as a standalone question, if it was rewritten
    )
    example_questions: tuple[str, ...] = ()  # the solved examples shown to the LLM
    duration_ms: int | None = None
    usage: LLMUsage | None = None  # 5.8b: model, tokens, cost
    cache: CacheHit | None = None  # 9.2: the SQL was reused from an earlier question


class ClarificationRequest(BaseModel):
    """The agent's reply when the question is ambiguous: no SQL ran, it asks back (2.4)."""

    model_config = ConfigDict(frozen=True)

    question: str
    clarification: Clarification
    usage: LLMUsage | None = None  # 5.8b: asking back costs LLM calls too


class Refusal(BaseModel):
    """The agent's reply to a request it won't do, e.g. changing data: no SQL ran (2.4)."""

    model_config = ConfigDict(frozen=True)

    question: str
    message: str
    usage: LLMUsage | None = None  # 5.8b


# What Pipeline.ask can reply: an answer, a question back, or a polite no.
type AgentReply = AskResult | ClarificationRequest | Refusal


TurnKind = Literal["answer", "clarification", "refusal", "failed"]


class Turn(BaseModel):
    """One earlier question of a conversation, as the LLM sees it in the next prompts (2.6).

    Only the question and what QueryMind did with it: the SQL and the shape of its result,
    never the rows (§8.5). That's enough to change the previous query ("now only for 1997").
    """

    model_config = ConfigDict(frozen=True)

    question: str
    kind: TurnKind
    sql: str | None = None  # the validated SQL whose result was answered
    columns: list[str] = []
    row_count: int | None = None
    reply: str | None = None  # the question asked back (+ options), or the refusal


class StandaloneQuestion(BaseModel):
    """A follow-up rewritten so it can be understood without the conversation (3.6)."""

    question: str = Field(
        description="The follow-up as one complete question, everything it refers to spelled out"
    )


class FewShotExample(BaseModel):
    """A verified question → SQL pair, shown to the LLM as a pattern (3.5).

    Lives in semantic_layer/<db>.examples.yaml; retrieval picks the ones closest to a question.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(pattern=r"^[a-z0-9_]+$")
    question: str = Field(min_length=1)
    sql: str = Field(min_length=1)


class LearnedExample(BaseModel):
    """9.5: an approved question with its SQL (store/feedback.py), shown to the LLM as a solved
    example of its workspace and database."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    connection_id: UUID | None
    question: str
    sql: str
    tables: list[str]
    created_at: datetime

    def as_few_shot(self) -> FewShotExample:
        """The shape the prompts use (agent/prompts/sql_generation.py)."""
        return FewShotExample(id=f"learned_{self.id.hex}", question=self.question, sql=self.sql)

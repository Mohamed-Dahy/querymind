"""What the agent graph carries while it answers one question.

Two kinds of things travel through a run, and they are kept apart on purpose:

- `AgentState`: the *data* of this question (question, SQL, result, answer). Every node reads
  it and returns the fields it changed; LangGraph merges them in. It holds only plain values
  and Pydantic models, so it can be saved and reloaded: the checkpointer saves it after every
  turn of a conversation (2.6).
- `AgentContext`: the *tools* for this run (LLM, settings, how to connect). Passed with
  `graph.invoke(..., context=...)`, never saved, never part of the state.

Never put a `ValidatedQuery` or a DB connection in the state: a connection can't be saved, and
a reloaded `ValidatedQuery` would skip the validator's guarantee (§8.2). The state keeps the
SQL as text; `run_sql` validates it right before running it.

Conversations (2.6): the saved state of turn 1 is the starting state of turn 2. So every field
except `history` belongs to one turn and is reset by `new_turn` (a saved key can't be removed,
only set to None). Check "is there a result?" with `state.get("result") is not None`, never with
`"result" in state`: after turn 1 the key is always there.
"""

import operator
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, TypedDict

import psycopg
from langgraph.types import Overwrite

from querymind.agent.router import Route
from querymind.agent.schemas import (
    AnswerSummary,
    CacheHit,
    Clarification,
    ConfidenceLevel,
    FewShotExample,
    LearnedExample,
    SanityWarning,
    SqlAttempt,
    SqlDraft,
    Turn,
)
from querymind.cache.answer_cache import CachedAnswer
from querymind.config import Settings
from querymind.db.executor import QueryResult
from querymind.insights.change import ChangeRequest
from querymind.llm import LLMProvider
from querymind.llm.usage import MeteredLLM
from querymind.safety.pii import PiiGuard
from querymind.safety.row_scope import RowScope
from querymind.semantic.retrieval import SchemaRetriever, SchemaSelection

MAX_HISTORY_TURNS = 5  # earlier turns the LLM sees; older ones are forgotten


def keep_last_turns(saved: list[Turn], new: list[Turn]) -> list[Turn]:
    """The reducer of `history`: append the new turn, keep only the last few."""
    return (saved + new)[-MAX_HISTORY_TURNS:]


class AgentState(TypedDict, total=False):
    """The shared notebook of one run. `total=False`: each node fills in only its own fields."""

    # Set by Pipeline.ask before the run starts.
    question: str
    schema_text: str  # the schema description the LLM sees (retrieve_schema may narrow it)
    table_names: list[str]  # the validator's table allowlist: never narrowed by retrieval
    # Filled in by the nodes.
    schema_selection: SchemaSelection | None  # which tables the LLM was shown, and why (3.3)
    repair_schema_text: str | None  # what a repair sees: wider than schema_text (3.3)
    wide_schema_text: str | None  # 11.4: what a retry after a no-SQL reply sees (the whole schema)
    examples: list[FewShotExample]  # few-shot examples for this question (3.5), never in history
    search_question: str | None  # what retrieval searched with: the follow-up rewritten (3.6)
    draft: SqlDraft | None  # the query to try next (from generate_sql or repair_sql), not trusted
    # The last query that ran, as a set: its validated SQL, the LLM's explanation, its rows.
    # A later failed repair doesn't touch them, so a good-enough result is never lost.
    sql: str | None
    explanation: str | None
    result: QueryResult | None
    tables_used: list[str]  # what that query read, from the validator's parse (not what was shown)
    self_assessment: ConfidenceLevel | None  # the LLM's own view of the query that ran
    warnings: list[SanityWarning]  # signs that `result` may be wrong (check_result)
    # Failed or suspicious tries, oldest first. `operator.add` is a *reducer*: a node returns
    # only its new attempt ({"attempts": [one]}) and LangGraph appends it, instead of replacing.
    attempts: Annotated[list[SqlAttempt], operator.add]
    needs_repair: bool  # True after a failed or suspicious query: route to repair_sql
    answer: AnswerSummary | None
    route: Route | None  # 9.3: easy or hard, set by retrieve_schema when the run can route
    # 9.2, the answer cache: may this turn be looked up and kept (a first question, not a
    # "why"), the hit it found, and whether today's checks refused the reused SQL.
    cache_eligible: bool
    cache_hit: CacheHit | None
    cache_refused: bool
    # The conversation so far (2.6): the only field that outlives a turn.
    history: Annotated[list[Turn], keep_last_turns]


def new_turn(*, question: str, schema_text: str, table_names: list[str]) -> AgentState:
    """The input of one turn: this question, and every per-turn field reset.

    Without the reset, turn 2 would start with turn 1's result, attempts and answer, e.g. a
    failed query would be "answered" with the previous question's rows.
    """
    return {
        "question": question,
        "schema_text": schema_text,
        "table_names": table_names,
        "schema_selection": None,
        "repair_schema_text": None,
        "wide_schema_text": None,
        "examples": [],
        "search_question": None,
        "draft": None,
        "sql": None,
        "explanation": None,
        "result": None,
        "tables_used": [],
        "self_assessment": None,
        "warnings": [],
        # A reducer would *append* [] to the saved attempts (old + [] = old). Overwrite tells
        # LangGraph to replace the value instead, once.
        "attempts": Overwrite([]),  # type: ignore[typeddict-item]
        "needs_repair": False,
        "answer": None,
        "route": None,
        "cache_eligible": False,
        "cache_hit": None,
        "cache_refused": False,
    }


# The classes the checkpointer may rebuild when it loads a saved state. LangGraph warns about
# (and will soon block) any other class: a saved checkpoint shouldn't create arbitrary objects.
CHECKPOINT_TYPES = [
    (cls.__module__, cls.__name__)
    for cls in (
        QueryResult,
        AnswerSummary,
        CacheHit,
        Clarification,
        FewShotExample,
        SanityWarning,
        SchemaSelection,
        SqlAttempt,
        SqlDraft,
        Turn,
    )
]


def require[T](value: T | None, field: str) -> T:
    """A per-turn field an earlier node always fills in. None means the graph is wired wrong."""
    if value is None:
        raise RuntimeError(f"agent state has no {field} at this point")
    return value


# 9.3: steps light enough for the small model on every question: rewriting a follow-up for the
# search, reranking tables, and putting the rows into a sentence.
SMALL_STEPS = frozenset({"rewrite", "rerank", "summarize"})


@dataclass(frozen=True)
class AgentContext:
    """The tools one run uses. Not saved with the state."""

    llm: LLMProvider
    settings: Settings
    connect: Callable[[Settings], psycopg.Connection]  # must open a *read-only* connection
    summarize_answer: bool = True  # False: templated answer, no second LLM call (evals)
    retriever: SchemaRetriever | None = None  # None: the LLM sees the whole schema (3.3)
    # 5.4: this user's personal data is masked: every query is checked, its result masked.
    pii_guard: PiiGuard | None = None
    # 5.3: the rows this user may see, handed to the database with every query (None = every row).
    row_scope: RowScope = None
    # 7.2: a "Why did it change?" run: the SQL must return the breakdown's 4 columns (the
    # prompt adds how, check_result repairs another shape). None: an ordinary question.
    change: ChangeRequest | None = None
    # 9.3: the small model, when the demo key routes (None: every step uses `llm`).
    llm_small: LLMProvider | None = None
    # 9.2: question → an earlier answer's SQL to reuse, or None (no cache: tests, evals).
    find_cached: Callable[[str], CachedAnswer | None] | None = None
    # 9.5: (question, how many) → this workspace's learned examples for this database, best
    # first. None: only the YAML examples (tests, evals, a server without feedback).
    find_examples: Callable[[str, int], Sequence[LearnedExample]] | None = None

    def llm_for(self, step: str, *, easy: bool = False) -> LLMProvider:
        """The run's LLM for one agent step (9.1: its calls are named after `step` in the trace).

        9.3, with a small model: the light steps (`SMALL_STEPS`) always use it; `generate_sql` only
        for an easy question; a repair always uses the strong model, so a small model's mistake
        is fixed by the big one.
        """
        small = self.llm_small is not None and (
            step in SMALL_STEPS or (step == "generate_sql" and easy)
        )
        llm = self.llm_small if small and self.llm_small is not None else self.llm
        return llm.for_step(step) if isinstance(llm, MeteredLLM) else llm

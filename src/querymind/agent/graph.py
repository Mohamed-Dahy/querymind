"""The agent as a LangGraph graph: nodes (steps) joined by edges (what runs next).

    graph = build_graph(checkpointer=InMemorySaver())
    final = graph.invoke(
        new_turn(question=..., schema_text=..., table_names=[...]),
        {"configurable": {"thread_id": conversation_id}},
        context=AgentContext(llm=llm, settings=settings, connect=connect_readonly),
    )

    START → retrieve_schema → generate_sql ─┬─ refuses / asks back ─► remember (no SQL runs)
                                            └─► run_sql ─┬─ ran ──────────────────► check_result
                                           ▲     ├─ failed, tries left ───► repair_sql
                                           │     ├─ failed, result kept ──► summarize
                                           │     └─ failed, no result ────► remember
                                           │   check_result ─┬─ looks fine ──► summarize → remember
                                           │                 └─ looks wrong ─► repair_sql
                                           └── repair_sql (every repaired query is validated again)

Schema retrieval (3.3): `retrieve_schema` narrows `schema_text` to the tables this question
needs (semantic/retrieval.py), when the run's context has a retriever. Without one (a small
schema, or SCHEMA_RETRIEVAL=off) it only records that the whole schema was sent. The table
allowlist is never narrowed, and a repair sees a wider text than the first try.

Self-correction (2.2): when the SQL is unsafe, the database rejects it, or it times out,
`run_sql` records the failed attempt instead of raising, and the graph sends the error back
to the LLM (`repair_sql`), up to `settings.max_sql_attempts` queries in total.

Sanity check (2.3): a query that runs can still be wrong. `check_result` looks for warning
signs (agent/sanity.py). An empty result or duplicate rows get one repair; if it doesn't
produce a better result, the first result is answered with its warnings shown.

Clarify or refuse (2.4): the LLM's draft can instead hold a clarifying question (several
reasonable meanings, e.g. "best customers") or a refusal (a request to change data). The run
then ends before any SQL, and `Pipeline.ask` returns a ClarificationRequest or a Refusal.

If every try fails and no result exists, the run ends and `Pipeline.ask` raises the last
error. LLM errors and an unreachable database end the run at once (the caller retries those).

PII masking (5.4): with a `pii_guard` in the context, `run_sql` also checks how the query uses
personal columns (a misuse is a fixable failure, like unsafe SQL) and masks them in the result
right after it runs, so no personal value is ever in the state, the summary or the reply.

Row-level security (5.3): `run_sql` hands the context's `row_scope` to the executor, which sets it
for the query's transaction; the database's policies then return only that user's rows.

"Why did it change?" (7.2): with a `change` in the context, the same graph runs, but the SQL
prompts get the breakdown's instructions added (prompts/change_analysis.py), and `check_result`
sends a result of any other shape to one repair. The API then breaks the rows down
(insights/change.py). Same validator, limits, row scope and masking as any question.

Live trace (U2.1): `Pipeline.stream` reports each node starting and finishing. Validating and
running stay one node, so the only hint from inside it is a signal that the query passed.

Conversations (2.6): every way of ending passes through `remember`, which adds this turn to
`history` (question, SQL, result shape; no rows). With a checkpointer, LangGraph saves the
state per `thread_id`, so the next turn of that conversation starts from it: the LLM sees the
history and can build on the earlier SQL ("now only for 1997").

Print the current diagram with `uv run python scripts/show_graph.py`.
"""

import logging
from collections.abc import Sequence

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from querymind.agent.events import VALIDATED_SIGNAL
from querymind.agent.prompts.change_analysis import change_question
from querymind.agent.rewriter import rewrite_question
from querymind.agent.router import Route, route
from querymind.agent.sanity import RETRY_CODES, check_result
from querymind.agent.schemas import (
    AnswerSummary,
    CacheHit,
    FewShotExample,
    SanityWarning,
    SqlAttempt,
    SqlDraft,
    Turn,
)
from querymind.agent.sql_generator import generate_sql, repair_sql
from querymind.agent.state import AgentContext, AgentState, require
from querymind.agent.summarizer import fallback_answer, summarize
from querymind.db.errors import (
    QueryExecutionError,
    QueryTimeoutError,
    QueryTooHeavyError,
    ResultTooLargeError,
)
from querymind.db.executor import execute_query
from querymind.db.query_cost import cost_limits
from querymind.db.schema import estimate_tokens
from querymind.insights.change import shape_problem
from querymind.llm import LLMError
from querymind.safety.errors import UnsafeSqlError
from querymind.safety.pii import NO_MASK
from querymind.safety.sql_validator import tables_read, validate_sql
from querymind.semantic.retrieval import SchemaSelection

logger = logging.getLogger(__name__)

type AgentGraph = CompiledStateGraph[AgentState, AgentContext, AgentState, AgentState]

# The failures the LLM can fix by writing different SQL. Nothing else is retried.
FIXABLE_ERRORS = (UnsafeSqlError, QueryExecutionError, QueryTimeoutError)


def build_graph(*, checkpointer: BaseCheckpointSaver[str] | None = None) -> AgentGraph:
    """Wire the nodes together. Build it once and reuse it: a compiled graph is thread-safe.

    With a `checkpointer`, every run must name its conversation (`thread_id`), and its final
    state is saved for the next turn. Without one, each run starts from nothing.
    """
    graph = StateGraph(AgentState, context_schema=AgentContext)
    graph.add_node("retrieve_schema", _retrieve_schema)
    graph.add_node("generate_sql", _generate_sql)
    graph.add_node("run_sql", _run_sql)
    graph.add_node("check_result", _check_result)
    graph.add_node("repair_sql", _repair_sql)
    graph.add_node("summarize", _summarize)
    graph.add_node("remember", _remember)
    graph.add_edge(START, "retrieve_schema")
    # 9.2: a cache hit already has its SQL: straight to run_sql, which checks it as usual.
    graph.add_conditional_edges("retrieve_schema", _after_retrieve, ["generate_sql", "run_sql"])
    # A draft can be a refusal or a clarifying question instead of SQL (2.4): then stop. Or
    # no SQL, only why (11.4): a repair that sees the whole schema.
    graph.add_conditional_edges(
        "generate_sql", _after_generate, ["run_sql", "repair_sql", "remember"]
    )
    # Conditional edges: the function looks at the state and names the next node.
    graph.add_conditional_edges(
        "run_sql",
        _after_run,
        ["check_result", "repair_sql", "summarize", "remember", "generate_sql"],
    )
    graph.add_conditional_edges("check_result", _after_check, ["repair_sql", "summarize"])
    # The loop: a repaired query goes back to run_sql, so it is validated again.
    graph.add_conditional_edges(
        "repair_sql", _after_repair, ["run_sql", "repair_sql", "summarize", "remember"]
    )
    graph.add_edge("summarize", "remember")
    # Every turn, however it ended, is written to the history before the run stops (2.6).
    graph.add_edge("remember", END)
    return graph.compile(checkpointer=checkpointer)


def _retrieve_schema(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Question (+ the conversation so far) → only the relevant tables in `schema_text`.

    With QUERY_REWRITING on, a follow-up is also rewritten into a standalone question, and both
    are searched (3.6). If the rewrite fails, only the question as typed is: the previous
    answer's tables are carried over anyway, so the follow-up still works.
    """
    retriever = runtime.context.retriever
    if retriever is None:
        full = SchemaSelection(
            mode="full",
            tables=tuple(state["table_names"]),
            schema_tokens=estimate_tokens(state["schema_text"]),
        )
        return {
            "schema_selection": full,
            "route": _route(state, runtime, full.tables),
            "examples": _with_learned(state, runtime, [], shown=full.tables),
            **_cached(state, runtime),
        }
    history = state.get("history", [])
    question = state["question"]
    search_question = question
    if history and runtime.context.settings.query_rewriting:
        try:
            search_question = rewrite_question(
                runtime.context.llm_for("rewrite"), question=question, history=history
            )
        except LLMError as exc:
            logger.warning(
                "rewrite failed, searching the question as typed", extra={"error": str(exc)}
            )
    # Both wordings are searched and fused: the typed follow-up has the new part ("by carrier"),
    # the rewrite what "that" means. The rewrite alone lost tables the typed one found (3.6 eval).
    also = (search_question,) if search_question != question else ()
    # The run's own LLM (5.8: the workspace's key) also does the rerank, if that mode is on.
    selection = retriever.select(
        question, history=history, also=also, llm=runtime.context.llm_for("rerank")
    )
    return {
        "schema_text": selection.schema_text,
        "repair_schema_text": selection.repair_schema_text,
        "wide_schema_text": selection.wide_schema_text,
        "schema_selection": selection.info,
        # few-shot (3.5), for the first try and repairs; 9.5: the workspace's learned ones first
        "examples": _with_learned(
            state, runtime, list(selection.examples), shown=selection.info.tables
        ),
        "search_question": search_question if search_question != question else None,
        "route": _route(state, runtime, selection.info.tables),
        **_cached(state, runtime),
    }


def _with_learned(
    state: AgentState,
    runtime: Runtime[AgentContext],
    examples: list[FewShotExample],
    *,
    shown: Sequence[str],
) -> list[FewShotExample]:
    """9.5: this workspace's learned examples for the question, before the YAML ones.

    The same rules as the YAML examples (semantic/retrieval.py): every table it reads is in the
    prompt (`shown`, already only tables this user may see, 5.2), and for a masked user the PII
    guard would let it run (5.4). Still at most FEW_SHOT_EXAMPLES in all (0 = none, the ablation).
    A failed lookup only loses the learned ones.
    """
    find = runtime.context.find_examples
    limit = runtime.context.settings.few_shot_examples
    if find is None or limit == 0:
        return examples
    try:
        learned = find(state["question"], limit)
    except Exception:
        logger.warning("learned examples skipped", exc_info=True)
        return examples
    guard = runtime.context.pii_guard
    visible = set(shown)
    picked = [
        example.as_few_shot()
        for example in learned
        if set(example.tables) <= visible and (guard is None or guard.allows(example.sql))
    ]
    seen = {example.question for example in picked}
    return [*picked, *(e for e in examples if e.question not in seen)][:limit]


def _cached(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """9.2: an earlier answer's SQL for this question, if the cache has one.

    Only a first question is looked up (a follow-up's meaning depends on the turns before it),
    and never a "Why did it change?" run. A hit becomes the draft, so run_sql validates and runs
    it exactly like the LLM's SQL: this user's tables, masking, rows and the cost check.

    Audit QM-03: the draft's SQL is streamed to the user as soon as this node ends, before
    run_sql. The cache is shared by everyone on a database (the demo one by every workspace),
    so a hit is dropped here unless this user may see it: see `_hit_is_visible`.
    """
    find = runtime.context.find_cached
    if find is None or state.get("history") or runtime.context.change is not None:
        return {"cache_eligible": False}
    hit = find(state["question"])
    if hit is None:
        return {"cache_eligible": True}
    if not _hit_is_visible(hit.sql, state, runtime):
        # Someone with more access asked this before. A miss for this user: the LLM writes
        # SQL from the tables they can see, and nothing of the hit reaches them. Not kept
        # either, so their narrower answer doesn't replace the entry.
        logger.info("answer cache hit not visible to this user")
        return {"cache_eligible": False}
    logger.info("answer cache hit", extra={"similarity": round(hit.similarity, 4)})
    return {
        "cache_eligible": True,
        "cache_hit": CacheHit(
            entry_id=str(hit.id), similarity=hit.similarity, saved_usd=hit.source_cost_usd
        ),
        "draft": SqlDraft(
            sql=hit.sql,
            explanation="This SQL answered the same question before; it ran again now.",
            tables_used=list(hit.tables),
        ),
    }


def _hit_is_visible(sql: str, state: AgentState, runtime: Runtime[AgentContext]) -> bool:
    """True if this user may be shown a cached hit's SQL (audit QM-03): every table it reads is
    one of theirs, and, when their personal data is masked, the PII guard would let it run.

    The same rules as a learned example (`_with_learned`). The tables are read from the SQL
    itself, not the entry's saved list. run_sql still validates the hit in full before it runs.
    """
    try:
        tables = tables_read(sql)
    except UnsafeSqlError:
        return False
    guard = runtime.context.pii_guard
    return tables <= set(state["table_names"]) and (guard is None or guard.allows(sql))


def _after_retrieve(state: AgentState) -> str:
    return "run_sql" if state.get("cache_hit") is not None else "generate_sql"


def _route(
    state: AgentState, runtime: Runtime[AgentContext], tables: Sequence[str]
) -> Route | None:
    """9.3: easy or hard, from the question and the tables just picked; None when this run has
    no small model (an own key, or ROUTER_SMALL_MODEL unset)."""
    if runtime.context.llm_small is None:
        return None
    return route(state["question"], history=state.get("history", []), tables=tables)


def _generate_sql(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Question + schema + the conversation so far → the LLM's SQL draft (not trusted yet)."""
    draft = generate_sql(
        runtime.context.llm_for("generate_sql", easy=state.get("route") == "easy"),
        schema_text=state["schema_text"],
        question=_sql_question(state, runtime),
        history=state.get("history", []),
        examples=state.get("examples", []),
    )
    return {"draft": draft, "cache_refused": False, **_no_sql_attempt(draft)}


def _sql_question(state: AgentState, runtime: Runtime[AgentContext]) -> str:
    """The question as the SQL prompts get it: for a "Why did it change?" run (7.2), with what
    the breakdown needs added. The state keeps the question as the user saw it (history, audit)."""
    change = runtime.context.change
    question = state["question"]
    return question if change is None else change_question(question, change)


def _after_generate(state: AgentState, runtime: Runtime[AgentContext]) -> str:
    """SQL to run; a repair after no SQL (11.4); or stop: Pipeline.ask returns the refusal or
    the clarifying question."""
    draft = require(state.get("draft"), "draft")
    if draft.no_sql:
        return "repair_sql" if _retry_no_sql(state, runtime) else "remember"
    return "run_sql" if draft.wants_sql else "remember"


def _run_sql(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Validate the draft, then run it read-only. Both in one node, on purpose.

    The validated query never leaves this function, so nothing can run SQL that skipped the
    validator (§8.2). Unsafe SQL is rejected before a connection is even opened, and so is a
    query that misuses personal data, for a user whose personal data is masked (5.4).

    A fixable failure is returned as a new attempt (with the SQL that was really tried: the
    validated one if it got that far) instead of raised, so the graph can route to a repair.
    A success replaces `sql`, `explanation`, `result` and `tables_used` together.
    """
    settings = runtime.context.settings
    draft = require(state.get("draft"), "draft")
    sql = draft.sql
    try:
        query = validate_sql(sql, allowed_tables=state["table_names"], max_rows=settings.max_rows)
        sql = query.sql
        guard = runtime.context.pii_guard
        mask = guard.plan(query) if guard is not None else NO_MASK
        runtime.stream_writer(
            VALIDATED_SIGNAL
        )  # only reaches Pipeline.stream; nothing else reads it
        with runtime.context.connect(settings) as conn:
            result = mask.apply(
                execute_query(
                    conn,
                    query,
                    timeout_seconds=settings.query_timeout_seconds,
                    row_scope=runtime.context.row_scope,  # 5.3: the database filters the rows
                    cost_limits=cost_limits(settings),  # 9.4: refuse a far too heavy query
                    max_bytes=settings.max_result_bytes,  # QM-01: stop a huge result
                )
            )
    except FIXABLE_ERRORS as exc:
        if state.get("cache_hit") is not None:
            # 9.2: the reused SQL doesn't pass today (a table hidden since, too heavy...): not
            # this user's mistake, nor the LLM's. Forget the hit and write SQL as usual.
            logger.info("cached sql refused", extra={"error": type(exc).__name__})
            return {"cache_hit": None, "cache_refused": True, "needs_repair": False}
        attempt = failed_attempt(sql, exc)
        logger.info(
            "sql attempt failed",
            extra={
                "attempt": len(state.get("attempts", [])) + 1,
                "error_kind": attempt.error_kind,
                "detail": attempt.detail,
            },
        )
        return {"attempts": [attempt], "needs_repair": True}
    return {
        "sql": sql,
        "explanation": draft.explanation,
        "result": result,
        "tables_used": sorted(query.tables),
        "self_assessment": draft.self_assessment,
        "needs_repair": False,
    }


def _after_run(state: AgentState, runtime: Runtime[AgentContext]) -> str:
    """Where to go after run_sql: check the result, try again, or stop."""
    if state.get("cache_refused"):  # 9.2: the reused SQL failed its checks: write new SQL
        return "generate_sql"
    if not state["needs_repair"]:
        return "check_result"
    if _tries_left(state, runtime):
        return "repair_sql"
    if state.get("result") is not None:  # the repair of a suspicious result failed: answer it
        return "summarize"
    return "remember"  # nothing ran: Pipeline.ask raises the last attempt's error


def _check_result(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Look for signs the result is wrong. Empty or duplicated rows get one repair, and so does
    a "Why did it change?" result that isn't shaped like the breakdown's columns (7.2)."""
    result = require(state.get("result"), "result")
    warnings = check_result(result)
    change = runtime.context.change
    problem = shape_problem(result) if change is not None else None
    if problem is not None:
        warnings = [*warnings, SanityWarning(code="change_shape", message=problem, detail=problem)]
    retryable = [w for w in warnings if w.code in RETRY_CODES or w.code == "change_shape"]
    already_retried = any(a.error_kind == "suspicious" for a in state.get("attempts", []))
    # The query that just ran isn't an attempt yet: it would become one, so count it.
    if retryable and not already_retried and _tries_left(state, runtime, pending=1):
        suspicious = SqlAttempt(
            sql=require(state.get("sql"), "sql"),
            error_kind="suspicious",
            message=retryable[0].message,
            detail=" ".join(w.detail for w in retryable),
        )
        logger.info("result looks wrong", extra={"codes": [w.code for w in retryable]})
        return {"warnings": warnings, "attempts": [suspicious], "needs_repair": True}
    return {"warnings": warnings}


def _after_check(state: AgentState) -> str:
    return "repair_sql" if state["needs_repair"] else "summarize"


def _repair_sql(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Every failed or suspicious attempt + why → a new draft from the LLM.

    With retrieval, the repair sees the chosen tables plus their neighbours: if the first try
    failed because a table was left out, it's now in view. After a no-SQL reply (11.4) it sees
    every table this user may see: the missing table can be more than one join away (the
    placeholder question had categories but neither order_details nor orders).
    """
    attempts = state["attempts"]
    narrow = state.get("repair_schema_text") or state["schema_text"]
    wide = any(a.error_kind == "no_sql" for a in attempts)
    draft = repair_sql(
        runtime.context.llm_for("repair_sql"),
        schema_text=(state.get("wide_schema_text") or narrow) if wide else narrow,
        question=_sql_question(state, runtime),
        failed=state["attempts"],
        history=state.get("history", []),
        examples=state.get("examples", []),
    )
    # 9.2: a repaired query is the LLM's, not the cached one any more.
    return {"draft": draft, "cache_hit": None, **_no_sql_attempt(draft)}


def _after_repair(state: AgentState, runtime: Runtime[AgentContext]) -> str:
    """Run the repaired query; a wide repair after a first no-SQL reply (11.4); or, if the LLM
    asks or refuses instead, or still writes no SQL, stop there.

    With an earlier (suspicious) result in hand, answer it rather than dropping it.
    """
    draft = require(state.get("draft"), "draft")
    if draft.no_sql and _retry_no_sql(state, runtime):
        return "repair_sql"
    if draft.wants_sql and not draft.no_sql:
        return "run_sql"
    return "summarize" if state.get("result") is not None else "remember"


def _no_sql_attempt(draft: SqlDraft) -> AgentState:
    """11.4: a draft with no SQL, only why, is recorded as a failed try (it counts against
    MAX_SQL_ATTEMPTS); the LLM's explanation is what the repair is told. Nothing otherwise."""
    if not draft.no_sql:
        return {}
    attempt = SqlAttempt(
        sql="", error_kind="no_sql", message=draft.explanation, detail=draft.explanation
    )
    logger.info("no sql, only an explanation", extra={"explanation": draft.explanation})
    return {"attempts": [attempt], "needs_repair": True}


def _retry_no_sql(state: AgentState, runtime: Runtime[AgentContext]) -> bool:
    """One wide retry per question (11.4): after the first no-SQL reply, if a try is left. A
    second one came from the whole schema already: the data isn't there, so stop and say why."""
    no_sql = sum(a.error_kind == "no_sql" for a in state.get("attempts", []))
    return no_sql == 1 and _tries_left(state, runtime)


def _summarize(state: AgentState, runtime: Runtime[AgentContext]) -> AgentState:
    """Rows → a plain-language answer, checked against the data (or the templated answer)."""
    result = require(state.get("result"), "result")
    # 9.2: a cache hit is answered by the template: a hit costs no LLM call at all.
    if runtime.context.summarize_answer and state.get("cache_hit") is None:
        answer = summarize(
            runtime.context.llm_for("summarize"), question=state["question"], result=result
        )
    else:
        answer = AnswerSummary(text=fallback_answer(result), from_llm=False)
    return {"answer": answer}


def _remember(state: AgentState) -> AgentState:
    """Add this turn to the conversation history (2.6); the reducer keeps the last few."""
    return {"history": [turn_from(state)]}


def turn_from(state: AgentState) -> Turn:
    """What the next turns need to know about this one, in the order Pipeline.ask replies.

    An answer keeps its SQL and the result's shape, never its rows (§8.5).
    """
    question = state["question"]
    result = state.get("result")
    if result is not None:
        return Turn(
            question=question,
            kind="answer",
            sql=state.get("sql"),
            columns=result.columns,
            row_count=result.row_count,
        )
    draft = state.get("draft")
    if draft is not None and draft.refusal is not None:
        return Turn(question=question, kind="refusal", reply=draft.refusal)
    if draft is not None and draft.clarification is not None:
        reply = draft.clarification.memory_text()
        return Turn(question=question, kind="clarification", reply=reply)
    if draft is not None and draft.no_sql:  # 11.4: answered with why, as a refusal
        return Turn(question=question, kind="refusal", reply=draft.explanation)
    return Turn(question=question, kind="failed")


def _tries_left(state: AgentState, runtime: Runtime[AgentContext], *, pending: int = 0) -> bool:
    """Is there room for one more query? Each recorded attempt was one query, plus `pending`
    queries that ran but aren't recorded yet."""
    used = len(state.get("attempts", [])) + pending
    return used < runtime.context.settings.max_sql_attempts


def failed_attempt(sql: str, exc: Exception) -> SqlAttempt:
    """Record a fixable failure: a message for people, a detail for the LLM."""
    if isinstance(exc, UnsafeSqlError):
        return SqlAttempt(sql=sql, error_kind="unsafe", message=exc.reason, detail=exc.reason)
    if isinstance(exc, QueryTooHeavyError):  # before its parent, QueryExecutionError
        return SqlAttempt(sql=sql, error_kind="too_heavy", message=str(exc), detail=exc.detail)
    if isinstance(exc, ResultTooLargeError):  # QM-01, also before its parent
        return SqlAttempt(sql=sql, error_kind="too_large", message=str(exc), detail=exc.detail)
    if isinstance(exc, QueryExecutionError):
        return SqlAttempt(sql=sql, error_kind="db_error", message=str(exc), detail=exc.detail)
    return SqlAttempt(sql=sql, error_kind="timeout", message=str(exc), detail=str(exc))

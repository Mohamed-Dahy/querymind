"""The answer cache (9.2): matching, the literal guard, scope and expiry, and the agent reusing a
cached answer's SQL with no LLM call. In memory: no database, no LLM, no embeddings service."""

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr

from querymind.agent.events import Finished, SqlEvent
from querymind.agent.pipeline import Pipeline
from querymind.agent.schemas import AskResult, CacheHit, SqlDraft
from querymind.api.audit_trail import for_reply
from querymind.api.schemas import AskResponse
from querymind.cache.answer_cache import (
    CacheScope,
    Candidate,
    MemoryAnswerCache,
    candidates_query,
    literals_ok,
    normalize,
    pick,
    same_database,
)
from querymind.config import Settings
from querymind.llm.embeddings import EmbeddingProvider, MemoEmbeddings
from querymind.llm.fake import FakeLLMProvider, FakeResponse
from querymind.safety.errors import UnsafeSqlError
from tests.auth_helpers import TEST_USER
from tests.unit.test_conversation import IN_1997, TOP, StubExecutor, db_error
from tests.unit.test_conversation import executor as executor  # the fixture, re-exported

DEMO = CacheScope(connection_id=None, schema_tag="t1")

# --- Normalizing, and the literal guard --------------------------------------------------------


def test_normalizing_keeps_only_lowercase_words_and_numbers() -> None:
    assert normalize("  How MANY customers, in 1997?? ") == "how many customers in 1997"
    assert normalize("What % shipped late?") == "what % shipped late"
    assert normalize("Average of 2.5 or more") == "average of 2.5 or more"


GERMANY = "SELECT company_name FROM customers WHERE country = 'Germany' LIMIT 1001"
ORDERS_1997 = (
    "SELECT count(*) FROM orders WHERE order_date >= DATE '1997-01-01' "
    "AND order_date < DATE '1998-01-01' LIMIT 1001"
)
TOP_5 = "SELECT product_name FROM products ORDER BY unit_price DESC LIMIT 5"


@pytest.mark.parametrize(
    ("sql", "question", "ok"),
    [
        (GERMANY, "Which of our customers are in Germany?", True),
        (GERMANY, "Which of our customers are in France?", False),  # an entity swap
        (ORDERS_1997, "Number of orders in 1997", True),  # 1998-01-01 ends "in 1997"
        (ORDERS_1997, "Number of orders in 1998", False),
        (TOP_5, "the five priciest products", False),  # "top 5" must be written as 5
        (TOP_5, "the 5 priciest products", True),
        (TOP_5.replace("LIMIT 5", "LIMIT 10"), "the 5 priciest products", False),
        # The validator's own row cap and the plumbing numbers are not the question's values.
        ("SELECT count(*) FROM products WHERE discontinued = 1 LIMIT 1001", "discontinued?", True),
        ("SELECT round(avg(unit_price), 2) FROM products LIMIT 1001", "average price", True),
        ("SELECT 100.0 * count(*) / 9 FROM orders LIMIT 1001", "share of orders", False),
        ("SELECT * FROM orders WHERE order_date = '1997-03-15'", "orders on 1997-03-15", True),
        ("SELECT * FROM orders WHERE order_date = '1997-03-15'", "orders in March 1997", False),
        ("SELECT * FROM orders WHERE", "orders", False),  # unparseable: never reused
    ],
)
def test_the_literal_guard(sql: str, question: str, ok: bool) -> None:
    assert literals_ok(sql, question, max_rows=1000) is ok


def candidate(question: str, sql: str, similarity: float) -> Candidate:
    return Candidate(
        id=uuid4(), question=question, sql=sql, tables=("t",), similarity=similarity,
        source_cost_usd=0.001,
    )  # fmt: skip


def test_the_same_question_is_a_hit_whatever_its_values() -> None:
    hit = pick(
        "which customers are in germany",
        [candidate("Which customers are in Germany?", GERMANY, 0.2)],
        similarity=0.95,
        max_rows=1000,
    )
    assert hit is not None and hit.similarity == 1.0


def test_a_similar_question_needs_the_threshold_and_the_guard() -> None:
    near = candidate("Customers located in Germany", GERMANY, 0.97)
    assert pick("Our customers in Germany", [near], similarity=0.95, max_rows=1000) is not None
    assert pick("Our customers in Germany", [near], similarity=0.98, max_rows=1000) is None
    assert pick("Our customers in France", [near], similarity=0.95, max_rows=1000) is None


def test_the_best_candidate_that_passes_wins() -> None:
    france = candidate("Customers located in France", GERMANY.replace("Germany", "France"), 0.99)
    germany = candidate("Customers located in Germany", GERMANY, 0.96)
    hit = pick("Our customers in Germany", [france, germany], similarity=0.95, max_rows=1000)
    assert hit is not None and hit.sql == GERMANY


# --- The memory cache: scope, expiry, one entry per question ---------------------------------


def test_each_database_has_its_own_cache() -> None:
    cache = MemoryAnswerCache()
    own = CacheScope(connection_id=uuid4(), schema_tag="t1")
    cache.store("How many orders?", sql="SELECT 1", tables=["orders"], scope=DEMO,
                embedding=None, cost_usd=0.001)  # fmt: skip
    assert cache.lookup("how many orders", scope=DEMO, embedding=None) is not None
    assert cache.lookup("how many orders", scope=own, embedding=None) is None
    other_schema = CacheScope(connection_id=None, schema_tag="t2")
    assert cache.lookup("how many orders", scope=other_schema, embedding=None) is None


def test_entries_expire() -> None:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    clock = {"now": now}
    cache = MemoryAnswerCache(ttl=timedelta(days=30), now=lambda: clock["now"])
    cache.store("How many orders?", sql="SELECT 1", tables=[], scope=DEMO, embedding=None,
                cost_usd=None)  # fmt: skip
    clock["now"] = now + timedelta(days=31)
    assert cache.lookup("How many orders?", scope=DEMO, embedding=None) is None


def test_a_question_asked_again_replaces_its_entry() -> None:
    cache = MemoryAnswerCache()
    for sql in ("SELECT 1", "SELECT 2"):
        cache.store("How many orders?", sql=sql, tables=[], scope=DEMO, embedding=None,
                    cost_usd=None)  # fmt: skip
    assert len(cache.entries) == 1
    hit = cache.lookup("How many orders?", scope=DEMO, embedding=None)
    assert hit is not None and hit.sql == "SELECT 2"


def _ticking_cache(max_entries: int) -> tuple[MemoryAnswerCache, Callable[[], None]]:
    """A cache whose clock moves one minute each time `tick` is called."""
    clock = {"now": datetime(2026, 12, 1, tzinfo=UTC)}

    def tick() -> None:
        clock["now"] += timedelta(minutes=1)

    return MemoryAnswerCache(max_entries=max_entries, now=lambda: clock["now"]), tick


def _store(cache: MemoryAnswerCache, question: str, scope: CacheScope = DEMO) -> None:
    cache.store(question, sql="SELECT 1", tables=[], scope=scope, embedding=None, cost_usd=None)


def test_a_scope_keeps_at_most_max_entries_the_newest() -> None:
    # Audit QM-19: a lookup compares the question with every entry of its scope.
    cache, tick = _ticking_cache(max_entries=2)
    for question in ("How many orders?", "How many customers?", "How many products?"):
        _store(cache, question)
        tick()
    kept = sorted(e.question for e in cache.entries)
    assert kept == ["How many customers?", "How many products?"]  # the oldest went


def test_an_entry_reused_since_outlasts_a_newer_one_nobody_asked_again() -> None:
    cache, tick = _ticking_cache(max_entries=2)
    _store(cache, "How many orders?")
    tick()
    _store(cache, "How many customers?")
    tick()
    assert cache.lookup("How many orders?", scope=DEMO, embedding=None) is not None  # reused
    tick()
    _store(cache, "How many products?")

    assert sorted(e.question for e in cache.entries) == ["How many orders?", "How many products?"]


def test_the_cap_is_per_scope() -> None:
    cache, tick = _ticking_cache(max_entries=1)
    own = CacheScope(connection_id=uuid4(), schema_tag="t1")
    _store(cache, "How many orders?", own)
    tick()
    _store(cache, "How many orders?")
    tick()
    _store(cache, "How many customers?")  # the demo's first entry goes, not the other database's
    assert sorted((e.scope == own, e.question) for e in cache.entries) == [
        (False, "How many customers?"),
        (True, "How many orders?"),
    ]


def test_embeddings_find_a_paraphrase() -> None:
    cache = MemoryAnswerCache(similarity=0.9)
    cache.store("Customers in Germany", sql=GERMANY, tables=["customers"], scope=DEMO,
                embedding=[1.0, 0.0], cost_usd=0.002)  # fmt: skip
    hit = cache.lookup("Customers based in Germany please", scope=DEMO, embedding=[0.99, 0.14])
    assert hit is not None and hit.sql == GERMANY and 0.9 < hit.similarity < 1.0
    assert (
        cache.lookup("Customers based in France please", scope=DEMO, embedding=[0.99, 0.14]) is None
    )


class CountingEmbeddings(EmbeddingProvider):
    name = "counting"

    def __init__(self) -> None:
        self.calls = 0

    def embed_documents(self, texts: Any) -> list[list[float]]:
        return [[1.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        self.calls += 1
        return [1.0]


def test_a_question_is_embedded_once() -> None:
    inner = CountingEmbeddings()
    memo = MemoEmbeddings(inner, size=2)
    memo.embed_query("a")
    memo.embed_query("a")
    assert inner.calls == 1
    memo.embed_query("b")
    memo.embed_query("c")  # "a" is the oldest: dropped
    memo.embed_query("a")
    assert inner.calls == 4


# --- The agent with the cache -------------------------------------------------------------------

SETTINGS: dict[str, Any] = {
    "postgres_host": "127.0.0.1",
    "postgres_port": 5433,
    "postgres_db": "northwind",
    "postgres_admin_user": "admin",
    "postgres_admin_password": SecretStr("x"),
    "analyst_ro_user": "analyst_ro",
    "analyst_ro_password": SecretStr("x"),
    "llm_provider": "groq",
    "groq_api_key": SecretStr("gsk_test"),
    "groq_model": "openai/gpt-oss-120b",
    "semantic_layer_paths": [],
    "max_sql_attempts": 3,
}


def pipeline(llm: FakeLLMProvider, cache: MemoryAnswerCache, **settings: Any) -> Pipeline:
    return Pipeline(
        llm=llm,
        settings=Settings.model_validate(SETTINGS | settings),
        connect=MagicMock(),
        answer_cache=cache,
    )


def answer(p: Pipeline, question: str, **options: Any) -> AskResult:
    reply = p.ask(question, **options)
    assert isinstance(reply, AskResult), reply
    return reply


def llm(*responses: FakeResponse) -> FakeLLMProvider:
    return FakeLLMProvider(list(responses), usage=(1000, 100))


def test_a_question_asked_again_reuses_its_sql_with_no_llm_call(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    first = answer(pipeline(llm(TOP, "Two customers."), cache), "Top customers by revenue")
    assert first.cache is None
    assert len(cache.entries) == 1

    no_llm = llm()  # any call would fail: nothing is queued
    second = answer(pipeline(no_llm, cache), "top customers by revenue?")

    assert no_llm.calls == []
    assert second.sql == first.sql
    assert isinstance(second.cache, CacheHit) and second.cache.similarity == 1.0
    assert second.answer.from_llm is False  # the template's sentence
    assert second.usage is not None and second.usage.llm_calls == 0
    assert len(executor.queries) == 2  # the SQL ran again: today's rows


def test_the_reused_sql_is_checked_again_for_this_user(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")

    # This user may not read `customers`: the hit is dropped before it is shown (audit QM-03,
    # `_hit_is_visible`), the LLM writes SQL as usual, and the validator refuses each try.
    fresh = llm(TOP, TOP, TOP)
    with pytest.raises(UnsafeSqlError):
        pipeline(fresh, cache).ask("Top customers by revenue", allowed_tables=frozenset({"orders"}))
    assert len(fresh.calls) == 3


def test_a_visible_hit_that_fails_today_is_rewritten_without_using_a_try(
    executor: StubExecutor,
) -> None:
    # run_sql's own refusal (`cache_refused`): the hit is this user's to see, but running it
    # fails today (a column dropped since, say). The LLM writes fresh SQL, and the failed hit is
    # neither a failed try nor the answer.
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")
    executor.replies.append(db_error())  # the hit's run
    fresh = llm(IN_1997)
    reply = answer(pipeline(fresh, cache), "Top customers by revenue", summarize_answer=False)
    assert len(fresh.calls) == 1
    assert reply.cache is None and reply.failed_attempts == ()
    assert reply.sql == IN_1997.sql + " LIMIT 1001"


def test_an_entry_cached_before_the_cast_rule_is_refused_and_rewritten(
    executor: StubExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    # Audit task 4 made `::regclass` unsafe. An entry saved before it reads only allowed tables,
    # so it is visible, but the validator in run_sql refuses it: the LLM writes fresh SQL.
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")
    old_sql = "SELECT company_name::regclass FROM customers LIMIT 1001"
    cache.entries[0] = replace(cache.entries[0], sql=old_sql)
    fresh = llm(TOP)
    with caplog.at_level(logging.INFO, logger="querymind.agent.graph"):
        reply = answer(pipeline(fresh, cache), "Top customers by revenue", summarize_answer=False)
    assert "cached sql refused" in caplog.messages  # the hit was found, then refused
    assert len(fresh.calls) == 1
    assert reply.cache is None and reply.failed_attempts == ()
    assert all("regclass" not in q.sql for q in executor.queries)  # never ran


def test_a_follow_up_is_never_looked_up_nor_kept(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    p = pipeline(llm(TOP, "Two.", TOP, "Two again."), cache)
    answer(p, "Top customers by revenue", conversation_id="c1")
    follow_up = answer(p, "Top customers by revenue", conversation_id="c1")  # same words
    assert follow_up.cache is None  # its meaning may depend on the turn before
    assert len(cache.entries) == 1  # only the first question was kept


def test_an_answer_that_needed_a_repair_is_not_kept(executor: StubExecutor) -> None:
    executor.replies.append(db_error())
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, TOP, "Two."), cache), "Top customers by revenue")
    assert cache.entries == []


def test_a_follow_up_after_a_hit_still_sees_the_hit(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")
    later = llm(TOP)
    p = pipeline(later, cache)
    answer(p, "Top customers by revenue", conversation_id="c2", summarize_answer=False)
    answer(p, "only the first one", conversation_id="c2", summarize_answer=False)
    assert "SELECT company_name, revenue FROM customers" in later.calls[0].prompt


def test_the_cache_can_be_turned_off(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache, answer_cache=False), "Top customers by revenue")
    assert cache.entries == []


def test_the_reply_and_the_audit_line_say_what_a_hit_saved() -> None:
    result = AskResult.model_validate(
        {
            "question": "q",
            "sql": "SELECT 1",
            "explanation": "",
            "result": {
                "columns": ["n"],
                "rows": [[1]],
                "row_count": 1,
                "truncated": False,
                "duration_ms": 1,
            },
            "answer": {"text": "1.", "from_llm": False},
            "confidence": {"level": "high", "reasons": [], "points": 0},
            "cache": {"entry_id": "e1", "similarity": 0.97, "saved_usd": 0.0006},
        }
    )
    reply = AskResponse.from_result(result, conversation_id=uuid4())
    assert reply.cache is not None and reply.cache.saved_usd == 0.0006
    line = for_reply(reply, user=TEST_USER, conversation_id=uuid4(), started=0.0)
    assert line.detail == "answer cache: similarity 0.970, saved $0.000600"


def test_the_stream_reports_a_hit_s_sql_as_the_first_try(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")
    events = list(pipeline(llm(), cache).stream("Top customers by revenue"))

    tries = [e for e in events if isinstance(e, SqlEvent)]
    assert [(t.attempt, t.sql) for t in tries] == [(1, TOP.sql + " LIMIT 1001")]


# --- Audit QM-03: a hit is only shown to someone who may see it ---------------------------------

ORDERS_ONLY = SqlDraft(
    sql="SELECT count(*) AS n FROM orders", explanation="Orders.", tables_used=["orders"]
)


def test_a_hit_on_tables_this_user_cant_see_is_never_shown(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")  # may read customers

    own = llm(ORDERS_ONLY)
    events = list(
        pipeline(own, cache).stream(
            "Top customers by revenue",
            allowed_tables=frozenset({"orders"}),
            summarize_answer=False,
        )
    )

    # The stream never carries the cached SQL (it names `customers`): only the LLM's own.
    tries = [e.sql for e in events if isinstance(e, SqlEvent)]
    assert tries == [ORDERS_ONLY.sql]
    assert len(own.calls) == 1  # a miss for this user: the LLM wrote its SQL
    [finished] = [e for e in events if isinstance(e, Finished)]
    assert isinstance(finished.reply, AskResult) and finished.reply.cache is None
    # Their narrower answer didn't replace the entry.
    assert [e.sql for e in cache.entries] == [TOP.sql + " LIMIT 1001"]


def test_a_hit_on_tables_this_user_can_see_is_still_used(executor: StubExecutor) -> None:
    cache = MemoryAnswerCache()
    answer(pipeline(llm(TOP, "Two."), cache), "Top customers by revenue")
    no_llm = llm()
    reply = answer(
        pipeline(no_llm, cache),
        "Top customers by revenue",
        allowed_tables=frozenset({"customers", "orders"}),
    )
    assert reply.cache is not None and no_llm.calls == []


@pytest.mark.parametrize("connection", [None, uuid4()], ids=["demo", "saved database"])
def test_the_database_filter_is_one_an_index_can_serve(connection: UUID | None) -> None:
    # Audit QM-19: IS NOT DISTINCT FROM made every lookup read the whole cache (the integration
    # test EXPLAINs it). The demo database is NULL, so it gets IS NULL; a saved one gets `=`.
    expected = "connection_id IS NULL" if connection is None else "connection_id = %(connection)s"
    assert same_database(connection) == expected
    for similar in (False, True):
        query = candidates_query(connection, similar=similar)
        assert expected in query and "DISTINCT" not in query

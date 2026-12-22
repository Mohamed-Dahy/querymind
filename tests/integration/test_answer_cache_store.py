"""The answer cache in the real app database, with pgvector (9.2, cache/answer_cache.py).

Needs `data/setup_app_db.py` (CI runs it). Skipped when APP_DB_USER isn't set, like the other
app-storage tests. Each test uses its own schema tag, so tests never see each other's entries.
"""

from uuid import UUID, uuid4

import psycopg
import pytest

from querymind.cache.answer_cache import (
    CANDIDATES,
    CacheScope,
    PostgresAnswerCache,
    candidates_query,
)
from querymind.config import Settings
from querymind.llm.embeddings import DIMENSIONS
from querymind.semantic.index import to_vector

pytestmark = pytest.mark.integration

GERMANY = "SELECT company_name FROM customers WHERE country = 'Germany' LIMIT 1001"


@pytest.fixture
def cache(settings: Settings) -> PostgresAnswerCache:
    if not settings.history_enabled:
        pytest.skip("APP_DB_USER isn't set: no app storage (see .env.example)")
    return PostgresAnswerCache(settings.model_copy(update={"cache_similarity": 0.9}))


@pytest.fixture
def scope() -> CacheScope:
    return CacheScope(connection_id=None, schema_tag=f"test-{uuid4().hex[:12]}")


def vector(first: float, second: float) -> list[float]:
    """A 768-dimension vector pointing mostly along the first two axes."""
    return [first, second] + [0.0] * (DIMENSIONS - 2)


def test_the_same_question_is_found_again(cache: PostgresAnswerCache, scope: CacheScope) -> None:
    cache.store("Customers in Germany?", sql=GERMANY, tables=["customers"], scope=scope,
                embedding=None, cost_usd=0.0006)  # fmt: skip

    hit = cache.lookup("customers in germany", scope=scope, embedding=None)

    assert hit is not None
    assert (hit.sql, hit.tables, hit.similarity) == (GERMANY, ("customers",), 1.0)
    assert hit.source_cost_usd == pytest.approx(0.0006)


def test_a_paraphrase_is_found_by_its_embedding_and_the_guard(
    cache: PostgresAnswerCache, scope: CacheScope
) -> None:
    cache.store("Customers in Germany?", sql=GERMANY, tables=["customers"], scope=scope,
                embedding=vector(1.0, 0.0), cost_usd=None)  # fmt: skip

    near = vector(0.99, 0.14)
    hit = cache.lookup("Which customers are based in Germany", scope=scope, embedding=near)
    assert hit is not None and 0.9 < hit.similarity < 1.0
    assert cache.lookup("Which customers are based in France", scope=scope, embedding=near) is None


def test_another_database_or_schema_sees_nothing(
    cache: PostgresAnswerCache, scope: CacheScope
) -> None:
    cache.store("How many orders?", sql="SELECT count(*) FROM orders LIMIT 1001", tables=["orders"],
                scope=scope, embedding=None, cost_usd=None)  # fmt: skip

    other_tag = CacheScope(connection_id=None, schema_tag=scope.schema_tag + "x")
    assert cache.lookup("How many orders?", scope=other_tag, embedding=None) is None


def test_storing_a_question_again_replaces_it_and_a_delete_removes_it(
    cache: PostgresAnswerCache, scope: CacheScope
) -> None:
    for sql in ("SELECT 1 LIMIT 1001", "SELECT 2 LIMIT 1001"):
        cache.store("How many orders?", sql=sql, tables=[], scope=scope, embedding=None,
                    cost_usd=None)  # fmt: skip
    hit = cache.lookup("How many orders?", scope=scope, embedding=None)
    assert hit is not None and hit.sql == "SELECT 2 LIMIT 1001"

    cache.delete(hit.id)
    assert cache.lookup("How many orders?", scope=scope, embedding=None) is None


def test_a_scope_keeps_the_most_recently_used_entries_up_to_the_cap(
    settings: Settings, scope: CacheScope
) -> None:
    # Audit QM-19: at most CACHE_MAX_ENTRIES per scope; a reused entry counts as recent.
    if not settings.history_enabled:
        pytest.skip("APP_DB_USER isn't set: no app storage (see .env.example)")
    cache = PostgresAnswerCache(settings.model_copy(update={"cache_max_entries": 2}))
    for question in ("How many orders?", "How many customers?"):
        cache.store(question, sql=GERMANY, tables=[], scope=scope, embedding=None, cost_usd=None)
    assert cache.lookup("How many orders?", scope=scope, embedding=None) is not None  # reused
    cache.store("How many products?", sql=GERMANY, tables=[], scope=scope, embedding=None,
                cost_usd=None)  # fmt: skip

    kept = [
        q
        for q in ("How many orders?", "How many customers?", "How many products?")
        if cache.lookup(q, scope=scope, embedding=None) is not None
    ]
    assert kept == ["How many orders?", "How many products?"]
    other = CacheScope(connection_id=None, schema_tag=f"{scope.schema_tag}-other")
    assert cache.lookup("How many products?", scope=other, embedding=None) is None


def _plan(settings: Settings, query: str, params: dict[str, object]) -> str:
    with psycopg.connect(settings.admin_conninfo()) as admin:
        # Without a table scan to fall back on, the plan shows what an index can do for it.
        admin.execute("SET LOCAL enable_seqscan = off")
        rows = admin.execute(f"EXPLAIN {query}".encode(), params).fetchall()
        admin.rollback()
    return "\n".join(row[0] for row in rows)


@pytest.mark.parametrize("connection", [None, UUID(int=7)], ids=["demo", "saved database"])
def test_a_lookup_finds_its_database_through_the_index(
    cache: PostgresAnswerCache, settings: Settings, connection: UUID | None
) -> None:
    # Audit QM-19: `connection_id IS NOT DISTINCT FROM` can't be an index condition, so every
    # lookup read the whole cache. `IS NULL` / `=` are, on the UNIQUE constraint's index.
    params: dict[str, object] = {"connection": connection, "tag": "t", "ttl": 30, "norm": "q"}
    exact = _plan(settings, candidates_query(connection, similar=False), params)
    params |= {"vector": to_vector(vector(1.0, 0.0)), "limit": CANDIDATES}
    both = _plan(settings, candidates_query(connection, similar=True), params)

    conditions = [line for line in exact.splitlines() if "Index Cond" in line]
    assert any("connection_id" in line for line in conditions), exact
    assert "Seq Scan" not in both, both

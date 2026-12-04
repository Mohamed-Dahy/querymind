"""The answer cache in the real app database, with pgvector (9.2, cache/answer_cache.py).

Needs `data/setup_app_db.py` (CI runs it). Skipped when APP_DB_USER isn't set, like the other
app-storage tests. Each test uses its own schema tag, so tests never see each other's entries.
"""

from uuid import uuid4

import pytest

from querymind.cache.answer_cache import CacheScope, PostgresAnswerCache
from querymind.config import Settings
from querymind.llm.embeddings import DIMENSIONS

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

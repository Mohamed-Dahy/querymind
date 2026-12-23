"""Learned examples in the prompt (9.5): the asker's workspace's approved examples join the
few-shot examples, under the same rules (tables shown, at most FEW_SHOT_EXAMPLES). No DB, no LLM."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from querymind.agent.schemas import LearnedExample
from tests.unit.test_conversation import TOP, StubExecutor, pipeline_with
from tests.unit.test_conversation import executor as executor  # the fixture, re-exported

NOW = datetime(2026, 12, 4, tzinfo=UTC)


def learned(question: str, sql: str, tables: list[str]) -> LearnedExample:
    return LearnedExample(
        id=uuid4(), connection_id=None, question=question, sql=sql, tables=tables, created_at=NOW
    )


REVENUE = learned(
    "Best customers by revenue", "SELECT company_name FROM customers LIMIT 1001", ["customers"]
)
ORDERS = learned("Orders per day", "SELECT order_date FROM orders LIMIT 1001", ["orders"])


def finder(*examples: LearnedExample) -> Any:
    asked: list[tuple[str, int]] = []

    def find(question: str, limit: int) -> list[LearnedExample]:
        asked.append((question, limit))
        return list(examples)

    find.asked = asked  # type: ignore[attr-defined]
    return find


def test_a_learned_example_is_shown_to_the_llm(executor: StubExecutor) -> None:
    pipeline, llm = pipeline_with(TOP)
    find = finder(REVENUE)
    pipeline.ask("Top customers", summarize_answer=False, learned_examples=find)

    assert "Best customers by revenue" in llm.calls[0].prompt
    assert find.asked == [("Top customers", 3)]  # FEW_SHOT_EXAMPLES, the default


def test_an_example_on_a_table_this_user_can_t_see_is_left_out(executor: StubExecutor) -> None:
    pipeline, llm = pipeline_with(TOP)
    pipeline.ask(
        "Top customers",
        summarize_answer=False,
        allowed_tables=frozenset({"customers"}),
        learned_examples=finder(REVENUE, ORDERS),
    )
    assert "Best customers by revenue" in llm.calls[0].prompt
    assert "Orders per day" not in llm.calls[0].prompt


def test_a_failed_lookup_only_loses_the_learned_examples(executor: StubExecutor) -> None:
    pipeline, _ = pipeline_with(TOP)

    def broken(question: str, limit: int) -> list[LearnedExample]:
        raise RuntimeError("the app database is down")

    reply = pipeline.ask("Top customers", summarize_answer=False, learned_examples=broken)
    assert reply.sql  # type: ignore[union-attr]  # answered anyway

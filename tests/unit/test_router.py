"""Model routing (9.3): the rules, which model each step uses, and what the run costs.

Two fake models on the demo key: "small-model" and "strong-model", each with its own price, so
every assertion on cost also proves which model's tokens were counted. No database, no LLM.
"""

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import SecretStr

from querymind.agent.pipeline import Pipeline
from querymind.agent.router import route
from querymind.agent.schemas import AskResult, Turn
from querymind.config import Settings
from querymind.llm.factory import create_small_llm_provider
from querymind.llm.fake import FakeLLMProvider, FakeResponse
from querymind.llm.prices import Price, Prices
from tests.unit.test_conversation import TOP, StubExecutor, db_error
from tests.unit.test_conversation import executor as executor  # the fixture, re-exported

# --- The rules ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "How many customers are there?",
        "List the products in the Beverages category",
        "Total freight in 1997",
        "Which customers are in Berlin?",
    ],
)
def test_simple_lookups_counts_and_totals_are_easy(question: str) -> None:
    assert route(question, history=[], tables=["customers", "orders"]) == "easy"


@pytest.mark.parametrize(
    "question",
    [
        "Why did sales drop in March?",
        "Compare revenue in 1997 versus 1998",
        "Top 3 products in each category",
        "What share of orders shipped late?",
        "Revenue growth by quarter",
        "Customers who never placed an order",
        "What % of orders came from Germany?",
        "Average order value per customer",
    ],
)
def test_analysis_words_make_a_question_hard(question: str) -> None:
    assert route(question, history=[], tables=["orders"]) == "hard"


def test_a_follow_up_is_always_hard() -> None:
    earlier = Turn(question="Orders in 1997", kind="answer", sql="SELECT 1")
    assert route("now 1998", history=[earlier], tables=["orders"]) == "hard"


def test_more_than_two_tables_is_hard() -> None:
    assert route("Orders by customer", history=[], tables=["a", "b", "c"]) == "hard"


def test_a_long_question_is_hard() -> None:
    long = "Show me the names of all of the customers that we have in the database right now please"
    assert route(long, history=[], tables=["customers"]) == "hard"


def test_words_match_whole_not_inside_others() -> None:
    # "reach" contains "each", "shared" contains "share": neither is a hard word.
    assert route("Which customers can we reach?", history=[], tables=["customers"]) == "easy"
    assert route("List shared accounts", history=[], tables=["accounts"]) == "easy"


# --- Which model each step uses, and the cost -------------------------------------------------

PRICES = Prices.model_validate(
    {
        "checked": "2026-12-03",
        "models": {
            "fake / small-model": Price(input=1.0, output=1.0, source="test"),
            "fake / strong-model": Price(input=10.0, output=10.0, source="test"),
        },
    }
)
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
SMALL_CALL = 1000 * 1.0 / 1_000_000 * 2  # 1,000 in + 1,000 out at $1 a million each
STRONG_CALL = SMALL_CALL * 10


def models(
    small: list[FakeResponse], strong: list[FakeResponse]
) -> tuple[FakeLLMProvider, FakeLLMProvider]:
    return (
        FakeLLMProvider(small, model="small-model", usage=(1000, 1000)),
        FakeLLMProvider(strong, model="strong-model", usage=(1000, 1000)),
    )


def ask(
    question: str, small: FakeLLMProvider, strong: FakeLLMProvider, **options: Any
) -> AskResult:
    pipeline = Pipeline(
        llm=strong,
        small_llm=small,
        settings=Settings.model_validate(SETTINGS),
        connect=MagicMock(),
        prices=PRICES,
    )
    reply = pipeline.ask(question, **options)
    assert isinstance(reply, AskResult), reply
    return reply


def test_an_easy_question_runs_on_the_small_model_only(executor: StubExecutor) -> None:
    small, strong = models([TOP, "Two customers."], [])

    reply = ask("How many customers are there?", small, strong)

    assert len(small.calls) == 2  # the SQL and the summary
    assert strong.calls == []
    assert reply.usage is not None
    assert reply.usage.route == "easy"
    assert reply.usage.small_model == "small-model"
    assert reply.usage.model == "strong-model"  # the answer still names the main model
    assert reply.usage.cost_usd == pytest.approx(2 * SMALL_CALL)


def test_a_hard_question_writes_its_sql_on_the_strong_model(executor: StubExecutor) -> None:
    small, strong = models(["A summary."], [TOP])

    reply = ask("Compare revenue in each year", small, strong)

    assert len(strong.calls) == 1  # the SQL
    assert len(small.calls) == 1  # the summary is light work: always small
    assert reply.usage is not None and reply.usage.route == "hard"
    # Each model's tokens at its own price: one strong call + one small one.
    assert reply.usage.cost_usd == pytest.approx(STRONG_CALL + SMALL_CALL)


def test_a_repair_always_goes_to_the_strong_model(executor: StubExecutor) -> None:
    executor.replies.append(db_error())  # the small model's first query fails
    small, strong = models([TOP, "A summary."], [TOP])

    ask("How many customers are there?", small, strong)

    assert len(strong.calls) == 1
    assert "PostgreSQL returned an error" in strong.calls[0].prompt  # it was the repair


def test_a_workspace_s_own_key_is_never_routed(executor: StubExecutor) -> None:
    small, strong = models([], [])
    own = FakeLLMProvider([TOP, "Two."], model="their-model")

    reply = ask("How many customers are there?", small, strong, llm=own)

    assert len(own.calls) == 2
    assert small.calls == [] and strong.calls == []
    assert reply.usage is not None
    assert reply.usage.route is None and reply.usage.small_model is None


def test_without_a_small_model_nothing_is_routed(executor: StubExecutor) -> None:
    strong = FakeLLMProvider([TOP, "Two."], model="strong-model", usage=(1000, 1000))
    pipeline = Pipeline(
        llm=strong, settings=Settings.model_validate(SETTINGS), connect=MagicMock(), prices=PRICES
    )
    reply = pipeline.ask("How many customers are there?")
    assert isinstance(reply, AskResult)
    assert reply.usage is not None and reply.usage.route is None
    assert reply.usage.cost_usd == pytest.approx(2 * STRONG_CALL)


def test_one_unpriced_model_makes_the_cost_unknown(executor: StubExecutor) -> None:
    small = FakeLLMProvider(["A summary."], model="no-price", usage=(1000, 1000))
    strong = FakeLLMProvider([TOP], model="strong-model", usage=(1000, 1000))

    reply = ask("Compare revenue in each year", small, strong)

    assert reply.usage is not None and reply.usage.cost_usd is None  # never a partial sum


# --- Building the small model, and pricing eval runs --------------------------------------------


def test_the_small_model_is_the_same_provider_with_another_model() -> None:
    settings = Settings.model_validate(SETTINGS | {"router_small_model": "openai/gpt-oss-20b"})
    small = create_small_llm_provider(settings)
    assert small is not None
    assert (small.name, small.model) == ("groq", "openai/gpt-oss-20b")
    assert create_small_llm_provider(Settings.model_validate(SETTINGS)) is None


def test_an_eval_prices_each_llm_call_at_its_own_model_s_rate() -> None:
    from evals.run import AuditCapture

    capture = AuditCapture()
    for model, tokens in [("openai/gpt-oss-20b", 1_000_000), ("openai/gpt-oss-120b", 1_000_000)]:
        record = logging.LogRecord("querymind.llm.x", logging.INFO, "", 0, "llm call", None, None)
        record.provider, record.model = "groq", model
        record.input_tokens, record.output_tokens = tokens, 0
        capture.emit(record)

    # list prices (llm/prices.yaml): 20b $0.075, 120b $0.15 per million input tokens
    assert capture.last.cost_usd == pytest.approx(0.075 + 0.15)

    unknown = logging.LogRecord("querymind.llm.x", logging.INFO, "", 0, "llm call", None, None)
    unknown.provider, unknown.model, unknown.input_tokens, unknown.output_tokens = "x", "y", 1, 1
    capture.emit(unknown)
    assert capture.last.cost_usd is None

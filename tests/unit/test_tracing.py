"""Langfuse tracing (9.1) with a fake Langfuse client: what is sent, what never is, and that a
broken tracer can't fail a question. No network, no LLM."""

import threading
from typing import Any

import pytest
from opentelemetry import context as otel_context
from pydantic import SecretStr

from querymind.agent.schemas import AnswerSummary
from querymind.agent.state import AgentContext
from querymind.config import Settings
from querymind.llm import LLMProviderError
from querymind.llm.fake import FakeLLMProvider
from querymind.llm.tracing import HIDDEN, LangfuseTracer, NoTracer, make_tracer
from querymind.llm.usage import MeteredLLM, UsageMeter


class FakeObservation:
    """Records how it was started, updated and ended, and its children."""

    def __init__(self, started: dict[str, Any], *, fail_children: bool = False) -> None:
        self.started = started
        self.updates: dict[str, Any] = {}
        self.ended = False
        self.children: list[FakeObservation] = []
        self.trace_id = "abc123"
        self.context_at_start = otel_context.get_current()
        self.fail_children = fail_children

    def start_observation(self, **started: Any) -> "FakeObservation":
        if self.fail_children:
            raise RuntimeError("langfuse is down")
        child = FakeObservation(started)
        self.children.append(child)
        return child

    def update(self, **fields: Any) -> "FakeObservation":
        self.updates |= fields
        return self

    def end(self) -> "FakeObservation":
        self.ended = True
        return self


class FakeClient:
    def __init__(self, *, fail: bool = False, fail_children: bool = False) -> None:
        self.roots: list[FakeObservation] = []
        self.fail = fail
        self.fail_children = fail_children
        self.flushed = False

    def start_observation(self, **started: Any) -> FakeObservation:
        if self.fail:
            raise RuntimeError("langfuse is down")
        root = FakeObservation(started, fail_children=self.fail_children)
        self.roots.append(root)
        return root

    def flush(self) -> None:
        self.flushed = True


def tracer(client: FakeClient, project_id: str | None = "proj-1") -> LangfuseTracer:
    return LangfuseTracer(
        client,  # type: ignore[arg-type]
        base_url="https://cloud.langfuse.com/",
        project_id=project_id,
    )


def start(t: LangfuseTracer, *, private: bool = False) -> Any:
    return t.start(
        question="How many customers?",
        user_id="u-1",
        workspace_id="w-1",
        conversation_id="c-1",
        database="demo",
        private=private,
    )


def priced_llm(responses: list[Any]) -> FakeLLMProvider:
    """A fake that reports tokens, named like a priced model (llm/prices.yaml)."""
    llm = FakeLLMProvider(responses, usage=(1000, 100), model="openai/gpt-oss-120b")
    llm.name = "groq"
    return llm


# --- What a trace holds ---------------------------------------------------------------------


def test_each_call_is_a_generation_named_after_its_step_with_tokens_and_cost() -> None:
    client = FakeClient()
    run = start(tracer(client))
    meter = UsageMeter()
    llm = MeteredLLM(priced_llm(["SELECT 1"]), meter, trace=run).for_step("generate_sql")

    assert llm.generate_text("the prompt", system="be careful") == "SELECT 1"

    (root,) = client.roots
    (generation,) = root.children
    assert generation.started["name"] == "generate_sql"
    assert generation.started["as_type"] == "generation"
    assert generation.started["model"] == "openai/gpt-oss-120b"
    assert generation.started["input"] == [
        {"role": "system", "content": "be careful"},
        {"role": "user", "content": "the prompt"},
    ]
    assert generation.updates["output"] == "SELECT 1"
    assert generation.updates["usage_details"] == {"input": 1000, "output": 100}
    assert generation.updates["cost_details"]["total"] > 0
    assert generation.ended
    # The run's meter still adds up, as without tracing (5.8b).
    assert (meter.calls, meter.input_tokens, meter.output_tokens) == (1, 1000, 100)


def test_the_root_has_the_question_and_ends_with_the_answer_and_sql() -> None:
    client = FakeClient()
    run = start(tracer(client))
    run.end(outcome="answer", answer="There are 91.", sql="SELECT count(*) FROM customers")

    (root,) = client.roots
    assert root.started["input"] == "How many customers?"
    assert root.updates["output"] == {
        "outcome": "answer",
        "answer": "There are 91.",
        "sql": "SELECT count(*) FROM customers",
    }
    assert root.ended


def test_a_structured_reply_is_sent_as_its_json() -> None:
    client = FakeClient()
    llm = MeteredLLM(
        priced_llm([AnswerSummary(text="91.", from_llm=True)]),
        UsageMeter(),
        trace=start(tracer(client)),
    )

    llm.generate_structured("p", AnswerSummary)

    assert '"text":"91."' in client.roots[0].children[0].updates["output"]


# --- What is never sent -----------------------------------------------------------------------


def test_the_summary_prompt_holds_rows_so_it_is_never_sent() -> None:
    client = FakeClient()
    llm = MeteredLLM(priced_llm(["91 customers."]), UsageMeter(), trace=start(tracer(client)))

    llm.for_step("summarize").generate_text("rows: [[91]]")

    (generation,) = client.roots[0].children
    assert generation.started["input"] == HIDDEN
    assert generation.updates["output"] == "91 customers."  # the sentence is fine on the demo


def test_a_private_run_sends_numbers_only() -> None:
    client = FakeClient()
    run = start(tracer(client), private=True)
    llm = MeteredLLM(priced_llm(["SELECT secret"]), UsageMeter(), trace=run)

    llm.for_step("generate_sql").generate_text("schema of their database")
    run.end(outcome="answer", answer="their answer", sql="SELECT secret")

    (root,) = client.roots
    (generation,) = root.children
    assert root.started["input"] == HIDDEN
    assert root.updates["output"] == {"outcome": "answer"}
    assert generation.started["input"] == HIDDEN
    assert generation.updates["output"] == HIDDEN
    assert generation.updates["usage_details"] == {"input": 1000, "output": 100}


def test_a_failed_call_is_marked_with_its_error_type_only() -> None:
    client = FakeClient()
    meter = UsageMeter()
    failing = FakeLLMProvider([LLMProviderError("the vendor echoed: secret prompt")], usage=(30, 0))
    llm = MeteredLLM(failing, meter, trace=start(tracer(client)))

    with pytest.raises(LLMProviderError):
        llm.generate_text("p")

    (generation,) = client.roots[0].children
    assert generation.updates["level"] == "ERROR"
    assert generation.updates["status_message"] == "LLMProviderError"
    assert "secret" not in str(generation.updates)
    assert meter.calls == 1  # a failed call still counts


# --- Threads ------------------------------------------------------------------------------------


def test_a_call_from_another_thread_still_lands_in_the_trace_with_its_attributes() -> None:
    client = FakeClient()
    run = start(tracer(client))
    llm = MeteredLLM(priced_llm(["a"]), UsageMeter(), trace=run).for_step("generate_sql")

    worker = threading.Thread(target=lambda: llm.generate_text("p"))
    worker.start()
    worker.join()

    (generation,) = client.roots[0].children
    # The trace's attributes (user, conversation) were attached while the child was made.
    assert generation.context_at_start is run._attributes
    # ...and only then: the worker's context is back to what it was.
    assert otel_context.get_current() is not run._attributes


# --- Never failing a question -----------------------------------------------------------------


def test_langfuse_down_at_the_start_means_no_trace() -> None:
    assert start(tracer(FakeClient(fail=True))) is None


def test_langfuse_down_mid_run_lets_the_call_go_on_untraced() -> None:
    client = FakeClient(fail_children=True)
    llm = MeteredLLM(priced_llm(["SELECT 1"]), UsageMeter(), trace=start(tracer(client)))
    assert llm.generate_text("p") == "SELECT 1"


def test_ending_twice_is_harmless() -> None:
    client = FakeClient()
    run = start(tracer(client))
    run.end(outcome="answer")
    run.end(outcome="cancelled")
    assert client.roots[0].updates["output"] == {"outcome": "answer", "answer": None, "sql": None}


# --- Links, settings, shutdown -----------------------------------------------------------------


def test_the_link_needs_the_project_id() -> None:
    assert start(tracer(FakeClient())).url == (
        "https://cloud.langfuse.com/project/proj-1/traces/abc123"
    )
    assert start(tracer(FakeClient(), project_id=None)).url is None


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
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
    }
    return Settings.model_validate(values | overrides)


def test_without_both_keys_tracing_is_off() -> None:
    assert isinstance(make_tracer(settings()), NoTracer)
    assert isinstance(make_tracer(settings(langfuse_public_key="pk-lf-1")), NoTracer)
    assert NoTracer().start() is None


def test_with_both_keys_it_traces_in_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    made: dict[str, Any] = {}

    def fake_langfuse(**options: Any) -> FakeClient:
        made.update(options)
        return FakeClient()

    monkeypatch.setattr("langfuse.Langfuse", fake_langfuse)
    made_tracer = make_tracer(
        settings(langfuse_public_key="pk-lf-1", langfuse_secret_key=SecretStr("sk-lf-1"))
    )
    assert isinstance(made_tracer, LangfuseTracer)
    assert made["secret_key"] == "sk-lf-1"
    assert made["base_url"] == "https://cloud.langfuse.com"  # EU, the default


def test_shutdown_sends_what_is_buffered() -> None:
    client = FakeClient()
    tracer(client).shutdown()
    assert client.flushed


def test_the_agent_names_each_step_through_its_context() -> None:
    plain = FakeLLMProvider()
    context = AgentContext(llm=plain, settings=settings(), connect=lambda _: None)  # type: ignore[arg-type,return-value]
    assert context.llm_for("summarize") is plain  # an unwrapped LLM is used as it is

    metered = MeteredLLM(plain, UsageMeter())
    context = AgentContext(llm=metered, settings=settings(), connect=lambda _: None)  # type: ignore[arg-type,return-value]
    assert isinstance(context.llm_for("summarize"), MeteredLLM)


# --- In a real graph run, and through the API ---------------------------------------------------


def test_a_graph_run_traces_its_steps_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    from querymind.agent import graph as graph_module
    from querymind.agent.graph import build_graph
    from tests.unit.test_agent_graph import RESULT, START, answering_llm, context

    monkeypatch.setattr(graph_module, "execute_query", lambda conn, query, **_: RESULT)
    client = FakeClient()
    llm = MeteredLLM(answering_llm(), UsageMeter(), trace=start(tracer(client)))

    build_graph().invoke(START, context=context(llm))  # type: ignore[arg-type]

    assert [g.started["name"] for g in client.roots[0].children] == ["generate_sql", "summarize"]


class FakeRun:
    trace_id = "t-1"
    url = "https://cloud.langfuse.com/project/p/traces/t-1"

    def __init__(self) -> None:
        self.ended: list[str] = []

    def generation(self, **_: Any) -> Any:
        raise AssertionError("the fake pipeline makes no LLM call")

    def end(self, *, outcome: str, answer: str | None = None, sql: str | None = None) -> None:
        self.ended.append(outcome)


class FakeTracer:
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []
        self.run = FakeRun()

    def start(self, **options: Any) -> FakeRun:
        self.started.append(options)
        return self.run

    def shutdown(self) -> None:
        return None


def test_the_api_links_the_answer_to_its_trace_and_audits_its_id() -> None:
    from fastapi.testclient import TestClient

    from querymind.api.main import create_app
    from tests.auth_helpers import TEST_USER, signed_in
    from tests.unit.test_api import FakePipeline
    from tests.unit.test_api_audit import FakeAudit

    class TracedPipeline(FakePipeline):
        def __init__(self) -> None:
            super().__init__()
            self.traces: list[Any] = []

        def ask(self, question: str, *, trace: Any = None, **options: Any) -> Any:
            self.traces.append(trace)
            return super().ask(question, **options)

    pipeline, traces, audit = TracedPipeline(), FakeTracer(), FakeAudit()
    app = signed_in(create_app(pipeline=pipeline, tracer=traces, audit=audit))  # type: ignore[arg-type]
    with TestClient(app) as api:
        body = api.post("/ask", json={"question": "How many customers?"}).json()

    assert body["trace_url"] == FakeRun.url
    assert pipeline.traces == [traces.run]  # the run got the trace
    assert traces.run.ended == ["answer"]
    (started,) = traces.started
    assert started["user_id"] == str(TEST_USER.user_id)
    assert started["database"] == "demo"
    assert started["private"] is False  # the demo key on the demo database
    assert [line.trace_id for line in audit.lines] == ["t-1"]

"""Tracing every question's LLM calls in Langfuse (9.1), without sending data it mustn't see.

    tracer = make_tracer(settings)               # once, at startup (NoTracer without keys)
    trace = tracer.start(question=q, user_id=…, workspace_id=…, conversation_id=…, private=…)
    pipeline.stream(q, trace=trace, …)           # every LLM call becomes a generation
    trace.end(outcome="answer", answer=text)     # the route ends it; `trace.url` for the reply

One trace per question; inside it, one *generation* per LLM call, named after the agent step that
made it (`generate_sql`, `repair_sql`, `summarize`, `rewrite`, `rerank`), with its model, tokens,
latency and list-price cost. Langfuse shows them as a timeline: where the time and money went.

Two rules decide what leaves the app:
- **Never result rows.** The `summarize` prompt holds the first rows of the result
  (agent/summarizer.py), so that call's *input* is never sent, on any run.
- **Private runs send only numbers.** A run on the workspace's own key or own database (ADR 010)
  is the user's data: its question, prompts and outputs stay here; Langfuse gets the step names,
  tokens, cost and timing. Only demo-key runs on the demo database carry text.

Threads: the streaming route steps a run from several worker threads (ADR 018), so nothing here
relies on "the current span". The trace object is carried per run (like the usage meter), every
child is created from it explicitly, and the trace's attributes (user, conversation) are
re-attached around each child in whatever thread makes it. Tracing must never fail a question:
every call into Langfuse is wrapped, and a failure is logged once per kind and swallowed.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from opentelemetry import context as otel_context

from querymind.config import Settings

if TYPE_CHECKING:
    from langfuse import Langfuse

logger = logging.getLogger(__name__)

# Agent steps whose prompt holds result rows: their input is never sent (CLAUDE.md §8.5).
ROW_STEPS = frozenset({"summarize"})
HIDDEN = "[not sent]"  # what Langfuse shows instead of a text that stayed here


@dataclass(frozen=True)
class CallUsage:
    """What one LLM call spent: tokens and list price, None when unknown."""

    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None


class RunTrace(Protocol):
    """One question's trace. Every method is safe: it never raises."""

    @property
    def trace_id(self) -> str | None: ...

    @property
    def url(self) -> str | None: ...

    def generation(
        self,
        *,
        step: str,
        provider: str,
        model: str,
        prompt: str,
        system: str | None,
    ) -> "Generation": ...

    def end(self, *, outcome: str, answer: str | None = None, sql: str | None = None) -> None: ...


class Generation(Protocol):
    """One LLM call in progress: `done` with what came back, or `failed`."""

    def done(self, output: str, usage: CallUsage) -> None: ...

    def failed(self, error: BaseException, usage: CallUsage) -> None: ...


class Tracer(Protocol):
    """Starts one trace per question (or doesn't: NoTracer)."""

    def start(
        self,
        *,
        question: str,
        user_id: str,
        workspace_id: str,
        conversation_id: str,
        database: str,
        private: bool,
    ) -> RunTrace | None: ...

    def shutdown(self) -> None: ...


class NoTracer:
    """Tracing off (no LANGFUSE_* keys): no trace, no overhead."""

    def start(self, **_: Any) -> RunTrace | None:
        return None

    def shutdown(self) -> None:
        return None


class LangfuseTracer:
    """Traces in Langfuse. `client` is a `langfuse.Langfuse` (a fake in the tests)."""

    def __init__(self, client: "Langfuse", *, base_url: str, project_id: str | None) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._project_id = project_id

    def start(
        self,
        *,
        question: str,
        user_id: str,
        workspace_id: str,
        conversation_id: str,
        database: str,
        private: bool,
    ) -> RunTrace | None:
        from langfuse import propagate_attributes  # only imported when tracing is on

        try:
            # The trace's own attributes, captured once so every generation (made later, in other
            # threads) carries them too: Langfuse filters and adds up costs by user and session.
            with propagate_attributes(
                user_id=user_id,
                session_id=conversation_id,
                trace_name="ask",
                metadata={"workspace_id": workspace_id, "database": database},
                tags=["own key" if private else "demo"],
            ):
                root = self._client.start_observation(
                    name="ask", as_type="agent", input=HIDDEN if private else question
                )
                attributes = otel_context.get_current()
        except Exception:
            logger.warning("langfuse trace not started", exc_info=True)
            return None
        return _LangfuseRun(root, attributes, private=private, url=self._url(root.trace_id))

    def shutdown(self) -> None:
        """Send what's still buffered (called when the API stops)."""
        _safely(self._client.flush, "flush")

    def _url(self, trace_id: str) -> str | None:
        """A link to the trace, when the project id is known (only its members can open it)."""
        if not self._project_id:
            return None
        return f"{self._base_url}/project/{self._project_id}/traces/{trace_id}"


class _LangfuseRun:
    def __init__(
        self, root: Any, attributes: otel_context.Context, *, private: bool, url: str | None
    ):
        self._root = root
        self._attributes = attributes
        self._private = private
        self._url = url
        self._ended = False

    @property
    def trace_id(self) -> str | None:
        return str(self._root.trace_id)

    @property
    def url(self) -> str | None:
        return self._url

    def generation(
        self, *, step: str, provider: str, model: str, prompt: str, system: str | None
    ) -> Generation:
        sent = HIDDEN if self._private or step in ROW_STEPS else _prompt(prompt, system)
        try:
            with self._attached():
                observation = self._root.start_observation(
                    name=step,
                    as_type="generation",
                    model=model,
                    input=sent,
                    metadata={"provider": provider},
                )
        except Exception:
            logger.warning("langfuse generation not started", exc_info=True)
            return _NoGeneration()
        return _LangfuseGeneration(observation, private=self._private)

    def end(self, *, outcome: str, answer: str | None = None, sql: str | None = None) -> None:
        if self._ended:  # the stream's error path and its finally may both try
            return
        self._ended = True
        output: dict[str, Any] = {"outcome": outcome}
        if not self._private:
            output |= {"answer": answer, "sql": sql}
        _safely(lambda: self._root.update(output=output).end(), "trace end")

    @contextmanager
    def _attached(self) -> Iterator[None]:
        token = otel_context.attach(self._attributes)
        try:
            yield
        finally:
            otel_context.detach(token)


class _LangfuseGeneration:
    def __init__(self, observation: Any, *, private: bool) -> None:
        self._observation = observation
        self._private = private

    def done(self, output: str, usage: CallUsage) -> None:
        self._finish(usage, output=HIDDEN if self._private else output)

    def failed(self, error: BaseException, usage: CallUsage) -> None:
        # The error's type only: a vendor's message can echo the prompt.
        self._finish(usage, level="ERROR", status_message=type(error).__name__)

    def _finish(self, usage: CallUsage, **fields: Any) -> None:
        if usage.input_tokens is not None and usage.output_tokens is not None:
            fields["usage_details"] = {"input": usage.input_tokens, "output": usage.output_tokens}
        if usage.cost_usd is not None:
            fields["cost_details"] = {"total": usage.cost_usd}
        _safely(lambda: self._observation.update(**fields).end(), "generation end")


class _NoGeneration:
    """Stands in when Langfuse couldn't start one: the call goes on untraced."""

    def done(self, output: str, usage: CallUsage) -> None:
        return None

    def failed(self, error: BaseException, usage: CallUsage) -> None:
        return None


def make_tracer(settings: Settings) -> Tracer:
    """Langfuse when its keys are set, else NoTracer (CI, tests, a laptop without an account)."""
    public, secret = settings.langfuse_public_key, settings.langfuse_secret_key
    if public is None or secret is None:
        return NoTracer()
    from langfuse import Langfuse  # imported only when tracing is on

    client = Langfuse(
        public_key=public,
        secret_key=secret.get_secret_value(),
        base_url=settings.langfuse_host,
        environment=settings.langfuse_environment,
    )
    logger.info("langfuse tracing on", extra={"host": settings.langfuse_host})
    return LangfuseTracer(
        client, base_url=settings.langfuse_host, project_id=settings.langfuse_project_id
    )


def _prompt(prompt: str, system: str | None) -> list[dict[str, str]]:
    """The call as chat messages, the way Langfuse shows prompts."""
    messages = [{"role": "system", "content": system}] if system else []
    return [*messages, {"role": "user", "content": prompt}]


def _safely(action: Callable[[], object], what: str) -> None:
    try:
        action()
    except Exception:
        logger.warning("langfuse %s failed", what, exc_info=True)

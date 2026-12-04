"""What one run spent on the LLM (5.8b): its calls and their tokens, added up.

    meter = UsageMeter()
    llm = MeteredLLM(provider, meter)       # the run's LLM: every call is counted
    ...the run...
    meter.calls, meter.input_tokens, meter.output_tokens

One meter per run, handed to the run's LLM wrapper, so two questions answered at the same time
never add into each other (a shared counter, or one read from the logs, would mix them). A failed
call still counts: the provider adds what it knows before raising, because a reply that didn't
fit the schema was paid for too.

The same wrapper reports each call to the run's trace (9.1, llm/tracing.py), if there is one: each
call gets its own small meter, so its tokens are known on their own, then added to the run's.
`for_step("generate_sql")` names the agent step the calls are made for.
"""

import threading
from collections.abc import Callable

from pydantic import BaseModel

from querymind.llm.base import LLMProvider
from querymind.llm.prices import cost_usd, known_prices
from querymind.llm.tracing import CallUsage, RunTrace


class UsageMeter:
    """Calls and tokens, added up. Safe to use from several threads (LangGraph may run nodes
    side by side)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls = 0
        self._input = 0
        self._output = 0
        self._unknown = False  # a call whose provider didn't say its tokens
        # 9.3: the same, per (provider, model), when the caller says which model answered.
        self._models: dict[tuple[str, str], UsageMeter] = {}

    def add(
        self,
        input_tokens: int | None,
        output_tokens: int | None,
        *,
        model: tuple[str, str] | None = None,
    ) -> None:
        """One more call, with its tokens if the provider reported them, and which `model`
        (provider, model id) made it, if known."""
        with self._lock:
            self._calls += 1
            if input_tokens is None or output_tokens is None:
                self._unknown = True
            else:
                self._input += input_tokens
                self._output += output_tokens
            if model is not None:
                self._models.setdefault(model, UsageMeter()).add(input_tokens, output_tokens)

    def by_model(self) -> dict[tuple[str, str], "UsageMeter"]:
        """The calls of each (provider, model) that was named, for pricing each at its own rate."""
        with self._lock:
            return dict(self._models)

    @property
    def calls(self) -> int:
        return self._calls

    @property
    def input_tokens(self) -> int | None:
        """The total, or None if any call's tokens are unknown (a partial sum would mislead)."""
        return None if self._unknown else self._input

    @property
    def output_tokens(self) -> int | None:
        return None if self._unknown else self._output


class MeteredLLM(LLMProvider):
    """A provider whose every call is added to `meter` (and, with a `trace`, traced). Built per run
    around the run's LLM; the agent's nodes see an ordinary `LLMProvider`."""

    def __init__(
        self,
        inner: LLMProvider,
        meter: UsageMeter,
        *,
        trace: RunTrace | None = None,
        step: str = "llm",
    ) -> None:
        self.name = inner.name
        self.model = inner.model
        self._inner = inner
        self._meter = meter
        self._trace = trace
        self._step = step

    def for_step(self, step: str) -> "MeteredLLM":
        """The same LLM, its calls named after `step` in the trace."""
        return MeteredLLM(self._inner, self._meter, trace=self._trace, step=step)

    def generate_text(self, prompt: str, *, system: str | None = None) -> str:
        return self._call(
            prompt,
            system,
            lambda meter: self._inner.generate_text_metered(prompt, system=system, meter=meter),
        )

    def generate_structured[T: BaseModel](
        self, prompt: str, schema: type[T], *, system: str | None = None
    ) -> T:
        return self._call(
            prompt,
            system,
            lambda meter: self._inner.generate_structured_metered(
                prompt, schema, system=system, meter=meter
            ),
        )

    def _call[R](self, prompt: str, system: str | None, call: Callable[[UsageMeter], R]) -> R:
        """One call: counted on its own meter, then added to the run's under this model's name
        (9.3: a run can use two models), and traced."""
        generation = (
            self._trace.generation(
                step=self._step, provider=self.name, model=self.model, prompt=prompt, system=system
            )
            if self._trace is not None
            else None
        )
        own = UsageMeter()
        try:
            result = call(own)
        except BaseException as exc:
            if generation is not None:
                generation.failed(exc, self._spent(own))
            raise
        finally:
            self._meter.add(own.input_tokens, own.output_tokens, model=(self.name, self.model))
        if generation is not None:
            generation.done(_text(result), self._spent(own))
        return result

    def _spent(self, own: UsageMeter) -> CallUsage:
        """One call's tokens and list price (None when unknown, as for the whole run)."""
        tokens_in, tokens_out = own.input_tokens, own.output_tokens
        cost = cost_usd(known_prices(), self.name, self.model, tokens_in, tokens_out)
        return CallUsage(input_tokens=tokens_in, output_tokens=tokens_out, cost_usd=cost)


def _text(result: object) -> str:
    """What the call returned, as text for the trace (a structured reply as its JSON)."""
    return result.model_dump_json() if isinstance(result, BaseModel) else str(result)

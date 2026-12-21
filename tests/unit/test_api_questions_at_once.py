"""Questions running at the same time (audit QM-13): a cap per user and for the server, and a
health check that answers while every worker thread is busy."""

import inspect
import threading
import time
from typing import Any

import anyio.to_thread
import pytest
from httpx import Response

from querymind.api.ratelimit import AT_ONCE_RETRY_SECONDS, RateLimitedError
from querymind.api.routes import health
from tests.auth_helpers import OTHER_USER, TEST_USER
from tests.unit.test_api import FakePipeline
from tests.unit.test_api_ratelimit import BEARER, client, limits
from tests.unit.test_api_saving import FakePipeline as FakeStreamingPipeline

QUESTION = {"question": "Sales per month?"}


class SlowPipeline(FakePipeline):
    """Answers once `go` is set; `asking` is set as soon as a question arrives."""

    def __init__(self) -> None:
        super().__init__()
        self.asking = threading.Event()
        self.go = threading.Event()

    def ask(self, question: str, **options: Any) -> Any:
        self.asking.set()
        assert self.go.wait(10), "the test never let the question finish"
        return super().ask(question, **options)


def in_background(call: Any) -> tuple[threading.Thread, list[Response]]:
    replies: list[Response] = []
    thread = threading.Thread(target=lambda: replies.append(call()), daemon=True)
    thread.start()
    return thread, replies


# --- RateLimits.start_question / end_question ------------------------------------------------


def test_a_user_can_have_only_so_many_questions_running() -> None:
    caps = limits(questions_at_once_per_user=2)
    caps.start_question(TEST_USER.user_id)
    caps.start_question(TEST_USER.user_id)

    with pytest.raises(RateLimitedError) as refused:
        caps.start_question(TEST_USER.user_id)
    caps.start_question(OTHER_USER.user_id)  # someone else still has room

    assert refused.value.limit == "questions_at_once"
    assert refused.value.retry_after_seconds == AT_ONCE_RETRY_SECONDS
    caps.end_question(TEST_USER.user_id)
    caps.start_question(TEST_USER.user_id)  # one ended: room again


def test_the_server_has_a_total_for_everyone() -> None:
    caps = limits(questions_at_once_per_user=5, questions_at_once_total=2)
    caps.start_question(TEST_USER.user_id)
    caps.start_question(OTHER_USER.user_id)

    with pytest.raises(RateLimitedError) as refused:
        caps.start_question(TEST_USER.user_id)

    assert refused.value.limit == "questions_busy"
    caps.end_question(OTHER_USER.user_id)
    caps.start_question(TEST_USER.user_id)


# --- Over HTTP ---------------------------------------------------------------------------------


def test_a_second_question_while_the_first_runs_is_a_429() -> None:
    pipeline = SlowPipeline()
    with client(pipeline=pipeline, limits=limits(questions_at_once_per_user=1)) as api:
        first, replies = in_background(lambda: api.post("/ask", json=QUESTION, headers=BEARER))
        assert pipeline.asking.wait(5)

        second = api.post("/ask", json=QUESTION, headers=BEARER)
        stream = api.post("/ask/stream", json=QUESTION, headers=BEARER)
        pipeline.go.set()
        first.join(5)
        after = api.post("/ask", json=QUESTION, headers=BEARER)

    assert second.status_code == 429
    assert second.json()["limit"] == "questions_at_once"
    assert second.headers["Retry-After"] == str(AT_ONCE_RETRY_SECONDS)
    assert stream.status_code == 429  # a plain 429, before the stream starts
    assert replies[0].status_code == 200
    assert after.status_code == 200  # the first one's place was given back


@pytest.mark.parametrize(
    ("pipeline", "route"),
    [
        pytest.param(FakePipeline(), "/ask", id="answered"),
        pytest.param(FakePipeline(error=RuntimeError("boom")), "/ask", id="failed"),
        pytest.param(FakeStreamingPipeline(), "/ask/stream", id="streamed"),
    ],
)
def test_every_ended_question_gives_its_place_back(pipeline: Any, route: str) -> None:
    caps = limits(questions_per_minute=100, questions_at_once_per_user=1)
    with client(pipeline=pipeline, limits=caps) as api:
        statuses = [api.post(route, json=QUESTION, headers=BEARER).status_code for _ in range(3)]

    assert 429 not in statuses
    caps.start_question(TEST_USER.user_id)  # nothing is still held


def test_a_question_refused_by_another_limit_holds_no_place() -> None:
    caps = limits(questions_per_minute=1, questions_at_once_per_user=1)
    with client(pipeline=FakePipeline(), limits=caps) as api:
        api.post("/ask", json=QUESTION, headers=BEARER)
        refused = api.post("/ask", json=QUESTION, headers=BEARER)

    assert refused.json()["limit"] == "questions_minute"
    caps.start_question(TEST_USER.user_id)


def test_health_answers_while_every_worker_thread_is_busy() -> None:
    pipeline = SlowPipeline()
    with client(pipeline=pipeline, limits=limits()) as api:
        # One worker thread for the whole app, and a question holding it.
        api.portal.call(  # type: ignore[union-attr]
            lambda: setattr(anyio.to_thread.current_default_thread_limiter(), "total_tokens", 1)
        )
        first, _ = in_background(lambda: api.post("/ask", json=QUESTION, headers=BEARER))
        assert pipeline.asking.wait(5)

        started = time.monotonic()
        checker, checked = in_background(lambda: api.get("/health"))
        checker.join(3)
        pipeline.go.set()
        first.join(5)

    assert checked and checked[0].status_code == 200, "/health waited for a worker thread"
    assert time.monotonic() - started < 3
    assert inspect.iscoroutinefunction(health)  # runs on the event loop, not in a thread

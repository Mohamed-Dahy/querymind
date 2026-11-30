"""The scheduler's loop (8.1, scheduler/loop.py): one tick, with a fake clock. No sleep."""

import logging
from datetime import datetime

import pytest

from querymind.scheduler.loop import SchedulerLoop
from querymind.scheduler.runner import RunResult
from querymind.store.errors import StoreUnavailableError
from querymind.store.watches import Watch
from tests.watch_fakes import NOW, FakeWatches, a_watch


class FakeRunner:
    def __init__(self, crash_on: Watch | None = None) -> None:
        self.ran: list[tuple[Watch, datetime]] = []
        self.crash_on = crash_on

    def run(self, watch: Watch, now: datetime) -> RunResult:
        if watch is self.crash_on:
            raise RuntimeError("a bug")
        self.ran.append((watch, now))
        return RunResult(status="ok")


class DownStore:
    def claim_due(self, now: datetime) -> list[Watch]:
        raise StoreUnavailableError("Alerts aren't available right now.")


def test_a_tick_runs_every_due_watch_at_the_clock_s_time_even_after_a_crash() -> None:
    crashing, fine = a_watch(), a_watch()
    store, runner = FakeWatches(), FakeRunner(crash_on=crashing)
    store.due = [crashing, fine]

    claimed = SchedulerLoop(store, runner, clock=lambda: NOW).tick()

    assert claimed == 2
    assert runner.ran == [(fine, NOW)]  # the crash didn't stop the next one


def test_a_store_that_is_down_is_logged_once_not_every_minute(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loop = SchedulerLoop(DownStore(), FakeRunner(), clock=lambda: NOW)

    with caplog.at_level(logging.WARNING, logger="querymind.scheduler.loop"):
        assert loop.tick() == 0
        assert loop.tick() == 0

    assert len(caplog.records) == 1
    assert "setup_app_db.py" in caplog.records[0].getMessage()

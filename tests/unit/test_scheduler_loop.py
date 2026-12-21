"""The scheduler's loop (8.1, scheduler/loop.py): one tick, with a fake clock. No sleep."""

import asyncio
import logging
import threading
import time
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

    def give_back(self, watches: list[Watch], *, claimed_at: datetime) -> None:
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


# --- Stopping (audit QM-14) ---------------------------------------------------------------------


class StopsTheLoop(FakeRunner):
    """The server starts stopping while the first watch runs."""

    loop: SchedulerLoop

    def run(self, watch: Watch, now: datetime) -> RunResult:
        self.loop.stop()
        return super().run(watch, now)


def test_stopping_finishes_the_watch_running_and_gives_the_others_back() -> None:
    first, second, third = a_watch(), a_watch(), a_watch()
    store, runner = FakeWatches(), StopsTheLoop()
    store.due = [first, second, third]
    runner.loop = SchedulerLoop(store, runner, clock=lambda: NOW)

    runner.loop.tick()

    assert [watch for watch, _ in runner.ran] == [first]  # finished, not cut off
    assert store.given_back == [second, third]  # they run at the next start


def test_a_store_that_fails_to_take_them_back_doesn_t_stop_the_stop() -> None:
    class ClaimsThenDown(DownStore):
        def claim_due(self, now: datetime) -> list[Watch]:
            return [a_watch(), a_watch()]

    runner = StopsTheLoop()
    runner.loop = SchedulerLoop(ClaimsThenDown(), runner, clock=lambda: NOW)

    assert runner.loop.tick() == 2  # no exception


class Blocking(FakeRunner):
    def __init__(self) -> None:
        super().__init__()
        self.running = threading.Event()
        self.release = threading.Event()

    def run(self, watch: Watch, now: datetime) -> RunResult:
        self.running.set()
        assert self.release.wait(5)
        return super().run(watch, now)


def test_shutdown_waits_for_the_watch_running_before_the_pool_can_close() -> None:
    watch = a_watch()
    store, runner = FakeWatches(), Blocking()
    store.due = [watch]
    loop = SchedulerLoop(store, runner, clock=lambda: NOW, interval_seconds=3600)

    async def scenario() -> tuple[bool, bool]:
        task = asyncio.create_task(loop.run_forever())
        await asyncio.to_thread(runner.running.wait, 5)
        stopping = asyncio.create_task(loop.stop_and_wait(task, timeout=5))
        await asyncio.sleep(0.2)
        still_waiting = not stopping.done()  # the watch hasn't finished: shutdown waits
        runner.release.set()
        return still_waiting, await stopping

    still_waiting, ended = asyncio.run(scenario())

    assert still_waiting and ended
    assert runner.ran == [(watch, NOW)]  # its status and audit line were written in time


def test_stopping_during_the_sleep_ends_the_loop_at_once() -> None:
    loop = SchedulerLoop(FakeWatches(), FakeRunner(), clock=lambda: NOW, interval_seconds=3600)

    async def scenario() -> bool:
        task = asyncio.create_task(loop.run_forever())
        await asyncio.sleep(0.1)  # first tick done, now sleeping for an hour
        return await loop.stop_and_wait(task, timeout=2)

    started = time.monotonic()
    assert asyncio.run(scenario())
    assert time.monotonic() - started < 2


def test_a_watch_that_outlasts_the_wait_is_left_behind_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, runner = FakeWatches(), Blocking()
    store.due = [a_watch()]
    loop = SchedulerLoop(store, runner, clock=lambda: NOW, interval_seconds=3600)

    async def scenario() -> bool:
        task = asyncio.create_task(loop.run_forever())
        await asyncio.to_thread(runner.running.wait, 5)
        ended = await loop.stop_and_wait(task, timeout=0.2)
        runner.release.set()  # let the left-behind thread end, so asyncio.run can close
        return ended

    with caplog.at_level(logging.WARNING, logger="querymind.scheduler.loop"):
        ended = asyncio.run(scenario())

    assert not ended
    assert "still running a watch" in caplog.text

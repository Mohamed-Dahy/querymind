"""The scheduler's loop (8.1): every minute, take the due watches and run them.

    loop = SchedulerLoop(watch_store, runner)
    task = asyncio.create_task(loop.run_forever())   # api/main.py, at startup
    await loop.stop_and_wait(task, SHUTDOWN_WAIT_SECONDS)   # at shutdown, before the pool closes

Why our own loop and not APScheduler (ADR 030): the schedule lives in Postgres (`next_run_at`),
so it survives restarts, and `claim_due` (FOR UPDATE SKIP LOCKED) gives each due watch to one
loop only, so two API copies never run it twice. The loop itself is a few lines.

`tick` is the whole work of one wake-up, a plain function with the time passed in, so it is
tested with no real clock and no sleep. The database work blocks, so `run_forever` runs `tick` in
a worker thread (`asyncio.to_thread`) and the server keeps answering requests meanwhile.

Nothing here may stop the loop: a failing watch is logged and the next one runs; a store that
can't be read (the tables don't exist yet: `data/setup_app_db.py` not run) is logged once, not
every minute, until it works again.

Stopping (audit QM-14): `asyncio.to_thread` can't be cancelled, so cancelling the task used to
leave a tick running in its thread while the app closed the database pool under it: the watch
running then lost its status and audit line. Now `stop` asks the tick to finish the watch running
now and run no other; the watches it had claimed but not started are given back (their next run
as before the claim), and the app waits for the tick before it closes the pool.

The daily clean-up (audit QM-19, QM-20): after its watches, a tick deletes expired rows
(store/housekeeping.py) if the last clean-up was a day ago or more: at the first tick after a
start, then once a day. On every API copy (each delete is harmless twice). A failure waits for
the next day, like a success: it is logged, and the watches never wait for it.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Protocol

from querymind.scheduler.runner import RunResult
from querymind.store.errors import StoreError, StoreUnavailableError
from querymind.store.watches import Watch

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0
# How long shutdown waits for the watch running now. A run's database round trips are each
# capped (QM-12) and its email has a 10 s timeout; past this the app stops anyway.
SHUTDOWN_WAIT_SECONDS = 60.0
HOUSEKEEPING_EVERY = timedelta(days=1)


class ClaimsWatches(Protocol):
    def claim_due(self, now: datetime) -> list[Watch]: ...

    def give_back(self, watches: list[Watch], *, claimed_at: datetime) -> None: ...


class RunsWatches(Protocol):
    def run(self, watch: Watch, now: datetime) -> RunResult: ...


class CleansUp(Protocol):
    def run(self, *, stop: Callable[[], bool]) -> dict[str, int]: ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SchedulerLoop:
    """Wakes every `interval_seconds` and runs what is due."""

    def __init__(
        self,
        watches: ClaimsWatches,
        runner: RunsWatches,
        *,
        interval_seconds: float = INTERVAL_SECONDS,
        clock: Callable[[], datetime] = _utc_now,
        housekeeping: CleansUp | None = None,
    ) -> None:
        self._watches = watches
        self._runner = runner
        self._housekeeping = housekeeping
        self._next_clean_up: datetime | None = None  # None: at the first tick
        self._interval = interval_seconds
        self._clock = clock
        self._store_down = False  # warned already: say it once, not every minute
        self._stopping = threading.Event()  # read by the tick's thread
        self._wake: asyncio.Event | None = None  # ends the sleep at once (made in run_forever)

    def stop(self) -> None:
        """Run no new tick and no new watch; the watch running now finishes (audit QM-14)."""
        self._stopping.set()
        if self._wake is not None:
            self._wake.set()

    def tick(self) -> int:
        """One wake-up: claim the due watches and run each. Returns how many were claimed."""
        now = self._clock()
        try:
            due = self._watches.claim_due(now)
        except StoreUnavailableError:
            if not self._store_down:
                logger.warning(
                    "scheduler can't read the watches; alerts wait until it can "
                    "(run data/setup_app_db.py if the tables are new)"
                )
                self._store_down = True
            return 0
        if self._store_down:
            logger.info("scheduler can read the watches again")
            self._store_down = False
        for index, watch in enumerate(due):
            if self._stopping.is_set():
                self._give_back(due[index:], now)
                break
            try:
                result = self._runner.run(watch, now)
            except Exception:
                # A bug or an outage for this one watch: the others still run. Its next run is
                # already moved on (claim_due), so it doesn't fail again every minute.
                logger.exception("watch run crashed", extra={"watch_id": str(watch.id)})
                continue
            logger.info(
                "watch ran",
                extra={"watch_id": str(watch.id), "fired": result.fired, "failed": result.failed},
            )
        self._clean_up_if_due(now)
        return len(due)

    def _clean_up_if_due(self, now: datetime) -> None:
        if self._housekeeping is None or self._stopping.is_set():
            return
        if self._next_clean_up is not None and now < self._next_clean_up:
            return
        self._next_clean_up = now + HOUSEKEEPING_EVERY  # set first: a failure isn't retried
        try:
            deleted = self._housekeeping.run(stop=self._stopping.is_set)
        except StoreError:
            logger.warning("daily clean-up failed; it runs again tomorrow")
            return
        logger.info("daily clean-up done", extra={"deleted": deleted})

    def _give_back(self, watches: list[Watch], claimed_at: datetime) -> None:
        try:
            self._watches.give_back(watches, claimed_at=claimed_at)
        except StoreError:
            logger.warning("claimed watches not given back", extra={"count": len(watches)})
            return
        logger.info("stopping: claimed watches given back", extra={"count": len(watches)})

    async def run_forever(self) -> None:
        """Tick, sleep, repeat, until `stop`."""
        self._wake = asyncio.Event()
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # never let the loop die: the next tick tries again
                logger.exception("scheduler tick failed")
            if self._stopping.is_set():
                break
            with suppress(TimeoutError):  # the sleep; `stop` ends it early
                await asyncio.wait_for(self._wake.wait(), self._interval)

    async def stop_and_wait(self, task: asyncio.Task[None], timeout: float) -> bool:
        """`stop`, then wait for the tick running now (at most `timeout`). True if the loop ended
        in time. If not, the task is cancelled; its thread may still be running a watch."""
        self.stop()
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if done:
            return True
        logger.warning("scheduler still running a watch at shutdown", extra={"waited_s": timeout})
        task.cancel()
        return False

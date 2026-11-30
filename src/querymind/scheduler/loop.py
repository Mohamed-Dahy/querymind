"""The scheduler's loop (8.1): every minute, take the due watches and run them.

    loop = SchedulerLoop(watch_store, runner)
    task = asyncio.create_task(loop.run_forever())   # api/main.py, at startup
    task.cancel()                                     # at shutdown

Why our own loop and not APScheduler (ADR 030): the schedule lives in Postgres (`next_run_at`),
so it survives restarts, and `claim_due` (FOR UPDATE SKIP LOCKED) gives each due watch to one
loop only, so two API copies never run it twice. The loop itself is a few lines.

`tick` is the whole work of one wake-up, a plain function with the time passed in, so it is
tested with no real clock and no sleep. The database work blocks, so `run_forever` runs `tick` in
a worker thread (`asyncio.to_thread`) and the server keeps answering requests meanwhile.

Nothing here may stop the loop: a failing watch is logged and the next one runs; a store that
can't be read (the tables don't exist yet: `data/setup_app_db.py` not run) is logged once, not
every minute, until it works again.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from querymind.scheduler.runner import RunResult
from querymind.store.errors import StoreUnavailableError
from querymind.store.watches import Watch

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60.0


class ClaimsWatches(Protocol):
    def claim_due(self, now: datetime) -> list[Watch]: ...


class RunsWatches(Protocol):
    def run(self, watch: Watch, now: datetime) -> RunResult: ...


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
    ) -> None:
        self._watches = watches
        self._runner = runner
        self._interval = interval_seconds
        self._clock = clock
        self._store_down = False  # warned already: say it once, not every minute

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
        for watch in due:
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
        return len(due)

    async def run_forever(self) -> None:
        """Tick, sleep, repeat, until the task is cancelled (at shutdown)."""
        while True:
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # never let the loop die: the next tick tries again
                logger.exception("scheduler tick failed")
            await asyncio.sleep(self._interval)

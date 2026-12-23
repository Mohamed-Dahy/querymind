"""The daily clean-up (audit QM-19, QM-20): rows that can never be used again, deleted.

    Housekeeping(settings).run(stop=lambda: False)   # scheduler/loop.py, once a day
    # {"answer_cache": 12, "refresh_tokens": 340, "email_checks": 3}

Each kind of row grows with use and was only ever cleaned on the side, if at all:

- **answer_cache:** entries older than CACHE_TTL_DAYS (a lookup ignores them already). This used
  to be a DELETE on every store; once a day is enough, and stores get cheaper.
- **refresh_tokens:** one row per refresh (every 15 minutes of use), kept until a login cleans up
  that user's. A token that expired over a day ago can only ever be refused ("dead" or, once
  deleted, "unknown": the same 401), so reuse detection loses nothing.
- **email_checks:** links live 24 hours; the "5 links an hour" limit looks back one hour.

Deleted in batches of BATCH rows, each its own short transaction: the app role's statement
timeout is 5 s, and a first run may find a year of tokens. `stop` is asked between batches, so
shutting down never waits for a long clean-up (scheduler/loop.py, audit QM-14).
"""

import logging
from collections.abc import Callable

import psycopg

from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.store.errors import StoreUnavailableError

logger = logging.getLogger(__name__)

BATCH = 5000

# What can go, per table (`%(ttl)s` = CACHE_TTL_DAYS). Each list is read through an index: the
# indexes on created_at and (user_id, expires_at) come from data/setup_app_db.py (QM-19, QM-20).
_EXPIRED: dict[str, str] = {
    "answer_cache": "created_at < now() - make_interval(days => %(ttl)s)",
    "refresh_tokens": "expires_at < now() - interval '1 day'",
    "email_checks": "expires_at < now() - interval '1 day'",
}


class Housekeeping:
    """Deletes expired rows from the app's tables. One new connection per run."""

    def __init__(self, settings: Settings, *, connect: AppConnect = connect_app) -> None:
        self._settings = settings
        self._connect = connect

    def run(self, *, stop: Callable[[], bool]) -> dict[str, int]:
        """Delete every expired row (or until `stop()`). Returns how many went, per table.

        Raises:
            StoreUnavailableError: the database can't be reached or refused a delete.
        """
        deleted = dict.fromkeys(_EXPIRED, 0)
        params = {"ttl": self._settings.cache_ttl_days, "batch": BATCH}
        try:
            with self._connect(self._settings) as conn:
                for table, expired in _EXPIRED.items():
                    while not stop():
                        # ctid: the row's place on disk, so one query shape serves every table
                        # whatever its key. LIMIT keeps each statement short.
                        count = conn.execute(
                            f"""
                            DELETE FROM querymind_app.{table} WHERE ctid = ANY(ARRAY(
                                SELECT ctid FROM querymind_app.{table}
                                WHERE {expired} LIMIT %(batch)s
                            ))
                            """.encode(),
                            params,
                        ).rowcount
                        # Each batch its own transaction (the connection opens one per `with`):
                        # what is deleted stays deleted, and no lock is held across batches.
                        conn.commit()
                        deleted[table] += count
                        if count < BATCH:
                            break
        except (DatabaseUnavailableError, psycopg.Error) as exc:
            logger.warning("housekeeping failed", extra={"detail": str(exc), "deleted": deleted})
            raise StoreUnavailableError("The daily clean-up couldn't run.") from exc
        return deleted

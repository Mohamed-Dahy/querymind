"""Watches and the alerts inbox (8.1): what runs on a schedule, and what it found.

    store.add(NewWatch(...), owner=owner, now=now)   # at most MAX_WATCHES per user
    store.claim_due(now)          # the scheduler's loop: the watches due now, each taken once
    store.record_run(...)         # how a run went
    store.add_item(...)           # an alert or a report for the owner's inbox

A watch keeps an answer's **checked SQL**, frozen: every run re-runs it (no LLM), validated again
with the owner's permissions of that day (scheduler/runner.py). Like conversations, every read and
write is scoped by its owner: someone else's id is "not found", so ids can't be probed.

**Taking due watches once.** Several API copies may run the loop at once. `claim_due` locks the due
rows with `FOR UPDATE SKIP LOCKED` (a row another copy has locked is skipped, not waited for) and
moves their `next_run_at` forward in the same transaction. When it commits, no copy sees them as
due any more, so each run happens once. If the process dies during the run, that run is lost and
the next one happens on time: a missed report is better than one sent twice.

The inbox keeps words and a few numbers, never result rows (rows may hold personal data, as for
saved conversations).
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.scheduler.schedule import Schedule, next_run
from querymind.store.conversations import Owner
from querymind.store.errors import StoreUnavailableError, WatchLimitError, WatchNotFoundError

logger = logging.getLogger(__name__)

MAX_WATCHES = 10  # per user and workspace: each one runs a query on a schedule
INBOX_KEPT = 500  # per user and workspace; older items are deleted as new ones arrive
INBOX_SHOWN = 100  # the newest, for the inbox page
CLAIM_BATCH = 20  # watches taken per loop tick

WatchKind = Literal["alert", "report"]
ItemKind = Literal["anomaly", "report", "paused"]

_NOT_FOUND = "This watch doesn't exist."
_WATCH_COLUMNS = """
    id, user_id, workspace_id, connection_id, kind, name, question, sql, schedule, email,
    next_run_at, last_run_at, last_status, last_value, failures, paused_reason, created_at
"""
_ITEM_COLUMNS = "id, watch_id, kind, title, body, numbers, created_at, read_at"


class NewWatch(BaseModel):
    """A watch to save. The question and SQL come from a saved answer, never from the client."""

    model_config = ConfigDict(frozen=True)

    kind: WatchKind
    name: str = Field(min_length=1, max_length=100)
    question: str
    sql: str
    connection_id: UUID | None  # None = the demo database
    schedule: Schedule
    email: bool = False


class Watch(BaseModel):
    """A saved watch, with how its last run went."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    user_id: UUID
    workspace_id: UUID
    connection_id: UUID | None
    kind: WatchKind
    name: str
    question: str
    sql: str
    schedule: Schedule
    email: bool
    next_run_at: datetime
    last_run_at: datetime | None
    last_status: str | None
    last_value: float | None  # a report's number, for "since the last report"
    failures: int  # runs that failed in a row
    paused_reason: str | None  # set: the watch doesn't run until it is resumed
    created_at: datetime


class InboxItem(BaseModel):
    """One alert, report or notice in the owner's inbox."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    watch_id: UUID
    kind: ItemKind
    title: str
    body: str
    numbers: dict[str, Any]  # a few numbers (value, expected, z...), never rows
    created_at: datetime
    read_at: datetime | None


class WatchStore:
    """Reads and writes watches and the inbox. One new connection per call, like the others."""

    def __init__(self, settings: Settings, *, connect: AppConnect = connect_app) -> None:
        self._settings = settings
        self._connect = connect

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        """A connection for one transaction: committed at the end, rolled back on an error."""
        try:
            with self._connect(self._settings) as conn:
                yield conn
        except (DatabaseUnavailableError, psycopg.Error) as exc:
            logger.warning("watch store failed", extra={"detail": str(exc)})
            raise StoreUnavailableError("Alerts aren't available right now.") from exc

    # --- Watches ---

    def add(self, new: NewWatch, *, owner: Owner, now: datetime) -> Watch:
        """Save a watch; its first run is the schedule's next moment after `now`.

        Raises:
            WatchLimitError: the owner already has MAX_WATCHES here.
        """
        with self._transaction() as conn:
            # The user's row is locked first, so two adds at once can't both take the last place.
            conn.execute(
                "SELECT 1 FROM querymind_app.users WHERE id = %s FOR UPDATE", (owner.user_id,)
            )
            count = conn.execute(
                """
                SELECT count(*) FROM querymind_app.watches
                WHERE user_id = %s AND workspace_id = %s
                """,
                (owner.user_id, owner.workspace_id),
            ).fetchone()
            if count is not None and count[0] >= MAX_WATCHES:
                raise WatchLimitError(
                    f"You already have {MAX_WATCHES} watches. Delete one to add another."
                )
            saved = (
                conn.cursor(row_factory=class_row(Watch))
                .execute(
                    f"""
                    INSERT INTO querymind_app.watches
                        (user_id, workspace_id, connection_id, kind, name, question, sql,
                         schedule, email, next_run_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING {_WATCH_COLUMNS}
                    """.encode(),
                    (
                        owner.user_id,
                        owner.workspace_id,
                        new.connection_id,
                        new.kind,
                        new.name,
                        new.question,
                        new.sql,
                        Jsonb(new.schedule.model_dump()),
                        new.email,
                        next_run(new.schedule, now),
                    ),
                )
                .fetchone()
            )
        if saved is None:  # an INSERT with RETURNING always gives its row
            raise StoreUnavailableError("The watch wasn't saved.")
        return saved

    def watches(self, *, owner: Owner) -> list[Watch]:
        """This owner's watches here, oldest first (the order they were made)."""
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(Watch))
                .execute(
                    f"""
                    SELECT {_WATCH_COLUMNS} FROM querymind_app.watches
                    WHERE user_id = %s AND workspace_id = %s ORDER BY created_at, id
                    """.encode(),
                    (owner.user_id, owner.workspace_id),
                )
                .fetchall()
            )

    def get(self, watch_id: UUID, *, owner: Owner) -> Watch:
        """One of this owner's watches.

        Raises:
            WatchNotFoundError: no such id, or it is someone else's.
        """
        with self._transaction() as conn:
            found = (
                conn.cursor(row_factory=class_row(Watch))
                .execute(
                    f"""
                    SELECT {_WATCH_COLUMNS} FROM querymind_app.watches
                    WHERE id = %s AND user_id = %s AND workspace_id = %s
                    """.encode(),
                    (watch_id, owner.user_id, owner.workspace_id),
                )
                .fetchone()
            )
        if found is None:
            raise WatchNotFoundError(_NOT_FOUND)
        return found

    def remove(self, watch_id: UUID, *, owner: Owner) -> None:
        """Delete a watch and its inbox items. Already gone (or someone else's) is fine."""
        with self._transaction() as conn:
            conn.execute(
                """
                DELETE FROM querymind_app.watches
                WHERE id = %s AND user_id = %s AND workspace_id = %s
                """,
                (watch_id, owner.user_id, owner.workspace_id),
            )

    def resume(self, watch_id: UUID, *, owner: Owner, now: datetime) -> Watch:
        """Run a paused watch again from its next moment, with no failures counted.

        Raises:
            WatchNotFoundError: no such id, or it is someone else's.
        """
        watch = self.get(watch_id, owner=owner)
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE querymind_app.watches
                SET paused_reason = NULL, failures = 0, next_run_at = %s
                WHERE id = %s AND user_id = %s
                """,
                (next_run(watch.schedule, now), watch_id, owner.user_id),
            )
        return self.get(watch_id, owner=owner)

    def claim_due(self, now: datetime, *, limit: int = CLAIM_BATCH) -> list[Watch]:
        """The watches due at `now`, each given to one caller only (see the module docstring).
        They come back as they were before the claim; their next run is already moved on."""
        with self._transaction() as conn:
            due = (
                conn.cursor(row_factory=class_row(Watch))
                .execute(
                    f"""
                    SELECT {_WATCH_COLUMNS} FROM querymind_app.watches
                    WHERE paused_reason IS NULL AND next_run_at <= %s
                    ORDER BY next_run_at LIMIT %s
                    FOR UPDATE SKIP LOCKED
                    """.encode(),
                    (now, limit),
                )
                .fetchall()
            )
            with conn.cursor() as cursor:
                cursor.executemany(
                    "UPDATE querymind_app.watches SET next_run_at = %s WHERE id = %s",
                    [(next_run(watch.schedule, now), watch.id) for watch in due],
                )
        return due

    def give_back(self, watches: list[Watch], *, claimed_at: datetime) -> None:
        """Undo `claim_due` for watches that were claimed but not run (the server is stopping,
        audit QM-14): each one's next run goes back to what it was, so the next start runs it.
        Only if nothing changed it since (the user resumed or deleted it, another claim)."""
        if not watches:
            return
        with self._transaction() as conn, conn.cursor() as cursor:
            cursor.executemany(
                """
                UPDATE querymind_app.watches SET next_run_at = %s
                WHERE id = %s AND next_run_at = %s
                """,
                [
                    (watch.next_run_at, watch.id, next_run(watch.schedule, claimed_at))
                    for watch in watches
                ],
            )

    def record_run(
        self,
        watch_id: UUID,
        *,
        at: datetime,
        status: str,
        failures: int,
        value: float | None = None,
        paused_reason: str | None = None,
    ) -> None:
        """How a run went. `value` (a report's number) is kept only when there is one, so a
        failed run doesn't forget the last report's number."""
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE querymind_app.watches
                SET last_run_at = %s, last_status = %s, failures = %s,
                    last_value = COALESCE(%s, last_value), paused_reason = %s
                WHERE id = %s
                """,
                (at, status[:300], failures, value, paused_reason, watch_id),
            )

    # --- The inbox ---

    def add_item(
        self,
        watch: Watch,
        *,
        kind: ItemKind,
        title: str,
        body: str,
        numbers: dict[str, Any] | None = None,
    ) -> None:
        """Put an item in the watch owner's inbox, and drop items past the newest INBOX_KEPT."""
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO querymind_app.inbox
                    (watch_id, user_id, workspace_id, kind, title, body, numbers)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    watch.id,
                    watch.user_id,
                    watch.workspace_id,
                    kind,
                    title[:200],
                    body[:2000],
                    Jsonb(numbers or {}),
                ),
            )
            conn.execute(
                """
                DELETE FROM querymind_app.inbox WHERE id IN (
                    SELECT id FROM querymind_app.inbox
                    WHERE user_id = %s AND workspace_id = %s
                    ORDER BY created_at DESC, id OFFSET %s
                )
                """,
                (watch.user_id, watch.workspace_id, INBOX_KEPT),
            )

    def inbox(self, *, owner: Owner) -> tuple[list[InboxItem], int]:
        """The newest INBOX_SHOWN items, and how many of all items are unread."""
        with self._transaction() as conn:
            items = (
                conn.cursor(row_factory=class_row(InboxItem))
                .execute(
                    f"""
                    SELECT {_ITEM_COLUMNS} FROM querymind_app.inbox
                    WHERE user_id = %s AND workspace_id = %s
                    ORDER BY created_at DESC, id LIMIT %s
                    """.encode(),
                    (owner.user_id, owner.workspace_id, INBOX_SHOWN),
                )
                .fetchall()
            )
            unread = conn.execute(
                """
                SELECT count(*) FROM querymind_app.inbox
                WHERE user_id = %s AND workspace_id = %s AND read_at IS NULL
                """,
                (owner.user_id, owner.workspace_id),
            ).fetchone()
        return items, unread[0] if unread is not None else 0

    def mark_read(self, item_id: UUID | None, *, owner: Owner, at: datetime) -> None:
        """Mark one item read, or all of them (`item_id=None`). Already read, gone or someone
        else's is fine: nothing changes."""
        with self._transaction() as conn:
            conn.execute(
                """
                UPDATE querymind_app.inbox SET read_at = %s
                WHERE user_id = %s AND workspace_id = %s AND read_at IS NULL
                  AND (%s::uuid IS NULL OR id = %s::uuid)
                """,
                (at, owner.user_id, owner.workspace_id, item_id, item_id),
            )

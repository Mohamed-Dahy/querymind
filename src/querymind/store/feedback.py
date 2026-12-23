"""👍/👎 on answers, and the examples admins approve from them (9.5).

    feedback.rate(owner, conversation_id, n, rating=1, comment=None)    # the asker, on their turn
    feedback.for_review(workspace_id, rating=1, status="new")             # an admin's queue
    feedback.approve(workspace_id, feedback_id, reviewer=…, tables=[...]) # → a learned example
    feedback.examples_for(workspace_id, connection_id, "orders in 1997", limit=3)

A rating belongs to its turn and its user: rating again changes it, `unrate` removes it. Only an
admin of the same workspace sees the ratings and turns one into a **learned example**: the turn's
question and its SQL, copied here from the saved turn (never from the client). The agent then
shows the closest examples of its workspace and database to the LLM next to the YAML ones
(semantic/retrieval.py), found by Postgres full-text search on the question: no embedding call.
"""

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

from querymind.agent.schemas import LearnedExample
from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.store.conversations import Owner
from querymind.store.errors import (
    ConversationNotFoundError,
    FeedbackNotFoundError,
    FeedbackStateError,
    StoreUnavailableError,
)

logger = logging.getLogger(__name__)

Rating = Literal[1, -1]
Status = Literal["new", "approved", "dismissed"]
COMMENT_MAX = 500


class Feedback(BaseModel):
    """One rating, with the turn it is about (what a reviewer needs to judge it)."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    conversation_id: UUID
    n: int
    rating: int
    comment: str | None
    status: Status
    connection_id: UUID | None  # the database the answer ran on; None = the demo
    question: str
    sql: str | None
    created_at: datetime


_FEEDBACK = """
    SELECT f.id, f.conversation_id, f.n, f.rating, f.comment, f.status, f.connection_id,
           t.question, t.sql, f.created_at
    FROM querymind_app.feedback AS f
    JOIN querymind_app.turns AS t ON t.conversation_id = f.conversation_id AND t.n = f.n
"""


class FeedbackStore:
    """Reads and writes ratings and learned examples. One connection per call, like the others."""

    def __init__(self, settings: Settings, *, connect: AppConnect = connect_app) -> None:
        self._settings = settings
        self._connect = connect

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        try:
            with self._connect(self._settings) as conn:
                yield conn
        except (DatabaseUnavailableError, psycopg.Error) as exc:
            logger.warning("feedback store failed", extra={"detail": str(exc)})
            raise StoreUnavailableError("Feedback isn't available right now.") from exc

    # --- The asker ---

    def rate(
        self,
        owner: Owner,
        conversation_id: UUID,
        n: int,
        *,
        rating: Rating,
        comment: str | None,
        connection_id: UUID | None,
    ) -> Feedback:
        """Rate one of the owner's turns (the caller checked it is an answer). A new rating
        replaces theirs and goes back to the review queue.

        The rating goes in only if the conversation is this owner's, in this workspace (audit
        QM-05): the route checks that first, and this keeps it true for any other caller. So a
        rating always lands in its own workspace's review queue.

        Raises:
            ConversationNotFoundError: not this owner's conversation (nothing is saved).
        """
        with self._transaction() as conn:
            row = conn.execute(
                """
                INSERT INTO querymind_app.feedback
                    (conversation_id, n, user_id, workspace_id, connection_id, rating, comment)
                SELECT c.id, %(n)s, c.user_id, c.workspace_id, %(connection)s, %(rating)s,
                       %(comment)s
                FROM querymind_app.conversations AS c
                WHERE c.id = %(id)s AND c.user_id = %(user)s AND c.workspace_id = %(workspace)s
                ON CONFLICT (conversation_id, n, user_id) DO UPDATE
                SET rating = EXCLUDED.rating, comment = EXCLUDED.comment, status = 'new',
                    reviewed_by = NULL, created_at = now()
                RETURNING id
                """,
                {
                    "id": conversation_id,
                    "n": n,
                    "user": owner.user_id,
                    "workspace": owner.workspace_id,
                    "connection": connection_id,
                    "rating": rating,
                    "comment": (comment or None) and comment[:COMMENT_MAX],
                },
            ).fetchone()
            if row is None:  # the SELECT found no conversation of this owner
                raise ConversationNotFoundError("This conversation doesn't exist.")
            return self._one(conn, owner.workspace_id, row[0])

    def unrate(self, owner: Owner, conversation_id: UUID, n: int) -> None:
        """Take a rating back. Already gone (or not this owner's) is fine."""
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM querymind_app.feedback "
                "WHERE conversation_id = %s AND n = %s AND user_id = %s AND workspace_id = %s",
                (conversation_id, n, owner.user_id, owner.workspace_id),
            )

    def ratings(self, owner: Owner, conversation_id: UUID) -> dict[int, Feedback]:
        """The owner's ratings in one conversation, by turn number (to show the thumbs again)."""
        with self._transaction() as conn:
            rows = (
                conn.cursor(row_factory=class_row(Feedback))
                .execute(
                    _FEEDBACK
                    + " WHERE f.conversation_id = %s AND f.user_id = %s AND f.workspace_id = %s",
                    (conversation_id, owner.user_id, owner.workspace_id),
                )
                .fetchall()
            )
        return {row.n: row for row in rows}

    # --- The reviewer (an admin of the same workspace) ---

    def for_review(
        self,
        workspace_id: UUID,
        *,
        rating: Rating | None = None,
        status: Status | None = None,
        limit: int = 100,
    ) -> list[Feedback]:
        """The workspace's ratings, newest first, optionally only 👍/👎 or one status."""
        query = _FEEDBACK + " WHERE f.workspace_id = %s"
        params: list[object] = [workspace_id]
        if rating is not None:
            query += " AND f.rating = %s"
            params.append(rating)
        if status is not None:
            query += " AND f.status = %s"
            params.append(status)
        query += " ORDER BY f.created_at DESC LIMIT %s"
        params.append(limit)
        with self._transaction() as conn:
            return conn.cursor(row_factory=class_row(Feedback)).execute(query, params).fetchall()

    def get(self, workspace_id: UUID, feedback_id: UUID) -> Feedback:
        """One rating of this workspace.

        Raises:
            FeedbackNotFoundError: none with that id here (another workspace's reads the same).
        """
        with self._transaction() as conn:
            return self._one(conn, workspace_id, feedback_id)

    def approve(
        self,
        workspace_id: UUID,
        feedback_id: UUID,
        *,
        reviewer: UUID,
        sql: str,
        tables: Sequence[str],
    ) -> LearnedExample:
        """Turn a 👍 into a learned example. `sql` is the turn's SQL as validated again by the
        caller; the question is the turn's own.

        Raises:
            FeedbackNotFoundError: no such rating in this workspace.
            FeedbackStateError: it's a 👎 (a wrong answer is never an example).
        """
        with self._transaction() as conn:
            item = self._one(conn, workspace_id, feedback_id)
            if item.rating != 1:
                raise FeedbackStateError("Only an answer marked good can become an example.")
            conn.execute(
                "UPDATE querymind_app.feedback SET status = 'approved', reviewed_by = %s "
                "WHERE id = %s",
                (reviewer, feedback_id),
            )
            example = (
                conn.cursor(row_factory=class_row(LearnedExample))
                .execute(
                    """
                    INSERT INTO querymind_app.learned_examples
                        (workspace_id, connection_id, question, sql, tables, approved_by,
                         feedback_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (workspace_id, connection_id, md5(question)) DO UPDATE
                    SET sql = EXCLUDED.sql, tables = EXCLUDED.tables,
                        approved_by = EXCLUDED.approved_by, feedback_id = EXCLUDED.feedback_id,
                        created_at = now()
                    RETURNING id, connection_id, question, sql, tables, created_at
                    """,
                    (
                        workspace_id,
                        item.connection_id,
                        item.question,
                        sql,
                        list(tables),
                        reviewer,
                        feedback_id,
                    ),
                )
                .fetchone()
            )
            assert example is not None  # RETURNING always gives the row
            return example

    def dismiss(self, workspace_id: UUID, feedback_id: UUID, *, reviewer: UUID) -> Feedback:
        """Mark a rating reviewed with nothing to keep.

        Raises:
            FeedbackNotFoundError: no such rating in this workspace.
        """
        with self._transaction() as conn:
            self._one(conn, workspace_id, feedback_id)
            conn.execute(
                "UPDATE querymind_app.feedback SET status = 'dismissed', reviewed_by = %s "
                "WHERE id = %s",
                (reviewer, feedback_id),
            )
            return self._one(conn, workspace_id, feedback_id)

    # --- Learned examples ---

    def examples(self, workspace_id: UUID) -> list[LearnedExample]:
        """The workspace's learned examples, newest first (the admin's list)."""
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(LearnedExample))
                .execute(
                    """
                    SELECT id, connection_id, question, sql, tables, created_at
                    FROM querymind_app.learned_examples
                    WHERE workspace_id = %s ORDER BY created_at DESC
                    """,
                    (workspace_id,),
                )
                .fetchall()
            )

    def remove_example(self, workspace_id: UUID, example_id: UUID) -> LearnedExample | None:
        """Delete one; the deleted example, or None if there was none (already gone is fine)."""
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(LearnedExample))
                .execute(
                    """
                    DELETE FROM querymind_app.learned_examples
                    WHERE id = %s AND workspace_id = %s
                    RETURNING id, connection_id, question, sql, tables, created_at
                    """,
                    (example_id, workspace_id),
                )
                .fetchone()
            )

    def examples_for(
        self, workspace_id: UUID, connection_id: UUID | None, question: str, *, limit: int
    ) -> list[LearnedExample]:
        """The examples of this workspace and database closest to `question`, best first.

        Postgres full-text search: `words` holds each example's question as stemmed words, and
        the new question's words are OR-ed together, so sharing any word counts and sharing more
        ranks higher. Words like "the" or "how" are dropped by the English dictionary.
        """
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(LearnedExample))
                .execute(
                    """
                    WITH q AS (
                        SELECT replace(plainto_tsquery('english', %s)::text, '&', '|') AS text
                    )
                    SELECT e.id, e.connection_id, e.question, e.sql, e.tables, e.created_at
                    FROM querymind_app.learned_examples AS e, q
                    WHERE e.workspace_id = %s AND e.connection_id IS NOT DISTINCT FROM %s
                      AND q.text <> '' AND e.words @@ q.text::tsquery
                    ORDER BY ts_rank(e.words, q.text::tsquery) DESC, e.created_at DESC
                    LIMIT %s
                    """,
                    (question, workspace_id, connection_id, limit),
                )
                .fetchall()
            )

    def _one(self, conn: psycopg.Connection, workspace_id: UUID, feedback_id: UUID) -> Feedback:
        found = (
            conn.cursor(row_factory=class_row(Feedback))
            .execute(
                _FEEDBACK + " WHERE f.id = %s AND f.workspace_id = %s", (feedback_id, workspace_id)
            )
            .fetchone()
        )
        if found is None:
            raise FeedbackNotFoundError("No such rating in this workspace.")
        return found

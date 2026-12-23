"""Saved conversations, in their own schema, through their own database role.

    store = ConversationStore(settings)
    store.save_turn(conversation_id, question=..., kind="answer", sql=..., reply=..., trace=[...])
    store.get(conversation_id).turns

What is saved is the API's reply, without its result rows: they may hold personal data, so they are
removed here and the database refuses them too (a CHECK in data/setup_app_db.py). A re-run fetches
fresh rows instead. The answer text and the SQL are kept. For a user whose personal data is
masked (5.4) the answer was written from masked rows, and the SQL can't filter on a personal
column, so neither quotes a personal value; a re-run is masked again. An admin's turns, kept
unmasked, stay theirs: conversations are per user and workspace.

Every query has its parameters passed separately, so nothing a user typed can become SQL.

Since 5.1 every conversation and saved question has an owner (a user, in a workspace), and every
method takes the `Owner` asking: someone else's conversation reads as "doesn't exist", the same
404 as a wrong id, so ids can't be probed. The owner is both parts (audit QM-05): your own
conversation from another workspace is missing too, so someone removed from a workspace can't
read what they asked in it, and nothing saved in one workspace shows up in another. Rows saved
before logins have no owner and are seen by nobody until `data/setup_app_db.py --owner` gives
them to someone.
"""

import logging
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import psycopg
from psycopg.rows import class_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict

from querymind.agent.schemas import Clarification, Turn
from querymind.agent.state import MAX_HISTORY_TURNS
from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.store.errors import (
    ConversationNotFoundError,
    ConversationOtherDatabaseError,
    StoreError,
    StoreUnavailableError,
    TurnNotFoundError,
)

logger = logging.getLogger(__name__)

TITLE_LENGTH = 80  # a title is the first question, cut to fit the history list
MAX_SAVED_QUESTIONS = 200  # newest first; more than anyone scrolls through in a side rail
_NOT_FOUND = "This conversation doesn't exist."

_OTHER_DATABASE = (
    "This conversation is about another database. Start a new conversation to ask this one."
)

_SUMMARY_COLUMNS = """
    id, title, pinned, created_at, updated_at, connection_id,
    (SELECT count(*) FROM querymind_app.turns AS t WHERE t.conversation_id = c.id) AS turns
"""


class Owner(BaseModel):
    """Who a conversation belongs to: the logged-in user, in their current workspace."""

    model_config = ConfigDict(frozen=True)

    user_id: UUID
    workspace_id: UUID


class ConversationSummary(BaseModel):
    """One line of the history list."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    title: str
    pinned: bool
    created_at: datetime
    updated_at: datetime
    turns: int
    # Which database it is about (5.11): None = the demo, else one of the workspace's own.
    connection_id: UUID | None = None


class SavedTurn(BaseModel):
    """One question of a conversation and what came back, as it was saved."""

    model_config = ConfigDict(frozen=True)

    n: int
    question: str
    kind: Literal["answer", "clarification", "refusal"]
    sql: str | None
    reply: dict[str, Any]  # the API's reply, without `rows`
    trace: list[dict[str, Any]]  # the live events of that run; empty if it didn't stream
    created_at: datetime


class Conversation(ConversationSummary):
    """A conversation with its turns, oldest first."""

    saved_turns: list[SavedTurn]


class TableQuestion(BaseModel):
    """A saved question whose SQL read a certain table, and where to find it."""

    model_config = ConfigDict(frozen=True)

    conversation_id: UUID
    n: int
    question: str
    created_at: datetime


class SavedQuestion(BaseModel):
    """A question kept to ask again. Only its words: no answer, no SQL, no rows."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    question: str
    created_at: datetime


def title_from(question: str) -> str:
    """A short title from a question: its first line, cut at a word if it is long."""
    line = question.strip().splitlines()[0].strip() if question.strip() else "Untitled"
    if len(line) <= TITLE_LENGTH:
        return line
    cut = line[:TITLE_LENGTH].rsplit(" ", 1)[0]
    return f"{cut}…"


def like_pattern(text: str) -> str:
    """`text` found anywhere, with LIKE's own wildcards meaning themselves."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class ConversationStore:
    """Reads and writes saved conversations. One new connection per call, like the agent's."""

    def __init__(
        self,
        settings: Settings,
        *,
        connect: AppConnect = connect_app,
    ) -> None:
        self._settings = settings
        self._connect = connect

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        """A connection for one transaction: committed at the end, rolled back on an error."""
        try:
            with self._connect(self._settings) as conn:
                yield conn
        except (DatabaseUnavailableError, psycopg.Error) as exc:
            logger.warning("conversation store failed", extra={"detail": str(exc)})
            raise StoreUnavailableError("Saved conversations aren't available right now.") from exc

    def save_turn(
        self,
        conversation_id: UUID,
        *,
        owner: Owner,
        question: str,
        kind: Literal["answer", "clarification", "refusal"],
        sql: str | None,
        reply: Mapping[str, Any],
        trace: Sequence[Mapping[str, Any]] = (),
        connection_id: UUID | None = None,
    ) -> int:
        """Save one turn, creating the conversation on its first. Returns the turn's number.

        The upsert locks the conversation's row until this transaction ends. So when two saves of
        one conversation run at once the second waits, and then `MAX(n) + 1` sees the first one's
        turn: the numbers can't collide.

        `connection_id`: the database the turn ran on (None = the demo). A conversation keeps the
        database of its first turn.

        Raises:
            ConversationNotFoundError: the id is someone else's conversation (nothing is saved).
            ConversationOtherDatabaseError: the conversation is about another database (two first
                turns raced with different databases: the second one isn't saved).
        """
        without_rows = {key: value for key, value in reply.items() if key != "rows"}
        with self._transaction() as conn:
            # The WHERE makes the update (and so RETURNING) skip someone else's conversation, and
            # one about another database (IS NOT DISTINCT FROM: NULL, the demo, equals NULL).
            mine = conn.execute(
                """
                INSERT INTO querymind_app.conversations
                    (id, title, user_id, workspace_id, connection_id)
                VALUES (%(id)s, %(title)s, %(user)s, %(workspace)s, %(connection)s)
                ON CONFLICT (id) DO UPDATE SET updated_at = now()
                WHERE conversations.user_id = %(user)s
                  AND conversations.workspace_id = %(workspace)s
                  AND conversations.connection_id IS NOT DISTINCT FROM %(connection)s
                RETURNING id
                """,
                {
                    "id": conversation_id,
                    "title": title_from(question),
                    "user": owner.user_id,
                    "workspace": owner.workspace_id,
                    "connection": connection_id,
                },
            ).fetchone()
            if mine is None:
                place = conn.execute(
                    "SELECT user_id, workspace_id FROM querymind_app.conversations WHERE id = %s",
                    (conversation_id,),
                ).fetchone()
                if place is not None and _is_owner(place, owner):
                    raise ConversationOtherDatabaseError(_OTHER_DATABASE)
                raise ConversationNotFoundError(_NOT_FOUND)
            row = conn.execute(
                """
                INSERT INTO querymind_app.turns
                    (conversation_id, n, question, kind, sql, reply, trace)
                SELECT %(id)s, COALESCE(MAX(n), 0) + 1, %(question)s, %(kind)s, %(sql)s,
                       %(reply)s, %(trace)s
                FROM querymind_app.turns WHERE conversation_id = %(id)s
                RETURNING n
                """,
                {
                    "id": conversation_id,
                    "question": question,
                    "kind": kind,
                    "sql": sql,
                    "reply": Jsonb(without_rows),
                    "trace": Jsonb(list(trace)),
                },
            ).fetchone()
        if row is None:  # INSERT … SELECT with an aggregate always makes one row
            raise StoreUnavailableError("The turn wasn't saved.")
        number: int = row[0]
        return number

    def list_conversations(
        self, *, owner: Owner, search: str | None = None, limit: int = 50, offset: int = 0
    ) -> tuple[list[ConversationSummary], bool]:
        """Conversations, pinned first, then the most recent, and whether there are more.

        `search` looks in the titles and in every question.
        """
        query = f"""
            SELECT {_SUMMARY_COLUMNS}
            FROM querymind_app.conversations AS c
            WHERE c.user_id = %(user)s AND c.workspace_id = %(workspace)s AND (
                %(search)s::text IS NULL
                OR c.title ILIKE %(like)s ESCAPE '\\'
                OR EXISTS (
                    SELECT 1 FROM querymind_app.turns AS t
                    WHERE t.conversation_id = c.id AND t.question ILIKE %(like)s ESCAPE '\\'
                )
            )
            ORDER BY c.pinned DESC, c.updated_at DESC, c.id
            LIMIT %(limit)s OFFSET %(offset)s
        """
        with self._transaction() as conn:
            found = (
                conn.cursor(row_factory=class_row(ConversationSummary))
                .execute(
                    query.encode(),
                    {
                        "user": owner.user_id,
                        "workspace": owner.workspace_id,
                        "search": search,
                        "like": like_pattern(search or ""),
                        "limit": limit + 1,  # one extra says whether another page exists
                        "offset": offset,
                    },
                )
                .fetchall()
            )
        return found[:limit], len(found) > limit

    def get(self, conversation_id: UUID, *, owner: Owner) -> Conversation:
        """One conversation with all its turns.

        Raises:
            ConversationNotFoundError: no conversation of this owner has this id.
        """
        with self._transaction() as conn:
            summary = self._summary(conn, conversation_id, owner)
            turns = self._turns(conn, conversation_id)
        return Conversation(**summary.model_dump(), saved_turns=turns)

    def get_turn(self, conversation_id: UUID, n: int, *, owner: Owner) -> SavedTurn:
        """One turn of a conversation.

        Raises:
            ConversationNotFoundError: no conversation of this owner has this id.
            TurnNotFoundError: the conversation has no turn with this number.
        """
        with self._transaction() as conn:
            self._summary(conn, conversation_id, owner)
            found = (
                conn.cursor(row_factory=class_row(SavedTurn))
                .execute(
                    """
                    SELECT n, question, kind, sql, reply, trace, created_at
                    FROM querymind_app.turns WHERE conversation_id = %s AND n = %s
                    """,
                    (conversation_id, n),
                )
                .fetchone()
            )
        if found is None:
            raise TurnNotFoundError("This turn doesn't exist.")
        return found

    def database_of(self, conversation_id: UUID, *, owner: Owner) -> tuple[bool, UUID | None]:
        """Whether this owner's conversation exists yet, and its database (None = the demo).

        A new id gives (False, None). The routes use it to send a follow-up to its own database.

        Raises:
            ConversationNotFoundError: the id is someone else's conversation, or an unowned one.
        """
        with self._transaction() as conn:
            found = conn.execute(
                """
                SELECT user_id, workspace_id, connection_id FROM querymind_app.conversations
                WHERE id = %s
                """,
                (conversation_id,),
            ).fetchone()
        # Only an id with no row at all is new. Someone else's conversation, or yours from another
        # workspace, must raise: taken as new, the agent would load its turns as memory.
        if found is None:
            return False, None
        if not _is_owner(found, owner):
            raise ConversationNotFoundError(_NOT_FOUND)
        return True, found[2]

    def check_owner(self, conversation_id: UUID, *, owner: Owner) -> None:
        """Fine if the id is this owner's conversation or no conversation yet (a new one).

        The routes call it before a follow-up runs, so the agent never loads someone else's turns.

        Raises:
            ConversationNotFoundError: the id is someone else's conversation, or an unowned one.
        """
        with self._transaction() as conn:
            found = conn.execute(
                "SELECT user_id, workspace_id FROM querymind_app.conversations WHERE id = %s",
                (conversation_id,),
            ).fetchone()
        if found is not None and not _is_owner(found, owner):
            raise ConversationNotFoundError(_NOT_FOUND)

    def recent_turns(self, conversation_id: UUID, *, limit: int) -> list[SavedTurn]:
        """The last `limit` turns, oldest first; none if the conversation doesn't exist.

        Not scoped to an owner: the agent's memory (`load_history`) calls it, after the route has
        checked the owner with `check_owner`.
        """
        with self._transaction() as conn:
            return self._turns(conn, conversation_id)[-limit:]

    def update(
        self,
        conversation_id: UUID,
        *,
        owner: Owner,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> ConversationSummary:
        """Rename or pin a conversation. `updated_at` stays: this isn't new activity in it.

        Raises:
            ConversationNotFoundError: no conversation of this owner has this id.
        """
        query = f"""
            UPDATE querymind_app.conversations AS c
            SET title = COALESCE(%(title)s, title), pinned = COALESCE(%(pinned)s, pinned)
            WHERE id = %(id)s AND user_id = %(user)s AND workspace_id = %(workspace)s
            RETURNING {_SUMMARY_COLUMNS}
        """
        with self._transaction() as conn:
            found = (
                conn.cursor(row_factory=class_row(ConversationSummary))
                .execute(
                    query.encode(),
                    {
                        "id": conversation_id,
                        "user": owner.user_id,
                        "workspace": owner.workspace_id,
                        "title": title,
                        "pinned": pinned,
                    },
                )
                .fetchone()
            )
        if found is None:
            raise ConversationNotFoundError(_NOT_FOUND)
        return found

    def delete(self, conversation_id: UUID, *, owner: Owner) -> None:
        """Delete a conversation and its turns for good.

        Raises:
            ConversationNotFoundError: no conversation of this owner has this id.
        """
        with self._transaction() as conn:
            deleted = conn.execute(
                """
                DELETE FROM querymind_app.conversations
                WHERE id = %s AND user_id = %s AND workspace_id = %s
                RETURNING id
                """,
                (conversation_id, owner.user_id, owner.workspace_id),
            ).fetchone()
        if deleted is None:
            raise ConversationNotFoundError(_NOT_FOUND)

    def recent_questions_using(
        self, table: str, *, owner: Owner, limit: int, connection_id: UUID | None = None
    ) -> list[TableQuestion]:
        """The newest saved questions whose SQL read `table` on this database (None = the demo):
        a saved database's `customers` is not the demo's. Older turns have no `tables_used`.

        `?` asks whether a JSON array has that string. The table name is a parameter like any other.
        """
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(TableQuestion))
                .execute(
                    """
                    SELECT t.conversation_id, t.n, t.question, t.created_at
                    FROM querymind_app.turns AS t
                    JOIN querymind_app.conversations AS c ON c.id = t.conversation_id
                    WHERE c.user_id = %s AND c.workspace_id = %s
                      AND t.reply->'tables_used' ? %s
                      AND c.connection_id IS NOT DISTINCT FROM %s
                    ORDER BY t.created_at DESC, t.conversation_id, t.n LIMIT %s
                    """,
                    (owner.user_id, owner.workspace_id, table, connection_id, limit),
                )
                .fetchall()
            )

    def list_saved_questions(self, *, owner: Owner) -> list[SavedQuestion]:
        """This owner's saved questions, newest first."""
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(SavedQuestion))
                .execute(
                    """
                    SELECT id, question, created_at FROM querymind_app.saved_questions
                    WHERE user_id = %s AND workspace_id = %s
                    ORDER BY created_at DESC, id LIMIT %s
                    """,
                    (owner.user_id, owner.workspace_id, MAX_SAVED_QUESTIONS),
                )
                .fetchall()
            )

    def add_saved_question(self, question: str, *, owner: Owner) -> SavedQuestion:
        """Save a question. The same words saved twice by one owner (user and workspace) stay one
        row, with its first date.

        `DO UPDATE` changes nothing here, but unlike `DO NOTHING` it returns the row that exists.
        """
        with self._transaction() as conn:
            found = (
                conn.cursor(row_factory=class_row(SavedQuestion))
                .execute(
                    """
                    INSERT INTO querymind_app.saved_questions (question, user_id, workspace_id)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id, workspace_id, md5(question))
                    DO UPDATE SET question = EXCLUDED.question
                    RETURNING id, question, created_at
                    """,
                    (question, owner.user_id, owner.workspace_id),
                )
                .fetchone()
            )
        if found is None:  # an upsert with RETURNING always gives its row
            raise StoreUnavailableError("The question wasn't saved.")
        return found

    def remove_saved_question(self, saved_id: UUID, *, owner: Owner) -> None:
        """Remove a saved question. Already gone (or someone else's) is fine: nothing to remove."""
        with self._transaction() as conn:
            conn.execute(
                """
                DELETE FROM querymind_app.saved_questions
                WHERE id = %s AND user_id = %s AND workspace_id = %s
                """,
                (saved_id, owner.user_id, owner.workspace_id),
            )

    def _summary(
        self, conn: psycopg.Connection, conversation_id: UUID, owner: Owner
    ) -> ConversationSummary:
        query = f"""
            SELECT {_SUMMARY_COLUMNS} FROM querymind_app.conversations AS c
            WHERE id = %s AND user_id = %s AND workspace_id = %s
        """
        found = (
            conn.cursor(row_factory=class_row(ConversationSummary))
            .execute(query.encode(), (conversation_id, owner.user_id, owner.workspace_id))
            .fetchone()
        )
        if found is None:
            raise ConversationNotFoundError(_NOT_FOUND)
        return found

    def _turns(self, conn: psycopg.Connection, conversation_id: UUID) -> list[SavedTurn]:
        return (
            conn.cursor(row_factory=class_row(SavedTurn))
            .execute(
                """
                SELECT n, question, kind, sql, reply, trace, created_at
                FROM querymind_app.turns WHERE conversation_id = %s ORDER BY n
                """,
                (conversation_id,),
            )
            .fetchall()
        )


def _is_owner(row: Sequence[Any], owner: Owner) -> bool:
    """Whether a row that starts (user_id, workspace_id) is this owner's: both parts must match."""
    return bool(row[0] == owner.user_id and row[1] == owner.workspace_id)


def turn_from_saved(saved: SavedTurn) -> Turn:
    """What the agent's memory holds about a saved turn: the same as `turn_from` for a live one."""
    reply = saved.reply
    match saved.kind:
        case "answer":
            return Turn(
                question=saved.question,
                kind="answer",
                sql=saved.sql,
                columns=reply["columns"],
                row_count=reply["row_count"],
            )
        case "clarification":
            asked = Clarification(question=reply["clarifying_question"], options=reply["options"])
            return Turn(question=saved.question, kind="clarification", reply=asked.memory_text())
        case "refusal":
            return Turn(question=saved.question, kind="refusal", reply=reply["message"])


def load_history(store: ConversationStore, conversation_id: str) -> list[Turn]:
    """A conversation's last turns as the agent's memory. If the store fails, no memory.

    A follow-up may then read less well, but the question is still answered.
    """
    try:
        turns = store.recent_turns(UUID(conversation_id), limit=MAX_HISTORY_TURNS)
    except StoreError:
        return []
    return [turn_from_saved(turn) for turn in turns]


def create_store(
    settings: Settings, *, connect: AppConnect = connect_app
) -> ConversationStore | None:
    """The store, or None when APP_DB_USER isn't set: history is then simply off."""
    return ConversationStore(settings, connect=connect) if settings.history_enabled else None

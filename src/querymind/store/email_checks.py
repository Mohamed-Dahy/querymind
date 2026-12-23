"""The email check (8.3): an address gets alerts only after its owner opened a link sent to it.

    store.start(user_id, email, token_hash, now=now)   # at most MAX_PER_HOUR links an hour
    store.confirm(user_id, token_hash, now=now)        # the link was opened: the address is checked
    store.checked(user_id)                             # when it was checked, or None

Why: sign-up is open and doesn't check addresses. Without this, anyone could sign up as
someone else's address and have QueryMind email them a report every hour: our server would be
sending unwanted mail, and the real owner of the address never agreed to it.

Only a SHA-256 hash of each link's token is stored (as for refresh tokens): someone who reads the
table can't open a link. A link works once, for its own user, until it expires. The hourly limit is
counted here, in the database, so it holds across several API copies and restarts.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import UUID

import psycopg

from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.store.errors import (
    EmailCheckInvalidError,
    EmailCheckLimitError,
    StoreUnavailableError,
)

logger = logging.getLogger(__name__)

LINK_LIFETIME = timedelta(hours=24)
MAX_PER_HOUR = 3  # links one user may ask for in an hour: each one is an email we send

_INVALID = "This link doesn't work: it was already used, it expired, or it isn't yours."


class EmailCheckStore:
    """Reads and writes email checks. One new connection per call, like the other stores."""

    def __init__(self, settings: Settings, *, connect: AppConnect = connect_app) -> None:
        self._settings = settings
        self._connect = connect

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection]:
        try:
            with self._connect(self._settings) as conn:
                yield conn
        except (DatabaseUnavailableError, psycopg.Error) as exc:
            logger.warning("email check store failed", extra={"detail": str(exc)})
            raise StoreUnavailableError("The email check isn't available right now.") from exc

    def checked(self, user_id: UUID) -> datetime | None:
        """When this user's address was checked, or None (never, or the user is gone)."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT email_checked_at FROM querymind_app.users WHERE id = %s", (user_id,)
            ).fetchone()
        return row[0] if row is not None else None

    def start(self, user_id: UUID, email: str, token_hash: str, *, now: datetime) -> None:
        """Keep a new link's hash.

        Raises:
            EmailCheckLimitError: MAX_PER_HOUR links were already asked for in the last hour.
        """
        with self._transaction() as conn:
            # The user's row first: two requests at once can't both take the last place.
            conn.execute("SELECT 1 FROM querymind_app.users WHERE id = %s FOR UPDATE", (user_id,))
            recent = conn.execute(
                """
                SELECT count(*) FROM querymind_app.email_checks
                WHERE user_id = %s AND created_at > %s
                """,
                (user_id, now - timedelta(hours=1)),
            ).fetchone()
            if recent is not None and recent[0] >= MAX_PER_HOUR:
                raise EmailCheckLimitError(
                    f"{MAX_PER_HOUR} links were sent in the last hour. Use the newest one, "
                    "or ask again later."
                )
            conn.execute(
                """
                INSERT INTO querymind_app.email_checks
                    (token_hash, user_id, email, created_at, expires_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (token_hash, user_id, email, now, now + LINK_LIFETIME),
            )

    def confirm(self, user_id: UUID, token_hash: str, *, now: datetime) -> str:
        """Use a link: it was opened by its own user before it expired. Returns the checked
        address.

        Raises:
            EmailCheckInvalidError: no such link, someone else's, already used, or expired (the
                same message for each, so a link's state can't be probed).
        """
        with self._transaction() as conn:
            row = conn.execute(
                """
                SELECT email, expires_at, used_at FROM querymind_app.email_checks
                WHERE token_hash = %s AND user_id = %s
                FOR UPDATE
                """,
                (token_hash, user_id),
            ).fetchone()
            if row is None or row[2] is not None or row[1] <= now:
                raise EmailCheckInvalidError(_INVALID)
            email: str = row[0]
            conn.execute(
                "UPDATE querymind_app.email_checks SET used_at = %s WHERE token_hash = %s",
                (now, token_hash),
            )
            # Only if it is still the user's address (it was when the link was sent).
            conn.execute(
                """
                UPDATE querymind_app.users SET email_checked_at = %s
                WHERE id = %s AND email = %s
                """,
                (now, user_id, email),
            )
        return email

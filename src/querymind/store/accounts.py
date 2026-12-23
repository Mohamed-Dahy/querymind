"""User accounts, workspaces and refresh tokens (5.1), in the app's own schema.

    accounts = AccountStore(settings)
    account = accounts.sign_up("ana@example.com", password_hash, workspace_name="Ana's workspace")
    accounts.find_login("ana@example.com")        # -> LoginMatch (user, hash, workspace) or None
    accounts.home(user_id, email)                 # their first workspace; a new own one if none
    accounts.workspaces(user_id)                  # every workspace they belong to (5.12)

A user belongs to workspaces through a membership, which carries the role (admin, analyst,
viewer). Sign-up creates the user, their own workspace and an admin membership in one transaction.
Workspaces own conversations, LLM keys and database connections. Since 5.12 an admin adds other
users (store/members.py); a login always starts in the user's first workspace (their own), and
`switch` moves it to another one.

**Every user is in at least one workspace.** Without one, no login could start anywhere, and the
user was told "Wrong email or password" forever (seen 2026-11-16). So whoever takes away a user's
last membership gives them a new empty workspace of their own in the same transaction
(`ensure_own_workspace`, called by store/members.py), and a login that finds an account in none
(left over from before this rule) makes one, after the password check (`home`).

Refresh tokens are kept only as hashes, in families: one family per login. Each refresh marks the
old token used and adds a new one to the family. A used token that comes back means it was copied:
the whole family is revoked, which logs out the thief and the user alike (see auth/tokens.py).

Like the conversation store: one connection per call, every value passed as a parameter.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from psycopg import errors
from psycopg.rows import class_row
from pydantic import BaseModel, ConfigDict

from querymind.auth.errors import EmailTakenError, NotAuthenticatedError
from querymind.auth.tokens import AuthUser, Role
from querymind.config import Settings
from querymind.db.connection import AppConnect, connect_app
from querymind.db.errors import DatabaseUnavailableError
from querymind.store.errors import AccountsUnavailableError, MemberNotFoundError

logger = logging.getLogger(__name__)

# Two tabs refreshing at the same moment send the same cookie twice. Within this many seconds
# of its first use, a second use is treated as that race, not as a stolen token.
REUSE_GRACE_SECONDS = 10

_ACCOUNT_COLUMNS = """
    u.id AS user_id, u.email, w.id AS workspace_id, w.name AS workspace_name, m.role
"""
# A user's first workspace: the one they joined first, which is the one sign-up made for them.
_FIRST_MEMBERSHIP = """
    JOIN LATERAL (
        SELECT workspace_id, role FROM querymind_app.memberships
        WHERE user_id = u.id ORDER BY created_at, workspace_id LIMIT 1
    ) AS m ON true
    JOIN querymind_app.workspaces AS w ON w.id = m.workspace_id
"""
_Outcome = Literal["ok", "unknown", "dead", "reused", "not_member"]


def own_workspace_name(email: str) -> str:
    """The name of a user's own workspace: "ana's workspace" for ana@example.com."""
    return f"{email.split('@')[0]}'s workspace"[:100]


def _add_workspace(conn: psycopg.Connection, user_id: UUID, name: str) -> UUID:
    """A new workspace with `user_id` as its admin, inside the caller's transaction."""
    workspace = conn.execute(
        "INSERT INTO querymind_app.workspaces (name) VALUES (%s) RETURNING id", (name,)
    ).fetchone()
    if workspace is None:  # INSERT … RETURNING always gives its row
        raise AccountsUnavailableError("The workspace wasn't created.")
    conn.execute(
        """
        INSERT INTO querymind_app.memberships (workspace_id, user_id, role)
        VALUES (%s, %s, 'admin')
        """,
        (workspace[0], user_id),
    )
    workspace_id: UUID = workspace[0]
    return workspace_id


def ensure_own_workspace(conn: psycopg.Connection, user_id: UUID, email: str) -> UUID | None:
    """Give the user a new workspace of their own if they are in none. Returns its id, or None
    when they still had one (nothing written). Runs inside the caller's transaction.

    The user's row is locked first, and only then are their memberships counted. Two changes at
    once (two admins removing them from their last two workspaces, or two logins) take turns: the
    second waits for the first to commit, then counts again and sees what it did. Counting before
    the lock, both could see "one left" and leave none, or both see "none" and make two.
    """
    user = conn.execute(
        "SELECT 1 FROM querymind_app.users WHERE id = %s FOR UPDATE", (user_id,)
    ).fetchone()
    if user is None:  # deleted meanwhile: nobody to give it to
        return None
    still_in_one = conn.execute(
        "SELECT 1 FROM querymind_app.memberships WHERE user_id = %s LIMIT 1", (user_id,)
    ).fetchone()
    if still_in_one is not None:
        return None
    return _add_workspace(conn, user_id, own_workspace_name(email))


class Account(BaseModel):
    """A user in one workspace, with their role there: who a token is issued for."""

    model_config = ConfigDict(frozen=True)

    user_id: UUID
    email: str
    workspace_id: UUID
    workspace_name: str
    role: Role

    def auth_user(self) -> AuthUser:
        return AuthUser(
            user_id=self.user_id, workspace_id=self.workspace_id, role=self.role, email=self.email
        )


class LoginMatch(BaseModel):
    """What a login finds by email: the user, their password hash, and their first workspace."""

    model_config = ConfigDict(frozen=True)

    user_id: UUID
    email: str
    password_hash: str
    # None: in no workspace at all. The login makes them one, but only after the password check.
    account: Account | None


class _LoginRow(BaseModel):
    user_id: UUID
    email: str
    password_hash: str
    workspace_id: UUID | None
    workspace_name: str | None
    role: Role | None


class Membership(BaseModel):
    """One workspace a user belongs to, and their role there (5.12: the workspace switcher)."""

    model_config = ConfigDict(frozen=True)

    workspace_id: UUID
    workspace_name: str
    role: Role


class _RefreshRow(BaseModel):
    user_id: UUID
    workspace_id: UUID
    family_id: UUID
    dead: bool  # revoked or expired
    used_at: datetime | None
    recently_used: bool  # used within REUSE_GRACE_SECONDS


class AccountStore:
    """Reads and writes accounts. Raises AccountsUnavailableError when the database fails."""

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
            logger.warning("account store failed", extra={"detail": str(exc)})
            raise AccountsUnavailableError("Accounts aren't available right now.") from exc

    def sign_up(self, email: str, password_hash: str, *, workspace_name: str) -> Account:
        """A new user, their own workspace, and an admin membership, all or nothing.

        Raises:
            EmailTakenError: the email already has an account.
        """
        with self._transaction() as conn:
            try:
                user = conn.execute(
                    """
                    INSERT INTO querymind_app.users (email, password_hash) VALUES (%s, %s)
                    RETURNING id
                    """,
                    (email, password_hash),
                ).fetchone()
            except errors.UniqueViolation:
                # Raised inside the `with`, so the transaction is rolled back.
                raise EmailTakenError("An account with this email already exists.") from None
            if user is None:  # INSERT … RETURNING always gives its row
                raise AccountsUnavailableError("The account wasn't created.")
            workspace_id = _add_workspace(conn, user[0], workspace_name)
        return Account(
            user_id=user[0],
            email=email,
            workspace_id=workspace_id,
            workspace_name=workspace_name,
            role="admin",
        )

    def find_login(self, email: str) -> LoginMatch | None:
        """The user for a login, their password hash and their first workspace (None if they are
        in none). None if there is no such (enabled) user.

        Nothing is written here: this runs before the password check.
        """
        # LEFT JOINs: a user in no workspace is still found, so the right password can let them in.
        query = """
            SELECT u.id AS user_id, u.email, u.password_hash,
                   w.id AS workspace_id, w.name AS workspace_name, m.role
            FROM querymind_app.users AS u
            LEFT JOIN LATERAL (
                SELECT workspace_id, role FROM querymind_app.memberships
                WHERE user_id = u.id ORDER BY created_at, workspace_id LIMIT 1
            ) AS m ON true
            LEFT JOIN querymind_app.workspaces AS w ON w.id = m.workspace_id
            WHERE u.email = %s AND NOT u.disabled
        """
        with self._transaction() as conn:
            row = (
                conn.cursor(row_factory=class_row(_LoginRow))
                .execute(query.encode(), (email,))
                .fetchone()
            )
        if row is None:
            return None
        account = None
        if row.workspace_id is not None and row.workspace_name is not None and row.role:
            account = Account(
                user_id=row.user_id,
                email=row.email,
                workspace_id=row.workspace_id,
                workspace_name=row.workspace_name,
                role=row.role,
            )
        return LoginMatch(
            user_id=row.user_id, email=row.email, password_hash=row.password_hash, account=account
        )

    def home(self, user_id: UUID, email: str) -> Account | None:
        """The user's first workspace, after a right password. In none (an account from before
        "every user is in a workspace")? A new one of their own is made first. None if the user
        was deleted or disabled in the meantime."""
        with self._transaction() as conn:
            ensure_own_workspace(conn, user_id, email)
            return self._first_account(conn, user_id)

    def account(self, user_id: UUID, workspace_id: UUID) -> Account | None:
        """The user in that workspace, with their current role; None if gone, disabled or no
        longer a member."""
        with self._transaction() as conn:
            return self._account(conn, user_id, workspace_id)

    def workspaces(self, user_id: UUID) -> list[Membership]:
        """Every workspace this user belongs to, in the order they joined (their own first)."""
        with self._transaction() as conn:
            return (
                conn.cursor(row_factory=class_row(Membership))
                .execute(
                    """
                    SELECT w.id AS workspace_id, w.name AS workspace_name, m.role
                    FROM querymind_app.memberships AS m
                    JOIN querymind_app.workspaces AS w ON w.id = m.workspace_id
                    JOIN querymind_app.users AS u ON u.id = m.user_id
                    WHERE m.user_id = %s AND NOT u.disabled
                    ORDER BY m.created_at, m.workspace_id
                    """,
                    (user_id,),
                )
                .fetchall()
            )

    def set_password_hash(self, user_id: UUID, password_hash: str) -> None:
        """Replace a hash, e.g. one made with older Argon2 settings."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE querymind_app.users SET password_hash = %s WHERE id = %s",
                (password_hash, user_id),
            )

    def start_session(self, account: Account, token_hash: str, expires_at: datetime) -> None:
        """A login: the first refresh token of a new family. Also clears this user's old,
        long-expired tokens."""
        with self._transaction() as conn:
            conn.execute(
                """
                DELETE FROM querymind_app.refresh_tokens
                WHERE user_id = %s AND expires_at < now() - interval '1 day'
                """,
                (account.user_id,),
            )
            self._add_token(conn, account, uuid4(), token_hash, expires_at)

    def rotate(self, token_hash: str, new_hash: str, expires_at: datetime) -> Account:
        """Use a refresh token: mark it used, add `new_hash` to its family, return the account.

        The login stays in the token's workspace. Removed from it since (5.12)? Then it moves to
        the user's first workspace, so they land back in their own instead of being logged out.

        Raises:
            NotAuthenticatedError: unknown, expired or revoked token; a user deleted, disabled or
                in no workspace at all; or a used token (then the whole family is revoked first,
                and that is committed).
        """
        return self._use(token_hash, new_hash, expires_at, into=None)

    def switch(
        self,
        token_hash: str,
        new_hash: str,
        expires_at: datetime,
        *,
        user_id: UUID,
        workspace_id: UUID,
    ) -> Account:
        """Move a login to another of the user's workspaces (5.12): like `rotate`, but the new
        refresh token is for `workspace_id`, so a page reload stays there. Same family: logging
        out still ends the whole login.

        Raises:
            NotAuthenticatedError: as `rotate`, or the cookie belongs to another user.
            MemberNotFoundError: the user isn't a member of that workspace (nothing changed).
        """
        return self._use(token_hash, new_hash, expires_at, into=(user_id, workspace_id))

    def _use(
        self,
        token_hash: str,
        new_hash: str,
        expires_at: datetime,
        *,
        into: tuple[UUID, UUID] | None,
    ) -> Account:
        with self._transaction() as conn:
            outcome, account = self._rotate(conn, token_hash, new_hash, expires_at, into)
        # Raised after the transaction committed, so a revoked family stays revoked.
        if outcome == "reused":
            logger.warning("refresh token reused: family revoked")
        if outcome == "not_member":
            raise MemberNotFoundError("You aren't a member of that workspace.")
        if account is None:
            raise NotAuthenticatedError("Please log in.")
        return account

    def end_session(self, token_hash: str) -> tuple[UUID, UUID, str] | None:
        """Log out: revoke the whole family. Returns whose login it was (user, workspace, email),
        for the audit log; None for an unknown or already revoked token (logged out already).

        The workspace is this token's: after a switch (5.12), older tokens of the family name
        another one."""
        with self._transaction() as conn:
            row = conn.execute(
                """
                WITH this AS (
                    SELECT family_id, user_id, workspace_id FROM querymind_app.refresh_tokens
                    WHERE token_hash = %s
                ), revoked AS (
                    UPDATE querymind_app.refresh_tokens AS r SET revoked_at = now()
                    FROM this WHERE r.family_id = this.family_id AND r.revoked_at IS NULL
                    RETURNING r.id
                )
                SELECT this.user_id, this.workspace_id, u.email
                FROM this JOIN querymind_app.users AS u ON u.id = this.user_id
                WHERE EXISTS (SELECT 1 FROM revoked)
                """,
                (token_hash,),
            ).fetchone()
        return (row[0], row[1], row[2]) if row else None

    def _rotate(
        self,
        conn: psycopg.Connection,
        token_hash: str,
        new_hash: str,
        expires_at: datetime,
        into: tuple[UUID, UUID] | None,
    ) -> tuple[_Outcome, Account | None]:
        # FOR UPDATE: two refreshes with one token run one after the other, never both "unused".
        row = (
            conn.cursor(row_factory=class_row(_RefreshRow))
            .execute(
                f"""
                SELECT user_id, workspace_id, family_id, used_at,
                       revoked_at IS NOT NULL OR expires_at <= now() AS dead,
                       COALESCE(used_at > now() - interval '{REUSE_GRACE_SECONDS} seconds', false)
                           AS recently_used  -- never used: NULL > … is NULL, so say false
                FROM querymind_app.refresh_tokens WHERE token_hash = %s FOR UPDATE
                """.encode(),
                (token_hash,),
            )
            .fetchone()
        )
        if row is None:
            return "unknown", None
        if row.dead:
            return "dead", None
        if row.used_at is not None and not row.recently_used:
            self._revoke_family(conn, row.family_id)
            return "reused", None
        if into is not None:  # a switch (5.12)
            user_id, workspace_id = into
            if user_id != row.user_id:  # someone else's cookie: not a login for this user
                return "unknown", None
            account = self._account(conn, user_id, workspace_id)
            if account is None:
                return "not_member", None  # nothing written: the login stays where it was
        else:
            # Removed from the token's workspace since (5.12): back to the user's own.
            account = self._account(conn, row.user_id, row.workspace_id) or self._first_account(
                conn, row.user_id
            )
        if account is None:  # deleted, disabled, or in no workspace at all
            self._revoke_family(conn, row.family_id)
            return "dead", None
        conn.execute(
            """
            UPDATE querymind_app.refresh_tokens SET used_at = COALESCE(used_at, now())
            WHERE token_hash = %s
            """,
            (token_hash,),
        )
        self._add_token(conn, account, row.family_id, new_hash, expires_at)
        return "ok", account

    @staticmethod
    def _account(conn: psycopg.Connection, user_id: UUID, workspace_id: UUID) -> Account | None:
        query = f"""
            SELECT {_ACCOUNT_COLUMNS}
            FROM querymind_app.users AS u
            JOIN querymind_app.memberships AS m ON m.user_id = u.id
            JOIN querymind_app.workspaces AS w ON w.id = m.workspace_id
            WHERE u.id = %s AND w.id = %s AND NOT u.disabled
        """
        return (
            conn.cursor(row_factory=class_row(Account))
            .execute(query.encode(), (user_id, workspace_id))
            .fetchone()
        )

    @staticmethod
    def _first_account(conn: psycopg.Connection, user_id: UUID) -> Account | None:
        query = f"""
            SELECT {_ACCOUNT_COLUMNS}
            FROM querymind_app.users AS u {_FIRST_MEMBERSHIP}
            WHERE u.id = %s AND NOT u.disabled
        """
        return (
            conn.cursor(row_factory=class_row(Account))
            .execute(query.encode(), (user_id,))
            .fetchone()
        )

    @staticmethod
    def _add_token(
        conn: psycopg.Connection,
        account: Account,
        family_id: UUID,
        token_hash: str,
        expires_at: datetime,
    ) -> None:
        conn.execute(
            """
            INSERT INTO querymind_app.refresh_tokens
                (user_id, workspace_id, family_id, token_hash, expires_at)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (account.user_id, account.workspace_id, family_id, token_hash, expires_at),
        )

    @staticmethod
    def _revoke_family(conn: psycopg.Connection, family_id: UUID) -> None:
        conn.execute(
            """
            UPDATE querymind_app.refresh_tokens SET revoked_at = now()
            WHERE family_id = %s AND revoked_at IS NULL
            """,
            (family_id,),
        )


def create_account_store(settings: Settings) -> AccountStore | None:
    """The account store, or None when the app's role isn't configured."""
    return AccountStore(settings) if settings.app_db_user is not None else None

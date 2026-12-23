"""Bring your own database (5.9, ADR 012): save, list, re-test and delete a workspace's databases.

    POST   /connections             save one (admins): connect, check read-only, then save
    GET    /connections             the workspace's databases (never a password; where they
                                    are and which login reads them only for admins)
    POST   /connections/{id}/test   connect and check it again (admins)
    DELETE /connections/{id}        remove it and its password (admins)

Nothing is saved before `db/remote.py` has connected (SSRF-checked address, TLS) and found the
login read-only. Saving and testing are rate-limited per user: each one makes our server connect
to an address a user typed. Asking questions on a saved database comes with 5.11.
"""

import time
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from querymind.agent.registry import PipelineRegistry
from querymind.api import audit_trail
from querymind.api.deps import (
    AdminUser,
    CurrentUser,
    get_audit,
    get_connections,
    get_pipelines,
    get_workspace_llms,
    limit_connection_checks,
)
from querymind.api.errors import error_response
from querymind.api.onboarding import get_onboarder, start_if_possible
from querymind.api.schemas import ErrorResponse
from querymind.auth.tokens import AuthUser
from querymind.db.errors import (
    DatabaseUnavailableError,
    RemoteDatabaseError,
    RemoteUnreachableError,
)
from querymind.db.remote import (
    CHECK_TIMEOUT_SECONDS,
    HOST_PATTERN,
    NAME_PATTERN,
    ConnectionSpec,
    SslMode,
    check_read_only,
    connect_remote,
)
from querymind.llm.workspace import WorkspaceLLMs
from querymind.semantic.onboarding import Onboarder
from querymind.store.audit import Action, AuditEntry, AuditStore
from querymind.store.connections import ConnectionRecord, ConnectionStore

router = APIRouter(prefix="/connections", tags=["databases"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Not logged in"},
    503: {"model": ErrorResponse, "description": "Saved databases aren't available"},
}
_ADMIN_ERRORS: dict[int | str, dict[str, Any]] = {
    **_ERRORS,
    403: {"model": ErrorResponse, "description": "Not an admin of this workspace"},
    404: {"model": ErrorResponse, "description": "No such database in this workspace"},
}
_CHECK_ERRORS: dict[int | str, dict[str, Any]] = {
    **_ADMIN_ERRORS,
    422: {
        "model": ErrorResponse,
        "description": "Refused: an address, port or TLS mode not allowed, no connection, a "
        "refused login, or a login that can change data",
    },
    429: {"model": ErrorResponse, "description": "Too many checks: wait Retry-After"},
}


class SaveConnectionRequest(BaseModel):
    """What an admin sends to add a database."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100, examples=["Sales"])
    host: str = Field(pattern=HOST_PATTERN, examples=["db.example.com"])
    port: int = Field(default=5432, ge=1, le=65535)
    dbname: str = Field(pattern=NAME_PATTERN, examples=["sales"])
    user: str = Field(pattern=NAME_PATTERN, examples=["querymind_reader"])
    # SecretStr: never printed or logged. 1024: generous for any real password.
    password: SecretStr = Field(min_length=1, max_length=1024)
    sslmode: SslMode = "verify-full"

    def spec(self) -> ConnectionSpec:
        return ConnectionSpec(
            host=self.host, port=self.port, dbname=self.dbname, user=self.user, sslmode=self.sslmode
        )


_ADMINS_ONLY = "Admins only: null for the other roles"
STOPPED_ANSWERING = (
    "The database stopped answering while QueryMind checked the login. Try again; if it keeps "
    "happening, check that the server is up and not overloaded."
)


class ConnectionInfo(BaseModel):
    """A saved database, as the API shows it. There is no field for the password.

    Where it is (host, port, database) and which login reads it are for admins only (audit QM-08):
    the other roles pick a database by name, and an address plus a login name is half of what an
    attacker needs to try that database directly.
    """

    id: UUID
    name: str
    host: str | None = Field(default=None, description=_ADMINS_ONLY)
    port: int | None = Field(default=None, description=_ADMINS_ONLY)
    dbname: str | None = Field(default=None, description=_ADMINS_ONLY)
    user: str | None = Field(default=None, description=_ADMINS_ONLY)
    sslmode: SslMode
    checked_at: datetime = Field(description="When it was last found reachable and read-only")
    created_at: datetime

    @classmethod
    def of(cls, record: ConnectionRecord, *, details: bool) -> "ConnectionInfo":
        """The reply for one saved database. `details` (no default: each route must decide) adds
        where it is and its login."""
        return cls(
            id=record.id,
            name=record.name,
            host=record.host if details else None,
            port=record.port if details else None,
            dbname=record.dbname if details else None,
            user=record.username if details else None,
            sslmode=record.sslmode,
            checked_at=record.checked_at,
            created_at=record.created_at,
        )


def allow_private(request: Request) -> bool:
    """ALLOW_PRIVATE_DATABASES (development and tests only): never settable through the API."""
    return bool(getattr(request.app.state, "allow_private_databases", False))


Connections = Annotated[ConnectionStore, Depends(get_connections)]
Audit = Annotated[AuditStore | None, Depends(get_audit)]
AllowPrivate = Annotated[bool, Depends(allow_private)]
Pipelines = Annotated[PipelineRegistry | None, Depends(get_pipelines)]


def _check(spec: ConnectionSpec, password: SecretStr, *, allow_private: bool) -> None:
    """Connect (SSRF guard, TLS) and refuse a login that can change anything.

    A server that stops answering during the check (QM-12), or drops the connection, is
    "unreachable": a `RemoteDatabaseError`, so the refusal is audited like any other.
    """
    with connect_remote(
        spec, password, allow_private=allow_private, statement_timeout_s=CHECK_TIMEOUT_SECONDS
    ) as conn:
        try:
            check_read_only(conn)
        except (DatabaseUnavailableError, psycopg.OperationalError) as exc:
            raise RemoteUnreachableError(STOPPED_ANSWERING) from exc


@router.get("", response_model=list[ConnectionInfo], responses=_ERRORS)
def list_connections(user: CurrentUser, store: Connections) -> list[ConnectionInfo]:
    """The workspace's own databases, by name. Passwords are never shown, and where each one is
    (host, port, database, login) only to admins."""
    details = user.role == "admin"
    return [ConnectionInfo.of(record, details=details) for record in store.list(user.workspace_id)]


@router.post(
    "",
    response_model=ConnectionInfo,
    status_code=status.HTTP_201_CREATED,
    responses={**_CHECK_ERRORS, 409: {"model": ErrorResponse, "description": "Name taken"}},
    dependencies=[Depends(limit_connection_checks)],
)
def save_connection(
    request: SaveConnectionRequest,
    user: AdminUser,
    store: Connections,
    audit: Audit,
    private: AllowPrivate,
    onboarder: Annotated[Onboarder | None, Depends(get_onboarder)],
    llms: Annotated[WorkspaceLLMs | None, Depends(get_workspace_llms)],
) -> ConnectionInfo:
    """Add a database: QueryMind connects, checks the login can only read, then saves it.

    The address must be public (no private or internal addresses), the port a PostgreSQL one,
    the connection encrypted. A login that could change anything is refused, with how to fix it.
    """
    started = time.perf_counter()
    spec = request.spec()
    try:
        _check(spec, request.password, allow_private=private)
    except RemoteDatabaseError as exc:
        _write(audit, user, "connection_refused", exc, spec, started)
        raise
    record = store.save(user.workspace_id, request.name, spec, request.password)
    _write(audit, user, "connection_saved", None, spec, started)
    # 5.10: onboard it at once (in the background) when the workspace has its own LLM key.
    start_if_possible(onboarder, llms, user, record.id, audit)
    return ConnectionInfo.of(record, details=True)  # an admin's route


@router.post(
    "/{connection_id}/test",
    response_model=ConnectionInfo,
    responses=_CHECK_ERRORS,
    dependencies=[Depends(limit_connection_checks)],
)
def test_connection(
    connection_id: UUID,
    user: AdminUser,
    store: Connections,
    audit: Audit,
    private: AllowPrivate,
    pipelines: Pipelines,
) -> ConnectionInfo:
    """Connect again and check the login is still read-only (grants can change after saving)."""
    started = time.perf_counter()
    record = store.get(user.workspace_id, connection_id)
    spec = record.spec()
    try:
        _check(spec, store.password(user.workspace_id, record), allow_private=private)
    except RemoteDatabaseError as exc:
        _write(audit, user, "connection_refused", exc, spec, started)
        raise
    checked = store.mark_checked(user.workspace_id, connection_id)
    if pipelines is not None:
        pipelines.forget(connection_id)  # its tables may have changed: read them again
    _write(audit, user, "connection_tested", None, spec, started)
    return ConnectionInfo.of(checked, details=True)  # an admin's route


@router.delete(
    "/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=_ADMIN_ERRORS,
)
def delete_connection(
    connection_id: UUID, user: AdminUser, store: Connections, audit: Audit, pipelines: Pipelines
) -> Response:
    """Remove the database from the workspace, with its password."""
    started = time.perf_counter()
    record = store.get(user.workspace_id, connection_id)
    store.delete(user.workspace_id, connection_id)  # its conversations go with it (cascade)
    if pipelines is not None:
        pipelines.forget(connection_id)  # and its pipeline, with its password, from memory
    _write(audit, user, "connection_deleted", None, record.spec(), started)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _write(
    audit: AuditStore | None,
    user: AuthUser,
    action: Action,
    error: RemoteDatabaseError | None,
    spec: ConnectionSpec,
    started: float,
) -> None:
    """The audit line: who, which database (never the password), and why it was refused."""
    where = f"{spec.user}@{spec.host}:{spec.port}/{spec.dbname}"
    audit_trail.write(
        audit,
        AuditEntry(
            action=action,
            outcome=error_response(error)[1].error if error else "ok",  # e.g. connection_writable
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            detail=f"{where}: {error}" if error else where,
            duration_ms=audit_trail.elapsed_ms(started),
        ),
    )

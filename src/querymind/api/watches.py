"""The endpoints for watches and the alerts inbox (8.1-8.3).

A watch is made from a **saved answer**: the client names the conversation and turn, and the
question, SQL and database are read here from the saved turn. No route takes SQL from the
client. Making one runs the SQL once (counted as a re-run) to check it still works, and that an
alert's answer is a line over time, the only shape whose newest point can be judged.
"""

import time
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status

from querymind.agent.registry import PipelineRegistry
from querymind.api import audit_trail
from querymind.api.conversations import Store
from querymind.api.deps import (
    CurrentUser,
    ManagesConversations,
    RowScopes,
    TableAccess,
    get_audit,
    get_conversation_pipeline,
    get_pipelines,
    limit_reruns,
    owner_of,
)
from querymind.api.rerun import rerun_for
from querymind.api.schemas import ErrorResponse, InboxList, WatchCreate, WatchList
from querymind.insights.charts import pick_chart
from querymind.scheduler.runner import WatchRunner
from querymind.store.audit import AuditEntry, AuditStore
from querymind.store.errors import (
    StoreUnavailableError,
    TurnNotFoundError,
    WatchNotFoundError,
    WatchShapeError,
)
from querymind.store.watches import NewWatch, Watch, WatchStore

router = APIRouter(tags=["alerts"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Not logged in"},
    404: {"model": ErrorResponse, "description": "No such watch, conversation or turn (of yours)"},
    409: {"model": ErrorResponse, "description": "Already the most watches allowed"},
    422: {"model": ErrorResponse, "description": "An invalid body, or an alert on no time series"},
    429: {"model": ErrorResponse, "description": "Too many re-runs: wait Retry-After seconds"},
    503: {"model": ErrorResponse, "description": "Alerts aren't available"},
}

_NEEDS_A_LINE = (
    "Only an answer drawn as a line over time can be watched for unusual values. "
    "Schedule a report for this one instead."
)


def get_watches(request: Request) -> WatchStore:
    """The watch store created at startup.

    Raises:
        StoreUnavailableError: the app was started without it (HTTP 503).
    """
    watches: WatchStore | None = getattr(request.app.state, "watches", None)
    if watches is None:
        raise StoreUnavailableError("Alerts aren't available on this server.")
    return watches


Watches = Annotated[WatchStore, Depends(get_watches)]
Pipeline = Annotated[ManagesConversations, Depends(get_conversation_pipeline)]
Pipelines = Annotated[PipelineRegistry | None, Depends(get_pipelines)]
Audit = Annotated[AuditStore | None, Depends(get_audit)]


def get_runner(
    request: Request,
    watches: Watches,
    pipeline: Pipeline,
    pipelines: Pipelines,
    access: TableAccess,
    scopes: RowScopes,
    audit: Audit,
) -> WatchRunner:
    """A runner for "Run now": the same checks as the scheduler's, as the logged-in owner."""
    return WatchRunner(
        watches=watches,
        pipeline=pipeline,
        pipelines=pipelines,
        access=access,
        scopes=scopes,
        audit=audit,
        # 8.3: the same email as a scheduled run (absent in a test app: no email).
        mailer=getattr(request.app.state, "mailer", None),
        emails=getattr(request.app.state, "email_checks", None),
        app_base_url=getattr(request.app.state, "app_base_url", "http://localhost:5173"),
    )


Runner = Annotated[WatchRunner, Depends(get_runner)]


@router.get("/watches", response_model=WatchList, responses=_ERRORS)
def list_watches(user: CurrentUser, watches: Watches) -> WatchList:
    """Your watches in this workspace, in the order you made them."""
    return WatchList(watches=watches.watches(owner=owner_of(user)))


@router.post(
    "/watches",
    response_model=Watch,
    status_code=status.HTTP_201_CREATED,
    responses=_ERRORS,
    dependencies=[Depends(limit_reruns)],  # it runs the SQL once
)
def create_watch(
    body: WatchCreate,
    user: CurrentUser,
    store: Store,
    watches: Watches,
    pipeline: Pipeline,
    pipelines: Pipelines,
    access: TableAccess,
    scopes: RowScopes,
    audit: Audit,
) -> Watch:
    """Watch a saved answer: an alert when its newest value is unusual, or a report on a
    schedule. Its SQL runs once now, as a re-run, to check it."""
    started = time.perf_counter()
    owner = owner_of(user)
    question, sql = "", None
    database: UUID | None = None
    try:
        turn = store.get_turn(body.conversation_id, body.n, owner=owner)
        question, sql = turn.question, turn.sql
        if sql is None:
            raise TurnNotFoundError("This turn has no SQL to run.")
        _, database = store.database_of(body.conversation_id, owner=owner)
        result = rerun_for(
            user,
            question=question,
            sql=sql,
            database=database,
            conversation_id=body.conversation_id,
            pipeline=pipeline,
            pipelines=pipelines,
            access=access,
            scopes=scopes,
        )
        if body.kind == "alert" and pick_chart(result).kind != "line":
            raise WatchShapeError(_NEEDS_A_LINE)
        watch = watches.add(
            NewWatch(
                kind=body.kind,
                name=body.name,
                question=question,
                sql=sql,
                connection_id=database,
                schedule=body.schedule,
                email=body.email,
            ),
            owner=owner,
            now=datetime.now(UTC),
        )
    except Exception as exc:
        line = audit_trail.for_error(
            exc,
            action="watch_saved",
            user=user,
            question=question,
            started=started,
            conversation_id=body.conversation_id,
            sql=sql,
            connection_id=database,
        )
        audit_trail.write(audit, line)
        raise
    audit_trail.write(
        audit,
        AuditEntry(
            action="watch_saved",
            outcome="ok",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            conversation_id=body.conversation_id,
            connection_id=database,
            question=question,
            sql=sql,
            duration_ms=audit_trail.elapsed_ms(started),
            detail=f"{watch.kind}: {watch.name}",
        ),
    )
    return watch


@router.delete("/watches/{watch_id}", status_code=status.HTTP_204_NO_CONTENT, responses=_ERRORS)
def delete_watch(watch_id: UUID, user: CurrentUser, watches: Watches, audit: Audit) -> None:
    """Delete a watch and its inbox items. Already gone is fine."""
    owner = owner_of(user)
    try:
        watch = watches.get(watch_id, owner=owner)
    except WatchNotFoundError:
        return
    watches.remove(watch_id, owner=owner)
    audit_trail.write(
        audit,
        AuditEntry(
            action="watch_deleted",
            outcome="ok",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            connection_id=watch.connection_id,
            question=watch.question,
            detail=f"{watch.kind}: {watch.name}",
        ),
    )


@router.post(
    "/watches/{watch_id}/run",
    response_model=Watch,
    responses=_ERRORS,
    dependencies=[Depends(limit_reruns)],  # 5.6: a run is a re-run
)
def run_watch(watch_id: UUID, user: CurrentUser, watches: Watches, runner: Runner) -> Watch:
    """Run a watch now, as on its schedule (an alert only writes to the inbox if it finds
    something). A paused watch that runs fine runs on its schedule again."""
    owner = owner_of(user)
    runner.run_as(watches.get(watch_id, owner=owner), user, datetime.now(UTC))
    return watches.get(watch_id, owner=owner)


@router.post("/watches/{watch_id}/resume", response_model=Watch, responses=_ERRORS)
def resume_watch(watch_id: UUID, user: CurrentUser, watches: Watches) -> Watch:
    """Let a paused watch run on its schedule again, from its next moment."""
    return watches.resume(watch_id, owner=owner_of(user), now=datetime.now(UTC))


@router.get("/inbox", response_model=InboxList, responses=_ERRORS)
def get_inbox(user: CurrentUser, watches: Watches) -> InboxList:
    """Your alerts, reports and notices, newest first, and how many are unread."""
    items, unread = watches.inbox(owner=owner_of(user))
    return InboxList(items=items, unread=unread)


@router.post("/inbox/{item_id}/read", status_code=status.HTTP_204_NO_CONTENT, responses=_ERRORS)
def read_item(item_id: UUID, user: CurrentUser, watches: Watches) -> None:
    """Mark one item read. Already read, or gone, is fine."""
    watches.mark_read(item_id, owner=owner_of(user), at=datetime.now(UTC))


@router.post("/inbox/read-all", status_code=status.HTTP_204_NO_CONTENT, responses=_ERRORS)
def read_all(user: CurrentUser, watches: Watches) -> None:
    """Mark every item read."""
    watches.mark_read(None, owner=owner_of(user), at=datetime.now(UTC))

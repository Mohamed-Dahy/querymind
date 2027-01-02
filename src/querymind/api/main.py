"""The FastAPI app. Run it with:

    uv run uvicorn querymind.api.main:app --reload

Then open http://127.0.0.1:8000/docs for interactive API docs. With APP_ENV=prod (the production
compose) /docs, /redoc and /openapi.json don't exist (audit QM-C1): a public server shouldn't hand
out a map of every route. scripts/export_openapi.py builds the schema without the routes.

`create_app()` builds the app; tests call it with a fake pipeline. At startup the real app
loads settings (failing fast if .env is wrong), sets up JSON logging and creates one Pipeline
that every request shares.

Every error becomes the same small JSON shape, `{"error": code, "message": text}`, with a
fitting HTTP status. Stack traces and raw driver or LLM-vendor messages never reach the
client (§9). A rate limit also says how long to wait, when the provider told us: the field
`retry_after_seconds` and the standard `Retry-After` header. Starlette's own errors (no route at
this path, a method a route doesn't take) use the same shape too (audit QM-18).
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from querymind import __version__
from querymind.agent.pipeline import Pipeline
from querymind.agent.registry import PipelineRegistry
from querymind.api.admin import router as admin_router
from querymind.api.auth import CookieSettings
from querymind.api.auth import router as auth_router
from querymind.api.boards import router as boards_router
from querymind.api.connections import router as connections_router
from querymind.api.conversations import router as conversations_router
from querymind.api.deps import AnswersQuestions, ManagesConversations, StreamsAnswers
from querymind.api.email_check import router as email_check_router
from querymind.api.errors import ERROR_MAP, INTERNAL_ERROR, error_response
from querymind.api.evals import EvalsData, create_evals
from querymind.api.evals import router as evals_router
from querymind.api.explorer import ExplorerData, create_explorer
from querymind.api.explorer import router as explorer_router
from querymind.api.feedback import router as feedback_router
from querymind.api.llm_keys import router as llm_keys_router
from querymind.api.members import router as members_router
from querymind.api.onboarding import router as onboarding_router
from querymind.api.ratelimit import RateLimits
from querymind.api.routes import router
from querymind.api.row_scope import router as row_scope_router
from querymind.api.saved_questions import router as saved_questions_router
from querymind.api.schemas import ErrorResponse
from querymind.api.table_access import router as table_access_router
from querymind.api.watches import router as watches_router
from querymind.auth.tokens import TokenService
from querymind.cache.answer_cache import AnswerCache, PostgresAnswerCache
from querymind.config import get_settings
from querymind.db.connection import AppPool
from querymind.llm import (
    create_embedding_provider,
    create_llm_provider,
    create_small_llm_provider,
)
from querymind.llm.tracing import NoTracer, Tracer, make_tracer
from querymind.llm.workspace import WorkspaceLLMs
from querymind.logging_setup import configure_logging
from querymind.scheduler.loop import SHUTDOWN_WAIT_SECONDS, SchedulerLoop
from querymind.scheduler.mailer import Mailer, create_mailer
from querymind.scheduler.runner import WatchRunner
from querymind.secrets.store import LocalSecretStore
from querymind.semantic.onboarding import Onboarder
from querymind.store.accounts import AccountStore
from querymind.store.audit import AuditStore
from querymind.store.connections import ConnectionStore
from querymind.store.conversations import ConversationStore, create_store, load_history
from querymind.store.email_checks import EmailCheckStore
from querymind.store.feedback import FeedbackStore
from querymind.store.housekeeping import Housekeeping
from querymind.store.llm_keys import LLMKeyStore
from querymind.store.members import MemberStore
from querymind.store.onboarding import OnboardingStore
from querymind.store.row_scope import RowScopeStore
from querymind.store.table_access import TableAccessStore
from querymind.store.watches import WatchStore

logger = logging.getLogger(__name__)


def create_app(
    pipeline: AnswersQuestions | StreamsAnswers | ManagesConversations | None = None,
    store: ConversationStore | None = None,
    explorer: ExplorerData | None = None,
    evals: EvalsData | None = None,
    accounts: AccountStore | None = None,
    tokens: TokenService | None = None,
    auth_cookie: CookieSettings | None = None,
    audit: AuditStore | None = None,
    limits: RateLimits | None = None,
    llm_keys: LLMKeyStore | None = None,
    workspace_llms: WorkspaceLLMs | None = None,
    connections: ConnectionStore | None = None,
    pipelines: PipelineRegistry | None = None,
    onboarding: OnboardingStore | None = None,
    onboarder: Onboarder | None = None,
    table_access: TableAccessStore | None = None,
    row_scopes: RowScopeStore | None = None,
    members: MemberStore | None = None,
    watches: WatchStore | None = None,
    email_checks: EmailCheckStore | None = None,
    mailer: Mailer | None = None,
    tracer: Tracer | None = None,
    feedback: FeedbackStore | None = None,
    answer_cache: AnswerCache | None = None,
    allow_private_databases: bool = False,
    boards_on_demo_key: bool = True,
    show_docs: bool = True,
) -> FastAPI:
    """Build the app. Pass `pipeline` (and the others) in tests; leave `pipeline` out to build the
    real ones at startup, which then need logins set up (APP_DB_USER and JWT_SECRET, 5.1) and
    SECRETS_KEY (5.8: workspaces' own LLM keys are stored encrypted)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Runs once when the server starts (code before `yield`) and stops (after).
        scheduler: SchedulerLoop | None = None
        scheduler_task: asyncio.Task[None] | None = None
        if pipeline is not None:
            app.state.pipeline = pipeline
            app.state.store = store
            app.state.explorer = explorer
            app.state.evals = evals
            app.state.accounts = accounts
            app.state.tokens = tokens
            app.state.auth_cookie = auth_cookie
            app.state.audit = audit
            app.state.limits = limits
            app.state.llm_keys = llm_keys
            app.state.workspace_llms = workspace_llms
            app.state.connections = connections
            app.state.pipelines = pipelines
            app.state.onboarding = onboarding
            app.state.onboarder = onboarder
            app.state.table_access = table_access
            app.state.row_scopes = row_scopes
            app.state.members = members
            app.state.watches = watches  # 8.1; tests never start the scheduler's loop
            app.state.email_checks = email_checks  # 8.3
            app.state.mailer = mailer
            app.state.allow_private_databases = allow_private_databases
            app.state.boards_on_demo_key = boards_on_demo_key  # 11.2
            app.state.tracer = tracer or NoTracer()  # 9.1: tests trace only with a fake
            app.state.feedback = feedback  # 9.5
            app.state.answer_cache = answer_cache  # 9.2: what a 👎 clears
            if not show_docs:
                _hide_docs(app)
        else:
            configure_logging()
            settings = get_settings()  # raises ConfigError → the server refuses to start
            if settings.app_env == "prod":  # audit QM-C1: before the first request is served
                _hide_docs(app)
            secret = settings.require_logins()  # no logins = no API (ConfigError)
            # Step 0: one pool of app-database connections, shared by every store below.
            pool = AppPool(
                settings,
                min_size=settings.app_pool_min_size,
                max_size=settings.app_pool_max_size,
                timeout=settings.app_pool_timeout_seconds,
            )
            pool.open()
            app.state.app_pool = pool
            app_db = pool.connect
            app.state.accounts = AccountStore(settings, connect=app_db)
            app.state.tokens = TokenService(secret, access_minutes=settings.access_token_minutes)
            app.state.auth_cookie = CookieSettings.from_settings(settings)
            app.state.audit = AuditStore(settings, connect=app_db)  # the app's role, as logins
            app.state.limits = RateLimits.from_settings(settings)
            # Workspaces' own LLM keys (5.8). No SECRETS_KEY = ConfigError: the server won't start.
            secrets = LocalSecretStore(settings, connect=app_db)
            app.state.llm_keys = LLMKeyStore(settings, secrets, connect=app_db)
            app.state.workspace_llms = WorkspaceLLMs(
                app.state.llm_keys,
                secrets,
                temperature=settings.llm_temperature,
                timeout_seconds=settings.llm_timeout_seconds,
            )
            # Workspaces' own databases (5.9); their passwords are secrets too.
            app.state.connections = ConnectionStore(settings, secrets, connect=app_db)
            # 5.2: which tables each role uses · 5.3: which rows each member sees · 5.12: members
            app.state.table_access = TableAccessStore(settings, connect=app_db)
            app.state.row_scopes = RowScopeStore(settings, connect=app_db)
            app.state.members = MemberStore(settings, connect=app_db)
            app.state.allow_private_databases = settings.allow_private_databases
            app.state.boards_on_demo_key = settings.boards_on_demo_key  # 11.2
            if settings.allow_private_databases:
                logger.warning("ALLOW_PRIVATE_DATABASES is on: development only (no SSRF guard)")
            app.state.store = create_store(settings, connect=app_db)
            app.state.explorer = create_explorer(settings)
            app.state.evals = create_evals(settings)
            cache = PostgresAnswerCache(settings, connect=app_db)  # 9.2
            app.state.answer_cache = cache
            app.state.feedback = FeedbackStore(settings, connect=app_db)  # 9.5
            app.state.pipeline = Pipeline(
                answer_cache=cache,  # the demo's part: shared, with embeddings
                llm=create_llm_provider(settings),
                small_llm=create_small_llm_provider(settings),  # 9.3: None = no routing
                settings=settings,
                embeddings=create_embedding_provider(settings),  # schema retrieval (3.3)
                history_loader=(
                    partial(load_history, app.state.store) if app.state.store else None
                ),
            )
            # 5.10: onboarding runs and dictionaries. Runs cut short by a restart: failed.
            app.state.onboarding = OnboardingStore(settings, connect=app_db)
            interrupted = app.state.onboarding.mark_interrupted()
            if interrupted:
                logger.warning("onboarding runs interrupted", extra={"count": interrupted})
            # 5.11: the demo pipeline above, and one per saved database, built on first use.
            app.state.pipelines = PipelineRegistry(
                app.state.pipeline,
                app.state.connections,
                settings=settings,
                allow_private=settings.allow_private_databases,
                history_loader=(
                    partial(load_history, app.state.store) if app.state.store else None
                ),
                dictionaries=app.state.onboarding,
                app_connect=app_db,
                answer_cache=cache,
            )
            app.state.onboarder = Onboarder(
                app.state.onboarding,
                app.state.connections,
                app.state.workspace_llms,
                allow_private=settings.allow_private_databases,
                max_tables=settings.onboarding_max_tables,
                describe_error=lambda exc: error_response(exc)[1].message,
                on_ready=app.state.pipelines.forget,  # the next question uses the new dictionary
            )
            # 8.1: watches and the inbox; the loop runs the due ones as their owners.
            app.state.watches = WatchStore(settings, connect=app_db)
            # 8.3: email (off without SMTP_HOST), and the check that an address is its owner's.
            app.state.mailer = create_mailer(settings)
            app.state.email_checks = EmailCheckStore(settings, connect=app_db)
            app.state.app_base_url = settings.app_base_url
            app.state.tracer = make_tracer(settings)  # 9.1: Langfuse, or off without keys
            if settings.scheduler_enabled:
                scheduler = SchedulerLoop(
                    app.state.watches,
                    WatchRunner(
                        watches=app.state.watches,
                        pipeline=app.state.pipeline,
                        pipelines=app.state.pipelines,
                        access=app.state.table_access,
                        scopes=app.state.row_scopes,
                        audit=app.state.audit,
                        accounts=app.state.accounts,
                        mailer=app.state.mailer,
                        emails=app.state.email_checks,
                        app_base_url=settings.app_base_url,
                    ),
                    interval_seconds=settings.scheduler_interval_seconds,
                    housekeeping=Housekeeping(settings, connect=app_db),  # audit QM-19, QM-20
                )
                scheduler_task = asyncio.create_task(scheduler.run_forever())
            logger.info(
                "api started",
                extra={
                    "provider": settings.llm_provider,
                    "schema_retrieval": settings.schema_retrieval,
                    "history": settings.history_enabled,
                },
            )
        yield
        if scheduler is not None and scheduler_task is not None:  # first: it uses the pool
            # The watch running now finishes (or SHUTDOWN_WAIT_SECONDS pass) before the pool
            # closes below; the others it claimed are given back (audit QM-14).
            await scheduler.stop_and_wait(scheduler_task, SHUTDOWN_WAIT_SECONDS)
        app.state.tracer.shutdown()  # 9.1: send the traces still buffered
        if pipeline is None:  # only what the app made itself: stop the onboarding threads
            app.state.onboarder.shutdown()
            app.state.app_pool.close()  # after them: they may still be writing a status

    app = FastAPI(
        title="QueryMind",
        description="Ask questions about your company database in plain language.",
        version=__version__,
        lifespan=lifespan,
    )
    app.include_router(router)
    app.include_router(boards_router)  # 7.3
    app.include_router(auth_router)
    app.include_router(email_check_router)  # 8.3
    app.include_router(feedback_router)  # 9.5
    app.include_router(admin_router)
    app.include_router(llm_keys_router)
    app.include_router(connections_router)
    app.include_router(onboarding_router)
    app.include_router(table_access_router)
    app.include_router(members_router)
    app.include_router(row_scope_router)
    app.include_router(conversations_router)
    app.include_router(saved_questions_router)
    app.include_router(watches_router)  # 8.1
    app.include_router(explorer_router)
    app.include_router(evals_router)
    for error_type in ERROR_MAP:
        app.add_exception_handler(error_type, _handle_known_error)
    app.add_exception_handler(RequestValidationError, _handle_invalid_request)
    app.add_exception_handler(StarletteHTTPException, _handle_http_error)  # also FastAPI's
    app.add_exception_handler(Exception, _handle_unexpected_error)
    return app


def _hide_docs(app: FastAPI) -> None:
    """Remove /docs, /redoc and /openapi.json (and Swagger's OAuth page): they then answer 404
    like any unknown path. FastAPI adds them when the app is made, before the settings are read,
    so they are taken out at startup. `app.openapi()` still builds the schema (the export)."""
    hidden = {app.openapi_url, app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url}
    app.router.routes = [
        route for route in app.router.routes if getattr(route, "path", None) not in hidden
    ]
    app.openapi_url = app.docs_url = app.redoc_url = app.swagger_ui_oauth2_redirect_url = None


def _error(status: int, body: ErrorResponse) -> JSONResponse:
    """The body as JSON, with only the fields it has. A wait also goes in the standard header, and
    a 401 says how to log in (RFC 6750: the Bearer scheme)."""
    wait = body.retry_after_seconds
    headers = {"Retry-After": str(wait)} if wait is not None else {}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse(
        status_code=status, content=body.model_dump(exclude_none=True), headers=headers or None
    )


async def _handle_known_error(request: Request, exc: Exception) -> JSONResponse:
    return _error(*error_response(exc))


async def _handle_invalid_request(request: Request, exc: Exception) -> JSONResponse:
    """Bad request body (e.g. empty question): same error shape as everything else."""
    errors = exc.errors() if isinstance(exc, RequestValidationError) else []
    first = errors[0] if errors else {}
    field = ".".join(str(part) for part in first.get("loc", ())[1:]) or "body"
    message = f"{field}: {first.get('msg', 'invalid request')}"
    return _error(422, ErrorResponse(error="invalid_request", message=message))


# The two Starlette raises for a request no route takes; any other status gets its standard name.
_HTTP_MESSAGES = {
    404: "There is no such API route.",
    405: "This route doesn't take that method.",
}


async def _handle_http_error(request: Request, exc: Exception) -> JSONResponse:
    """Starlette's own errors in our shape, not FastAPI's `{"detail": …}` (audit QM-18).

    The code is the status's standard name (`not_found`, `method_not_allowed`), so the web app
    and scripts read one shape everywhere. `exc.detail` is never sent: whatever a library put
    there stays on the server. The exception's headers are kept (a 405's `Allow`)."""
    status = exc.status_code if isinstance(exc, StarletteHTTPException) else 500
    try:
        phrase = HTTPStatus(status).phrase
    except ValueError:  # a status with no standard name
        phrase = "HTTP error"
    code = re.sub(r"[^a-z0-9]+", "_", phrase.lower()).strip("_")
    message = _HTTP_MESSAGES.get(status, f"{phrase}.")
    response = _error(status, ErrorResponse(error=code, message=message))
    if isinstance(exc, StarletteHTTPException) and exc.headers:
        response.headers.update(exc.headers)
    return response


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """A bug: log the full trace on the server, tell the client only that it failed."""
    logger.exception("unhandled error", extra={"path": request.url.path})
    return _error(500, INTERNAL_ERROR)


app = create_app()

"""The email check endpoints (8.3): is my address checked, send me a link, I opened it.

The link puts its token after a `#` (`/verify-email#token=…`): browsers never send that part to a
server, so the token stays out of every access log and proxy on the way. The web page reads it and
POSTs it here, logged in: a link only works for the user it was sent to.
"""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, ConfigDict, Field

from querymind.api import audit_trail
from querymind.api.deps import CurrentUser, get_audit
from querymind.api.schemas import ErrorResponse
from querymind.auth.tokens import hash_refresh_token, new_refresh_token
from querymind.scheduler.mailer import Mailer, NullMailer
from querymind.store.audit import AuditEntry, AuditStore
from querymind.store.email_checks import LINK_LIFETIME, EmailCheckStore
from querymind.store.errors import EmailOffError, StoreUnavailableError

router = APIRouter(prefix="/auth/email-check", tags=["auth"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Not logged in"},
    409: {"model": ErrorResponse, "description": "Email isn't set up on this server"},
    422: {"model": ErrorResponse, "description": "A link that doesn't work"},
    429: {"model": ErrorResponse, "description": "Too many links asked for this hour"},
    502: {"model": ErrorResponse, "description": "The email couldn't be sent"},
    503: {"model": ErrorResponse, "description": "The email check isn't available"},
}


class EmailCheckStatus(BaseModel):
    email_on: bool = Field(description="Whether this server sends email at all (SMTP set up)")
    email: str = Field(description="Your address: where alerts would go")
    checked_at: datetime | None = Field(description="When you checked it; null = not yet")


class EmailCheckConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    token: str = Field(min_length=20, max_length=200, description="From the link's #token=")


def get_email_checks(request: Request) -> EmailCheckStore:
    """The email check store created at startup.

    Raises:
        StoreUnavailableError: the app was started without it (HTTP 503).
    """
    store: EmailCheckStore | None = getattr(request.app.state, "email_checks", None)
    if store is None:
        raise StoreUnavailableError("The email check isn't available on this server.")
    return store


def get_mailer(request: Request) -> Mailer:
    """The app's mailer; none (email off) unless one was set up."""
    mailer: Mailer | None = getattr(request.app.state, "mailer", None)
    return mailer if mailer is not None else NullMailer()


def get_app_base_url(request: Request) -> str:
    base: str = getattr(request.app.state, "app_base_url", "http://localhost:5173")
    return base.rstrip("/")


Checks = Annotated[EmailCheckStore, Depends(get_email_checks)]
MailerDep = Annotated[Mailer, Depends(get_mailer)]


@router.get("", response_model=EmailCheckStatus, responses=_ERRORS)
def email_status(user: CurrentUser, checks: Checks, mailer: MailerDep) -> EmailCheckStatus:
    """Whether email is on here, and whether your address is checked."""
    return EmailCheckStatus(
        email_on=mailer.enabled, email=user.email, checked_at=checks.checked(user.user_id)
    )


@router.post("", status_code=status.HTTP_204_NO_CONTENT, responses=_ERRORS)
def send_link(
    user: CurrentUser,
    checks: Checks,
    mailer: MailerDep,
    base_url: Annotated[str, Depends(get_app_base_url)],
) -> None:
    """Email a link to your address; opening it (logged in) checks the address. At most 3 an
    hour; each works once, for a day."""
    if not mailer.enabled:
        raise EmailOffError("Email isn't set up on this server, so there is nothing to check.")
    token = new_refresh_token()  # 32 random bytes, URL-safe: the same strength as a login token
    checks.start(user.user_id, user.email, hash_refresh_token(token), now=datetime.now(UTC))
    hours = int(LINK_LIFETIME.total_seconds() // 3600)
    mailer.send(
        user.email,
        "Check your email address for QueryMind",
        "Someone (we hope you) asked QueryMind to send alerts and reports to this address.\n\n"
        f"To allow it, open this link while logged in, within {hours} hours:\n"
        f"{base_url}/verify-email#token={token}\n\n"
        "If it wasn't you, ignore this email: nothing will be sent to you.\n",
    )


@router.post("/confirm", response_model=EmailCheckStatus, responses=_ERRORS)
def confirm(
    body: EmailCheckConfirm,
    user: CurrentUser,
    checks: Checks,
    mailer: MailerDep,
    audit: Annotated[AuditStore | None, Depends(get_audit)],
) -> EmailCheckStatus:
    """The link was opened: your address is checked."""
    now = datetime.now(UTC)
    email = checks.confirm(user.user_id, hash_refresh_token(body.token), now=now)
    audit_trail.write(
        audit,
        AuditEntry(
            action="email_checked",
            outcome="ok",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=email,
        ),
    )
    return EmailCheckStatus(email_on=mailer.enabled, email=email, checked_at=now)

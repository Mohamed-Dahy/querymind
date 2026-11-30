"""The email check endpoints (8.3, api/email_check.py), on fakes: no database, no SMTP."""

import re
from datetime import datetime
from uuid import UUID

from fastapi.testclient import TestClient

from querymind.api.main import create_app
from querymind.auth.tokens import hash_refresh_token
from querymind.store.errors import EmailCheckInvalidError, EmailCheckLimitError
from tests.auth_helpers import TEST_USER, signed_in
from tests.watch_fakes import FakeAudit, FakePipeline

TOKEN = re.compile(r"/verify-email#token=([\w-]+)")


class FakeChecks:
    """Keeps link hashes; a confirm with a known hash checks the address."""

    def __init__(self, *, full: bool = False) -> None:
        self.hashes: dict[str, UUID] = {}
        self.checked_at: datetime | None = None
        self.full = full

    def checked(self, user_id: UUID) -> datetime | None:
        return self.checked_at

    def start(self, user_id: UUID, email: str, token_hash: str, *, now: datetime) -> None:
        if self.full:
            raise EmailCheckLimitError("3 links were sent in the last hour.")
        self.hashes[token_hash] = user_id

    def confirm(self, user_id: UUID, token_hash: str, *, now: datetime) -> str:
        if self.hashes.pop(token_hash, None) != user_id:
            raise EmailCheckInvalidError("This link doesn't work.")
        self.checked_at = now
        return TEST_USER.email


class FakeMailer:
    def __init__(self, enabled: bool = True) -> None:
        self._enabled = enabled
        self.sent: list[tuple[str, str, str]] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    def send(self, to: str, subject: str, text: str) -> None:
        self.sent.append((to, subject, text))


def client(checks: FakeChecks, mailer: FakeMailer, audit: FakeAudit | None = None) -> TestClient:
    app = create_app(
        pipeline=FakePipeline(),
        email_checks=checks,  # type: ignore[arg-type]
        mailer=mailer,
        audit=audit,  # type: ignore[arg-type]
    )
    return TestClient(signed_in(app), raise_server_exceptions=False)


def test_the_status_says_whether_email_is_on_and_the_address_is_checked() -> None:
    with client(FakeChecks(), FakeMailer(enabled=False)) as api:
        body = api.get("/auth/email-check").json()

    assert body == {"email_on": False, "email": TEST_USER.email, "checked_at": None}


def test_a_link_goes_to_the_user_s_own_address_and_only_its_hash_is_kept() -> None:
    checks, mailer = FakeChecks(), FakeMailer()
    with client(checks, mailer) as api:
        response = api.post("/auth/email-check")

    assert response.status_code == 204
    [(to, subject, text)] = mailer.sent
    assert to == TEST_USER.email
    assert subject == "Check your email address for QueryMind"
    token = TOKEN.search(text)
    assert token is not None
    assert token.group(1) not in checks.hashes  # the token itself is never stored
    assert hash_refresh_token(token.group(1)) in checks.hashes


def test_opening_the_link_checks_the_address_and_is_audited() -> None:
    checks, mailer, audit = FakeChecks(), FakeMailer(), FakeAudit()
    with client(checks, mailer, audit) as api:
        api.post("/auth/email-check")
        token = TOKEN.search(mailer.sent[0][2])
        assert token is not None

        confirmed = api.post("/auth/email-check/confirm", json={"token": token.group(1)})
        again = api.post("/auth/email-check/confirm", json={"token": token.group(1)})

    assert confirmed.status_code == 200
    assert confirmed.json()["checked_at"] is not None
    assert [(line.action, line.outcome) for line in audit.lines] == [("email_checked", "ok")]
    assert again.status_code == 422  # a link works once
    assert again.json()["error"] == "email_check_invalid"


def test_a_wrong_token_is_refused() -> None:
    with client(FakeChecks(), FakeMailer()) as api:
        response = api.post("/auth/email-check/confirm", json={"token": "x" * 43})

    assert response.json()["error"] == "email_check_invalid"


def test_no_link_when_email_is_off_or_too_many_were_asked_for() -> None:
    with client(FakeChecks(), FakeMailer(enabled=False)) as api:
        off = api.post("/auth/email-check")
    with client(FakeChecks(full=True), FakeMailer()) as api:
        full = api.post("/auth/email-check")

    assert (off.status_code, off.json()["error"]) == (409, "email_off")
    assert (full.status_code, full.json()["error"]) == (429, "email_check_limit")

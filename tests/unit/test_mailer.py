"""Sending email (8.3, scheduler/mailer.py) with a fake SMTP server: no network."""

import smtplib
from email.message import EmailMessage
from typing import Any, ClassVar

import pytest
from pydantic import SecretStr

from querymind.config import Settings
from querymind.scheduler.mailer import (
    MailError,
    NullMailer,
    SmtpMailer,
    build_message,
    create_mailer,
)


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "postgres_host": "127.0.0.1",
        "postgres_port": 5433,
        "postgres_db": "northwind",
        "postgres_admin_user": "admin",
        "postgres_admin_password": SecretStr("x"),
        "analyst_ro_user": "analyst_ro",
        "analyst_ro_password": SecretStr("x"),
        "llm_provider": "groq",
        "groq_api_key": SecretStr("gsk_test"),
        "groq_model": "openai/gpt-oss-20b",
    }
    return Settings.model_validate({**values, **overrides})


WITH_SMTP = {
    "smtp_host": "smtp.example.com",
    "smtp_port": 587,
    "smtp_username": "alerts@example.com",
    "smtp_password": SecretStr("a-mail-password"),
    "smtp_from": "QueryMind <alerts@example.com>",
}


class FakeSMTP:
    """Records what a real smtplib.SMTP would have been asked to do."""

    instances: ClassVar[list["FakeSMTP"]] = []

    def __init__(self, host: str, port: int, *, timeout: float) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.calls: list[str] = []
        self.sent: list[EmailMessage] = []
        self.login_args: tuple[str, str] | None = None
        FakeSMTP.instances.append(self)

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *_: object) -> None:
        self.calls.append("quit")

    def starttls(self) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append("login")
        self.login_args = (user, password)

    def send_message(self, message: EmailMessage) -> None:
        self.calls.append("send")
        self.sent.append(message)


class RefusingSMTP(FakeSMTP):
    def login(self, user: str, password: str) -> None:
        raise smtplib.SMTPAuthenticationError(535, b"bad credentials")


@pytest.fixture(autouse=True)
def _fresh() -> None:
    FakeSMTP.instances.clear()


def test_a_message_is_plain_text_with_the_headers() -> None:
    message = build_message(
        sender="QueryMind <a@example.com>", to="ana@example.com", subject="Sales", text="Up 6%."
    )

    assert (message["From"], message["To"], message["Subject"]) == (
        "QueryMind <a@example.com>",
        "ana@example.com",
        "Sales",
    )
    assert message.get_content_type() == "text/plain"
    assert message.get_content().strip() == "Up 6%."


def test_smtp_encrypts_then_logs_in_then_sends() -> None:
    mailer = SmtpMailer(make_settings(**WITH_SMTP), smtp=FakeSMTP)  # type: ignore[arg-type]

    mailer.send("ana@example.com", "Sales", "Revenue: 41,200.")

    [server] = FakeSMTP.instances
    assert (server.host, server.port, server.timeout) == ("smtp.example.com", 587, 10)
    assert server.calls == ["starttls", "login", "send", "quit"]
    assert server.login_args == ("alerts@example.com", "a-mail-password")
    assert server.sent[0]["To"] == "ana@example.com"


def test_no_login_without_a_username_and_no_tls_when_turned_off() -> None:
    settings = make_settings(smtp_host="localhost", smtp_port=1025, smtp_starttls=False)

    SmtpMailer(settings, smtp=FakeSMTP).send("a@b.c", "s", "t")  # type: ignore[arg-type]

    assert FakeSMTP.instances[0].calls == ["send", "quit"]


def test_a_refusal_becomes_a_mail_error_without_the_password() -> None:
    mailer = SmtpMailer(make_settings(**WITH_SMTP), smtp=RefusingSMTP)  # type: ignore[arg-type]

    with pytest.raises(MailError) as caught:
        mailer.send("ana@example.com", "Sales", "Revenue")

    assert "a-mail-password" not in str(caught.value)
    assert "SMTPAuthenticationError" in str(caught.value)


def test_without_smtp_host_email_is_off() -> None:
    mailer = create_mailer(make_settings())

    assert isinstance(mailer, NullMailer)
    assert not mailer.enabled
    mailer.send("ana@example.com", "Sales", "Revenue")  # nothing happens, nothing raises
    assert create_mailer(make_settings(**WITH_SMTP)).enabled

"""Sending email (8.3): alerts, reports and the link that checks an address. Standard library only.

    mailer = create_mailer(settings)        # SmtpMailer, or NullMailer when SMTP_HOST isn't set
    mailer.send(to, subject, text)          # raises MailError when the server refuses

What goes in an alert or report email is decided by the runner (scheduler/runner.py): the watch's
name, the number and its change, and a link back to the app. **Never result rows or labels from
them** (a bar's label could be a customer's name): the data stays in the app, behind its login,
masking and audit; an email can be forwarded, kept forever, and read by anyone with the mailbox.

`SmtpMailer` speaks SMTP with `smtplib`: connect, STARTTLS (encrypt before the password is sent),
log in, send. Every call opens its own short connection, with a timeout, so a slow mail server
can't hold a scheduler run for long. Tests pass a fake `smtp` class: no network.

STARTTLS checks the server's certificate and name (audit QM-10). Without a context, `smtplib`
encrypts but trusts any certificate, so anyone in the middle could pose as the server and read
the password `login()` sends next. A certificate that fails the check is a `MailError`, like any
other failure: nothing is sent, and the password never leaves.
"""

import logging
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Protocol

from querymind.config import Settings

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10


class MailError(Exception):
    """The mail server couldn't be reached or refused the message. Safe to log, not to show."""


class Mailer(Protocol):
    @property
    def enabled(self) -> bool: ...

    def send(self, to: str, subject: str, text: str) -> None: ...


class NullMailer:
    """Email off (no SMTP_HOST): sends nothing. The inbox still has everything."""

    @property
    def enabled(self) -> bool:
        return False

    def send(self, to: str, subject: str, text: str) -> None:
        return None


def build_message(*, sender: str, to: str, subject: str, text: str) -> EmailMessage:
    """A plain-text email (no HTML: nothing to render or track, and every client shows it)."""
    message = EmailMessage()
    message["From"] = sender
    message["To"] = to
    message["Subject"] = subject
    message["Message-ID"] = make_msgid(domain="querymind")
    message.set_content(text)
    return message


class SmtpMailer:
    """Sends through the SMTP server in the settings."""

    def __init__(
        self, settings: Settings, *, smtp: Callable[..., smtplib.SMTP] = smtplib.SMTP
    ) -> None:
        if settings.smtp_host is None:
            raise ValueError("SmtpMailer needs SMTP_HOST")
        self._host = settings.smtp_host
        self._port = settings.smtp_port
        self._username = settings.smtp_username
        self._password = settings.smtp_password
        self._sender = settings.smtp_from
        self._starttls = settings.smtp_starttls
        # The system's trusted certificates, and the host name must match the certificate.
        self._tls = ssl.create_default_context()
        self._smtp = smtp

    @property
    def enabled(self) -> bool:
        return True

    def send(self, to: str, subject: str, text: str) -> None:
        """Send one email.

        Raises:
            MailError: the server couldn't be reached, refused the login, or refused the message,
                or the message couldn't be built (a header can't hold a line break).
        """
        try:
            # Inside the try: a subject with a line break raises ValueError (audit QM-11).
            message = build_message(sender=self._sender, to=to, subject=subject, text=text)
            with self._smtp(self._host, self._port, timeout=TIMEOUT_SECONDS) as server:
                if self._starttls:
                    server.starttls(context=self._tls)
                if self._username and self._password:
                    server.login(self._username, self._password.get_secret_value())
                server.send_message(message)
        except (OSError, smtplib.SMTPException, ValueError) as exc:
            # The server's reply, never the password (it isn't in the exception). A certificate
            # that fails the check is an ssl.SSLCertVerificationError, an OSError: caught here too.
            raise MailError(f"Email not sent: {type(exc).__name__}") from exc


def create_mailer(settings: Settings) -> Mailer:
    """The mailer the settings ask for: SMTP when SMTP_HOST is set, else none."""
    if settings.smtp_host is None:
        return NullMailer()
    return SmtpMailer(settings)

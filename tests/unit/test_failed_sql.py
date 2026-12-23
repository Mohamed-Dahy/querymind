"""The SQL a failed question last tried, on its exception (audit QM-15, agent/failed_sql.py)."""

import logging
import time

import pytest

from querymind.agent import failed_sql
from querymind.api import audit_trail
from querymind.safety.errors import UnsafeSqlError
from querymind.store.audit import AuditEntry
from querymind.store.errors import StoreUnavailableError
from tests.auth_helpers import TEST_USER


def test_the_first_note_is_kept_and_none_notes_nothing() -> None:
    exc = UnsafeSqlError("Only SELECT queries are allowed.")
    failed_sql.attach(exc, None)
    assert failed_sql.of(exc) is None

    failed_sql.attach(exc, "DELETE FROM orders")
    failed_sql.attach(exc, "SELECT 1")  # an outer run doesn't overwrite the inner one's

    assert failed_sql.of(exc) == "DELETE FROM orders"


def test_an_error_line_takes_the_noted_sql_unless_the_caller_gives_one() -> None:
    exc = UnsafeSqlError("Only SELECT queries are allowed.")
    failed_sql.attach(exc, "DELETE FROM orders")

    noted = audit_trail.for_error(
        exc, action="ask", user=TEST_USER, question="q", started=time.perf_counter()
    )
    given = audit_trail.for_error(
        exc, action="rerun", user=TEST_USER, question="q", started=0.0, sql="SELECT 2"
    )

    assert (noted.outcome, noted.sql) == ("unsafe_sql", "DELETE FROM orders")
    assert given.sql == "SELECT 2"


class DownAudit:
    def record(self, entry: AuditEntry) -> None:
        raise StoreUnavailableError("The audit log isn't available.")


def test_a_line_that_can_t_be_written_is_an_error_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = AuditEntry(action="ask", outcome="answer", user_id=TEST_USER.user_id, question="q")

    with caplog.at_level(logging.WARNING, logger="querymind.api.audit_trail"):
        audit_trail.write(DownAudit(), entry)  # type: ignore[arg-type]  # doesn't raise

    [record] = caplog.records
    assert record.levelno == logging.ERROR

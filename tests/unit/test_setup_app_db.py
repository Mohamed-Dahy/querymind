"""data/setup_app_db.py without a database: the action-list check and main's order (audit QM-23).

On the real database (locks, NOT VALID, VALIDATE): tests/integration/test_app_store.py.
"""

import logging
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import psycopg
import pytest
import setup_app_db
from psycopg import errors
from pydantic import SecretStr
from setup_app_db import _ACTIONS_SQL, AUDIT_ACTIONS, TABLES, actions_in


def test_actions_are_read_from_the_check_as_postgres_prints_it() -> None:
    printed = "CHECK ((action = ANY (ARRAY['ask'::text, 'rerun'::text, 'it''s'::text])))"
    assert actions_in(printed) == {"ask", "rerun", "it's"}


def test_the_list_setup_writes_reads_back_as_itself() -> None:
    # Else every run would think the list changed, and replace and re-check it each time.
    assert actions_in(f"CHECK (action IN ({_ACTIONS_SQL}))") == set(AUDIT_ACTIONS)


def test_no_table_statement_adds_a_constraint_to_an_existing_table() -> None:
    # ADD CONSTRAINT reads the whole table under a lock that stops even reads, until the commit.
    # A new one belongs in a function like _update_action_check: only when missing, NOT VALID.
    assert not [statement for statement in TABLES if "ADD CONSTRAINT" in statement]


class Steps:
    """What main() did, in order."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.done: list[str] = []
        self.fail_with = fail_with

    def set_up(self, conn: Any, **_kwargs: Any) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.done.append("set_up")

    def validate_pending(self, conn: Any) -> list[str]:
        self.done.append("validate")
        return ["audit_log_action_check"]


@pytest.fixture
def run_main(monkeypatch: pytest.MonkeyPatch) -> Any:
    def run(steps: Steps) -> tuple[int, list[str]]:
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.commit.side_effect = lambda: steps.done.append("commit")
        settings = SimpleNamespace(
            app_db_user="app",
            app_db_password=SecretStr("not-a-real-password"),
            postgres_db="querymind",
            admin_conninfo=lambda: "host=nowhere",
        )
        monkeypatch.setattr(sys, "argv", ["setup_app_db.py"])
        monkeypatch.setattr(setup_app_db, "get_settings", lambda: settings)
        monkeypatch.setattr(psycopg, "connect", lambda _conninfo: conn)
        monkeypatch.setattr(setup_app_db, "set_up", steps.set_up)
        monkeypatch.setattr(setup_app_db, "validate_pending", steps.validate_pending)
        return setup_app_db.main(), steps.done

    return run


def test_the_full_table_check_runs_after_the_commit(run_main: Any) -> None:
    code, done = run_main(Steps())
    # Validating inside set_up's transaction would scan under the ALTER's lock after all.
    assert (code, done) == (0, ["set_up", "commit", "validate"])


def test_a_busy_table_stops_setup_with_a_clear_message(
    run_main: Any, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR, logger="setup_app_db"):
        code, done = run_main(Steps(fail_with=errors.LockNotAvailable("lock timeout")))
    assert (code, done) == (1, [])
    assert "stayed in use for over 2s" in caplog.text and "Run it again" in caplog.text

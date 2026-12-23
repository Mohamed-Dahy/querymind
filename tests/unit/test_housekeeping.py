"""The daily clean-up's batching with a fake connection (store/housekeeping.py, audit QM-19/20).

What the deletes delete, on the real database: tests/integration/test_housekeeping.py.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest

from querymind.config import Settings
from querymind.store.errors import StoreUnavailableError
from querymind.store.housekeeping import BATCH, Housekeeping


class FakeConnection:
    """Answers each DELETE with the next row count of its table; records the commits."""

    def __init__(self, counts: dict[str, list[int]], *, error: Exception | None = None) -> None:
        self.counts = counts
        self.error = error
        self.log: list[str] = []

    def execute(self, query: bytes, params: dict[str, object]) -> Any:
        if self.error is not None:
            raise self.error
        table = next(name for name in self.counts if f"querymind_app.{name} " in query.decode())
        assert params["batch"] == BATCH and "LIMIT %(batch)s" in query.decode()
        self.log.append(table)
        return SimpleNamespace(rowcount=self.counts[table].pop(0))

    def commit(self) -> None:
        self.log.append("commit")


def housekeeping(conn: FakeConnection, settings: Settings) -> Housekeeping:
    @contextmanager
    def connect(_settings: Settings) -> Iterator[FakeConnection]:
        yield conn

    return Housekeeping(settings, connect=connect)  # type: ignore[arg-type]


@pytest.fixture
def settings() -> Settings:
    return Settings.model_construct(cache_ttl_days=30)


def test_each_table_is_deleted_in_batches_each_committed_until_one_comes_back_short(
    settings: Settings,
) -> None:
    conn = FakeConnection(
        {"answer_cache": [BATCH, 3], "refresh_tokens": [0], "email_checks": [BATCH, BATCH, 7]}
    )

    deleted = housekeeping(conn, settings).run(stop=lambda: False)

    assert deleted == {
        "answer_cache": BATCH + 3,
        "refresh_tokens": 0,
        "email_checks": 2 * BATCH + 7,
    }
    assert conn.log == [
        "answer_cache", "commit", "answer_cache", "commit",
        "refresh_tokens", "commit",
        "email_checks", "commit", "email_checks", "commit", "email_checks", "commit",
    ]  # fmt: skip


def test_a_stop_is_heard_between_batches(settings: Settings) -> None:
    conn = FakeConnection(
        {"answer_cache": [BATCH, BATCH], "refresh_tokens": [], "email_checks": []}
    )
    asked = iter([False, True])  # one batch, then the app is shutting down

    deleted = housekeeping(conn, settings).run(stop=lambda: next(asked, True))

    assert deleted == {"answer_cache": BATCH, "refresh_tokens": 0, "email_checks": 0}
    assert conn.log == ["answer_cache", "commit"]


def test_a_database_error_is_a_store_error(settings: Settings) -> None:
    conn = FakeConnection({}, error=psycopg.OperationalError("server closed the connection"))
    with pytest.raises(StoreUnavailableError):
        housekeeping(conn, settings).run(stop=lambda: False)

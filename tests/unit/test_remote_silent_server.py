"""A user's database that accepts the connection, then never answers (audit QM-12).

A tiny fake PostgreSQL server on 127.0.0.1 (no Docker): it completes the login, then reads every
query and replies nothing. Without the cap on each round trip (db/remote.CappedConnection),
psycopg would wait on the socket forever. Each call runs in a daemon thread, so a regression
fails the test instead of hanging the suite.
"""

import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from pydantic import SecretStr

from querymind.db import remote
from querymind.db.errors import DatabaseUnavailableError
from querymind.db.executor import execute_query
from querymind.db.remote import ConnectionSpec, check_read_only, connect_remote
from querymind.db.schema import read_schema
from querymind.safety.sql_validator import validate_sql

SSL_OR_GSS_REQUEST = {80877103, 80877104}
CAP = 1.0  # statement timeout 1 s + margin 0 s: the fake server never answers within it


def _message(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!i", len(body) + 4) + body


def _parameter(name: str, value: str) -> bytes:
    return _message(b"S", name.encode() + b"\0" + value.encode() + b"\0")


def _serve_once(listener: socket.socket) -> None:
    """Log the client in (trust), then swallow everything it sends and never reply."""
    client, _ = listener.accept()
    with client:
        while True:
            (length,) = struct.unpack("!i", client.recv(4, socket.MSG_WAITALL))
            body = client.recv(length - 4, socket.MSG_WAITALL)
            if struct.unpack("!i", body[:4])[0] in SSL_OR_GSS_REQUEST:
                client.sendall(b"N")  # no TLS, no GSS: the client goes on with the startup
                continue
            break
        client.sendall(
            _message(b"R", struct.pack("!i", 0))  # AuthenticationOk
            + _parameter("server_version", "16.0")
            + _parameter("client_encoding", "UTF8")
            + _parameter("standard_conforming_strings", "on")
            + _parameter("DateStyle", "ISO, MDY")
            + _parameter("integer_datetimes", "on")
            + _message(b"K", struct.pack("!ii", 1234, 5678))  # BackendKeyData
            + _message(b"Z", b"I")  # ReadyForQuery
        )
        while client.recv(4096):  # silence, until the client hangs up
            pass


@pytest.fixture
def silent_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[ConnectionSpec]:
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    monkeypatch.setattr(remote, "ALLOWED_PORTS", frozenset({port}))  # not 5432-5439: Docker's
    monkeypatch.setattr(remote, "WAIT_MARGIN_SECONDS", 0)
    threading.Thread(target=_serve_once, args=(listener,), daemon=True).start()
    yield ConnectionSpec(host="127.0.0.1", port=port, dbname="sales", user="r", sslmode="disable")
    listener.close()


def _run_capped(work: Callable[[Any], object], spec: ConnectionSpec) -> BaseException | None:
    """Run `work(conn)` in a daemon thread; the error it ended with. Fails if it's still stuck."""
    outcome: list[BaseException | None] = []

    def target() -> None:
        try:
            with connect_remote(
                spec, SecretStr("x"), allow_private=True, statement_timeout_s=CAP
            ) as conn:
                work(conn)
            outcome.append(None)
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(CAP * 5)
    assert not worker.is_alive(), "still waiting on a server that never answers"
    return outcome[0]


QUERY = validate_sql("SELECT 1 AS one", allowed_tables=set(), max_rows=10)


@pytest.mark.parametrize(
    "work",
    [
        pytest.param(lambda conn: execute_query(conn, QUERY, timeout_seconds=1), id="question"),
        pytest.param(read_schema, id="schema"),
        pytest.param(check_read_only, id="read-only-check"),
    ],
)
def test_a_server_that_never_answers_frees_the_thread_after_the_cap(
    silent_server: ConnectionSpec, work: Callable[[Any], object]
) -> None:
    started = time.monotonic()

    error = _run_capped(work, silent_server)

    assert isinstance(error, DatabaseUnavailableError)  # not fixable: no LLM retry
    assert "stopped answering" in str(error)
    assert time.monotonic() - started < CAP + 3

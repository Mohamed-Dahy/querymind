"""The watch and inbox endpoints (8.1, api/watches.py), on fakes: no database, no LLM."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from querymind.api.main import create_app
from querymind.db.executor import QueryResult
from querymind.scheduler.mailer import build_message
from querymind.store.conversations import Owner, SavedTurn
from querymind.store.errors import ConversationNotFoundError, TurnNotFoundError
from querymind.store.watches import MAX_WATCHES
from tests.auth_helpers import OTHER_USER, signed_in
from tests.watch_fakes import FakeAudit, FakePipeline, FakeWatches, a_watch, by_category, monthly

CONVERSATION = uuid4()
SAVED_SQL = "SELECT month, sales FROM monthly_sales"


class FakeConversations:
    """One conversation: turn 1 is an answer with SQL, turn 2 has none."""

    def get_turn(self, conversation_id: UUID, n: int, *, owner: Owner) -> SavedTurn:
        if conversation_id != CONVERSATION:
            raise ConversationNotFoundError("This conversation doesn't exist.")
        if n not in (1, 2):
            raise TurnNotFoundError("This turn doesn't exist.")
        return SavedTurn(
            n=n,
            question="Sales per month?",
            kind="answer" if n == 1 else "clarification",
            sql=SAVED_SQL if n == 1 else None,
            reply={},
            trace=[],
            created_at=datetime(2026, 11, 29, tzinfo=UTC),
        )

    def database_of(self, conversation_id: UUID, *, owner: Owner) -> tuple[bool, UUID | None]:
        return True, None


@contextmanager
def client(
    watches: FakeWatches, result: QueryResult | None = None, audit: FakeAudit | None = None
) -> Iterator[tuple[TestClient, FakePipeline]]:
    """The app on these fakes, started (`with`: the startup code puts them on the app)."""
    pipeline = FakePipeline(result or monthly(104))
    app = create_app(
        pipeline=pipeline,
        store=FakeConversations(),  # type: ignore[arg-type]
        watches=watches,  # type: ignore[arg-type]
        audit=audit,  # type: ignore[arg-type]
    )
    with TestClient(signed_in(app), raise_server_exceptions=False) as api:
        yield api, pipeline


def body(kind: str = "alert", **changes: object) -> dict[str, object]:
    return {
        "conversation_id": str(CONVERSATION),
        "n": 1,
        "kind": kind,
        "name": "Monthly sales",
        "schedule": {"every": "week", "weekday": 6, "hour": 9, "timezone": "Europe/Berlin"},
        **changes,
    }


def test_a_watch_takes_its_sql_from_the_saved_turn_and_runs_it_once() -> None:
    watches, audit = FakeWatches(), FakeAudit()
    with client(watches, audit=audit) as (api, pipeline):
        response = api.post("/watches", json=body())

        assert response.status_code == 201
        [saved] = watches.saved.values()
        assert saved.sql == SAVED_SQL
        assert saved.schedule.timezone == "Europe/Berlin"
        assert [call["sql"] for call in pipeline.calls] == [SAVED_SQL]  # the check run
        assert audit.lines[0].action == "watch_saved"


def test_the_client_can_t_send_sql() -> None:
    with client(FakeWatches()) as (api, _):
        response = api.post("/watches", json=body(sql="DROP TABLE orders"))

        assert response.status_code == 422
        assert response.json()["error"] == "invalid_request"


def test_a_bar_answer_can_be_a_report_but_not_an_alert() -> None:
    with client(FakeWatches(), result=by_category()) as (api, _):
        alert = api.post("/watches", json=body("alert"))
        report = api.post("/watches", json=body("report"))

        assert alert.status_code == 422
        assert alert.json()["error"] == "watch_needs_time_series"
        assert report.status_code == 201


def test_a_turn_without_sql_or_someone_else_s_conversation_is_not_found() -> None:
    with client(FakeWatches()) as (api, _):
        assert api.post("/watches", json=body(n=2)).json()["error"] == "turn_not_found"
        other = api.post("/watches", json=body(conversation_id=str(uuid4())))
        assert other.json()["error"] == "conversation_not_found"


def test_a_bad_schedule_is_refused() -> None:
    with client(FakeWatches()) as (api, _):
        response = api.post("/watches", json=body(schedule={"every": "minute"}))

        assert response.status_code == 422


def test_the_eleventh_watch_is_refused() -> None:
    watches = FakeWatches(*(a_watch() for _ in range(MAX_WATCHES)))
    with client(watches) as (api, _):
        response = api.post("/watches", json=body())

        assert response.status_code == 409
        assert response.json()["error"] == "watch_limit"


def test_someone_else_s_watch_is_not_found() -> None:
    theirs = a_watch(user_id=OTHER_USER.user_id, workspace_id=OTHER_USER.workspace_id)
    with client(FakeWatches(theirs)) as (api, _):
        assert api.post(f"/watches/{theirs.id}/run").json()["error"] == "watch_not_found"
        assert api.delete(f"/watches/{theirs.id}").status_code == 204  # nothing to delete: fine
        assert api.get("/watches").json() == {"watches": []}


def test_run_now_runs_it_and_gives_the_watch_back() -> None:
    watch = a_watch()
    watches = FakeWatches(watch)
    with client(watches, result=monthly(160)) as (api, _):
        response = api.post(f"/watches/{watch.id}/run")

        assert response.status_code == 200
        assert response.json()["last_status"].startswith("Unusual value")
        assert watches.items[0]["kind"] == "anomaly"


def test_the_inbox_lists_items_and_marks_them_read() -> None:
    watch = a_watch()
    watches = FakeWatches(watch)
    watches.add_item(watch, kind="report", title="Sales", body="Sales: 90.")
    with client(watches) as (api, _):
        inbox = api.get("/inbox").json()
        assert inbox["unread"] == 1
        assert inbox["items"][0]["body"] == "Sales: 90."
        item_id = inbox["items"][0]["id"]
        assert api.post(f"/inbox/{item_id}/read").status_code == 204
        assert api.post("/inbox/read-all").status_code == 204
        assert watches.runs == [{"read": UUID(item_id)}, {"read": None}]


def test_without_a_watch_store_alerts_are_unavailable() -> None:
    app = signed_in(create_app(pipeline=FakePipeline()))

    with TestClient(app, raise_server_exceptions=False) as api:
        response = api.get("/watches")

    assert response.status_code == 503


@pytest.mark.parametrize(
    "name", ["Sales\nBcc: x@evil.example", "Sales\rnow", "a\tb", "a\x00b", "a\u2028b", "a\u2029b"]
)
def test_a_name_with_a_line_break_or_control_character_is_refused(name: str) -> None:
    # Audit QM-11: the name goes into email subjects, and a subject can't hold a line break.
    watches = FakeWatches()
    with client(watches) as (api, _):
        response = api.post("/watches", json=body(name=name))

        assert response.status_code == 422
        assert "line breaks or control characters" in response.text
        assert watches.saved == {}


@pytest.mark.parametrize(
    "name",
    [
        "Ventes été",
        "Sales \u2013 weekly",
        "Team 👨\u200d👩\u200d👧 sales",
        "Sales\xa0Berlin",
        "販売",
    ],
)
def test_ordinary_names_are_kept_and_fit_an_email_subject(name: str) -> None:
    watches = FakeWatches()
    with client(watches) as (api, _):
        assert api.post("/watches", json=body(name=name)).status_code == 201

    [saved] = watches.saved.values()
    assert saved.name == name
    build_message(
        sender="a@example.com", to="b@example.com", subject=f"Unusual value: {name}", text="x"
    )

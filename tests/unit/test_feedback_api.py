"""👍/👎 and the review queue (9.5, api/feedback.py), on fakes: no database, no LLM."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from querymind.agent.schemas import LearnedExample
from querymind.api.main import create_app
from querymind.auth.tokens import AuthUser
from querymind.cache.answer_cache import CacheScope, MemoryAnswerCache
from querymind.store.conversations import Owner, SavedTurn
from querymind.store.errors import (
    ConversationNotFoundError,
    FeedbackNotFoundError,
    FeedbackStateError,
)
from querymind.store.feedback import Feedback, Rating, Status
from tests.auth_helpers import OTHER_USER, TEST_OWNER, TEST_USER, signed_in
from tests.unit.test_watches_api import CONVERSATION, SAVED_SQL, FakeConversations
from tests.watch_fakes import FakeAudit, FakePipeline, monthly

NOW = datetime(2026, 12, 4, tzinfo=UTC)


class FakeFeedback:
    """Ratings and examples in dicts, scoped by workspace like the real store."""

    def __init__(self) -> None:
        self.items: dict[UUID, tuple[UUID, Feedback]] = {}  # id → (workspace, rating)
        self.learned: dict[UUID, tuple[UUID, LearnedExample]] = {}

    def rate(
        self,
        owner: Owner,
        conversation_id: UUID,
        n: int,
        *,
        rating: Rating,
        comment: str | None,
        connection_id: UUID | None,
    ) -> Feedback:
        item = Feedback(
            id=uuid4(), conversation_id=conversation_id, n=n, rating=rating, comment=comment,
            status="new", connection_id=connection_id, question="Sales per month?",
            sql=SAVED_SQL, created_at=NOW,
        )  # fmt: skip
        self.items[item.id] = (owner.workspace_id, item)
        return item

    def unrate(self, owner: Owner, conversation_id: UUID, n: int) -> None:
        self.items.clear()

    def ratings(self, owner: Owner, conversation_id: UUID) -> dict[int, Feedback]:
        return {f.n: f for w, f in self.items.values() if w == owner.workspace_id}

    def for_review(
        self, workspace_id: UUID, *, rating: Rating | None = None, status: Status | None = None
    ) -> list[Feedback]:
        return [
            f
            for w, f in self.items.values()
            if w == workspace_id and rating in (None, f.rating) and status in (None, f.status)
        ]

    def get(self, workspace_id: UUID, feedback_id: UUID) -> Feedback:
        found = self.items.get(feedback_id)
        if found is None or found[0] != workspace_id:
            raise FeedbackNotFoundError("No such rating in this workspace.")
        return found[1]

    def approve(
        self, workspace_id: UUID, feedback_id: UUID, *, reviewer: UUID, sql: str,
        tables: Sequence[str],
    ) -> LearnedExample:  # fmt: skip
        item = self.get(workspace_id, feedback_id)
        if item.rating != 1:
            raise FeedbackStateError("Only an answer marked good can become an example.")
        example = LearnedExample(
            id=uuid4(), connection_id=item.connection_id, question=item.question, sql=sql,
            tables=list(tables), created_at=NOW,
        )  # fmt: skip
        self.learned[example.id] = (workspace_id, example)
        return example

    def dismiss(self, workspace_id: UUID, feedback_id: UUID, *, reviewer: UUID) -> Feedback:
        item = self.get(workspace_id, feedback_id).model_copy(update={"status": "dismissed"})
        self.items[feedback_id] = (workspace_id, item)
        return item

    def examples(self, workspace_id: UUID) -> list[LearnedExample]:
        return [e for w, e in self.learned.values() if w == workspace_id]

    def remove_example(self, workspace_id: UUID, example_id: UUID) -> LearnedExample | None:
        found = self.learned.get(example_id)
        if found is None or found[0] != workspace_id:
            return None
        del self.learned[example_id]
        return found[1]


@contextmanager
def client(
    feedback: FakeFeedback,
    *,
    user: object = TEST_USER,
    cache: MemoryAnswerCache | None = None,
    audit: FakeAudit | None = None,
    store: FakeConversations | None = None,
) -> Iterator[TestClient]:
    app = create_app(
        pipeline=FakePipeline(monthly(104)),
        store=store or FakeConversations(),  # type: ignore[arg-type]
        feedback=feedback,  # type: ignore[arg-type]
        answer_cache=cache,
        audit=audit,  # type: ignore[arg-type]
    )
    with TestClient(signed_in(app, user), raise_server_exceptions=False) as api:  # type: ignore[arg-type]
        yield api


def rate(api: TestClient, rating: int, n: int = 1, **extra: object) -> object:
    path = f"/conversations/{CONVERSATION}/turns/{n}/feedback"
    return api.put(path, json={"rating": rating, **extra})


# --- The asker ---------------------------------------------------------------------------------


def test_rating_an_answer_is_kept_and_audited() -> None:
    feedback, audit = FakeFeedback(), FakeAudit()
    with client(feedback, audit=audit) as api:
        response = rate(api, -1, comment="wrong year")
        mine = api.get(f"/conversations/{CONVERSATION}/feedback").json()

    assert response.status_code == 200  # type: ignore[attr-defined]
    assert mine == {"ratings": [{"n": 1, "rating": -1, "comment": "wrong year"}]}
    (line,) = audit.lines
    assert (line.action, line.outcome, line.sql) == ("feedback_given", "wrong", SAVED_SQL)


def test_only_an_answer_with_sql_can_be_rated() -> None:
    with client(FakeFeedback()) as api:
        assert rate(api, 1, n=2).json()["error"] == "turn_not_found"  # type: ignore[attr-defined]
        other = api.put(f"/conversations/{uuid4()}/turns/1/feedback", json={"rating": 1})
        assert other.json()["error"] == "conversation_not_found"


def test_a_rating_is_1_or_minus_1_and_a_comment_has_a_limit() -> None:
    with client(FakeFeedback()) as api:
        assert rate(api, 5).status_code == 422  # type: ignore[attr-defined]
        assert rate(api, -1, comment="x" * 501).status_code == 422  # type: ignore[attr-defined]


def test_a_wrong_answer_is_dropped_from_the_answer_cache() -> None:
    cache = MemoryAnswerCache()
    scope = CacheScope(connection_id=None, schema_tag="t")
    cache.store("Sales per month?", sql=SAVED_SQL, tables=[], scope=scope, embedding=None,
                cost_usd=None)  # fmt: skip
    with client(FakeFeedback(), cache=cache) as api:
        rate(api, 1)
        assert len(cache.entries) == 1  # a 👍 keeps it
        rate(api, -1)
    assert cache.entries == []


class OwnedConversations(FakeConversations):
    """The conversation is TEST_USER's in their workspace: anyone else gets the store's 404."""

    def get_turn(self, conversation_id: UUID, n: int, *, owner: Owner) -> SavedTurn:
        if owner != TEST_OWNER:
            raise ConversationNotFoundError("This conversation doesn't exist.")
        return super().get_turn(conversation_id, n, owner=owner)


def test_a_conversation_from_another_workspace_can_t_be_rated() -> None:
    # Audit QM-05: the same person, now in another workspace (switched, or removed from the first).
    elsewhere = AuthUser(
        user_id=TEST_USER.user_id, workspace_id=OTHER_USER.workspace_id, role="admin",
        email=TEST_USER.email,
    )  # fmt: skip
    feedback, audit = FakeFeedback(), FakeAudit()
    with client(feedback, user=elsewhere, audit=audit, store=OwnedConversations()) as api:
        response = rate(api, -1, comment="from elsewhere")

    assert response.json()["error"] == "conversation_not_found"  # type: ignore[attr-defined]
    assert feedback.items == {}  # never reached the store: no other workspace's queue gets it
    assert audit.lines == []


def test_a_rating_can_be_taken_back() -> None:
    feedback = FakeFeedback()
    with client(feedback) as api:
        rate(api, 1)
        assert api.delete(f"/conversations/{CONVERSATION}/turns/1/feedback").status_code == 204
    assert feedback.items == {}


# --- The reviewer ------------------------------------------------------------------------------


def test_an_admin_approves_a_good_answer_with_the_turn_s_own_sql() -> None:
    feedback, audit = FakeFeedback(), FakeAudit()
    with client(feedback, audit=audit) as api:
        rate(api, 1)
        (item,) = api.get("/admin/feedback?rating=good&status=new").json()["items"]
        example = api.post(f"/admin/feedback/{item['id']}/approve").json()
        listed = api.get("/admin/examples").json()["examples"]

    assert example["question"] == "Sales per month?"
    assert example["sql"].startswith(SAVED_SQL)  # the saved SQL, validated again
    assert example["tables"] == ["monthly_sales"]
    assert [e["id"] for e in listed] == [example["id"]]
    assert [line.action for line in audit.lines] == ["feedback_given", "example_approved"]


def test_a_wrong_answer_can_t_become_an_example_but_can_be_dismissed() -> None:
    with client(FakeFeedback()) as api:
        rate(api, -1)
        (item,) = api.get("/admin/feedback?rating=wrong").json()["items"]
        refused = api.post(f"/admin/feedback/{item['id']}/approve")
        dismissed = api.post(f"/admin/feedback/{item['id']}/dismiss").json()

    assert refused.status_code == 409
    assert refused.json()["error"] == "feedback_not_approvable"
    assert dismissed["status"] == "dismissed"


def test_an_example_can_be_removed() -> None:
    feedback = FakeFeedback()
    with client(feedback) as api:
        rate(api, 1)
        (item,) = api.get("/admin/feedback").json()["items"]
        example = api.post(f"/admin/feedback/{item['id']}/approve").json()
        assert api.delete(f"/admin/examples/{example['id']}").status_code == 204
        assert api.delete(f"/admin/examples/{example['id']}").status_code == 204  # gone is fine
    assert feedback.learned == {}


def test_the_review_routes_are_for_admins_of_the_same_workspace() -> None:
    feedback = FakeFeedback()
    with client(feedback) as api:
        rate(api, 1)
        (item,) = api.get("/admin/feedback").json()["items"]
    with client(feedback, user=OTHER_USER) as api:  # an analyst, in another workspace
        assert api.get("/admin/feedback").status_code == 403
        assert api.post(f"/admin/feedback/{item['id']}/approve").status_code == 403

"""Ratings and learned examples in the real app database (9.5, store/feedback.py).

Needs `data/setup_app_db.py` (CI runs it). Skipped when APP_DB_USER isn't set, like the other
app-storage tests.
"""

from uuid import UUID, uuid4

import pytest

from querymind.config import Settings
from querymind.store.conversations import ConversationStore, Owner
from querymind.store.errors import (
    ConversationNotFoundError,
    FeedbackNotFoundError,
    FeedbackStateError,
)
from querymind.store.feedback import FeedbackStore

pytestmark = pytest.mark.integration

SQL = "SELECT count(*) FROM orders WHERE order_date >= DATE '1997-01-01' LIMIT 1001"


@pytest.fixture
def stores(settings: Settings) -> tuple[ConversationStore, FeedbackStore]:
    if not settings.history_enabled:
        pytest.skip("APP_DB_USER isn't set: no app storage (see .env.example)")
    return ConversationStore(settings), FeedbackStore(settings)


def saved_answer(conversations: ConversationStore, owner: Owner, question: str) -> UUID:
    conversation = uuid4()
    conversations.save_turn(
        conversation, owner=owner, question=question, kind="answer", sql=SQL, reply={}
    )
    return conversation


def test_a_rating_is_one_per_turn_and_user_and_can_be_changed(
    stores: tuple[ConversationStore, FeedbackStore], owner: Owner
) -> None:
    conversations, feedback = stores
    conversation = saved_answer(conversations, owner, "How many orders in 1997?")

    feedback.rate(owner, conversation, 1, rating=-1, comment="wrong", connection_id=None)
    again = feedback.rate(owner, conversation, 1, rating=1, comment=None, connection_id=None)

    assert (again.rating, again.question, again.sql) == (1, "How many orders in 1997?", SQL)
    assert list(feedback.ratings(owner, conversation)) == [1]
    feedback.unrate(owner, conversation, 1)
    assert feedback.ratings(owner, conversation) == {}


def test_only_the_same_workspace_reviews_and_a_wrong_answer_is_never_an_example(
    stores: tuple[ConversationStore, FeedbackStore], owner: Owner, other_owner: Owner
) -> None:
    conversations, feedback = stores
    conversation = saved_answer(conversations, owner, "How many orders in 1997?")
    wrong = feedback.rate(owner, conversation, 1, rating=-1, comment=None, connection_id=None)

    assert [f.id for f in feedback.for_review(owner.workspace_id, rating=-1)] == [wrong.id]
    assert feedback.for_review(other_owner.workspace_id) == []
    with pytest.raises(FeedbackNotFoundError):
        feedback.get(other_owner.workspace_id, wrong.id)
    with pytest.raises(FeedbackStateError):
        feedback.approve(owner.workspace_id, wrong.id, reviewer=owner.user_id, sql=SQL, tables=[])
    assert feedback.dismiss(owner.workspace_id, wrong.id, reviewer=owner.user_id).status == (
        "dismissed"
    )


def test_an_approved_example_is_found_by_its_words_in_its_workspace_only(
    stores: tuple[ConversationStore, FeedbackStore], owner: Owner, other_owner: Owner
) -> None:
    conversations, feedback = stores
    conversation = saved_answer(conversations, owner, "How many orders were placed in 1997?")
    good = feedback.rate(owner, conversation, 1, rating=1, comment=None, connection_id=None)
    example = feedback.approve(
        owner.workspace_id, good.id, reviewer=owner.user_id, sql=SQL, tables=["orders"]
    )

    found = feedback.examples_for(owner.workspace_id, None, "orders placed last year", limit=3)
    assert [e.id for e in found] == [example.id]  # "orders" and "placed" match (stemmed)
    assert feedback.examples_for(owner.workspace_id, None, "the best customers", limit=3) == []
    assert feedback.examples_for(other_owner.workspace_id, None, "orders placed", limit=3) == []
    assert feedback.examples_for(owner.workspace_id, uuid4(), "orders placed", limit=3) == []

    assert feedback.remove_example(owner.workspace_id, example.id) is not None
    assert feedback.examples(owner.workspace_id) == []


def test_a_long_question_in_any_script_can_become_an_example(
    stores: tuple[ConversationStore, FeedbackStore], owner: Owner
) -> None:
    # Audit QM-22: 1,400 characters of Chinese are 4,200 bytes, past the 2,704 a plain unique
    # index takes; the index is on md5(question) now.
    conversations, feedback = stores
    question = "各城市的销售额" * 200
    conversation = saved_answer(conversations, owner, question)
    good = feedback.rate(owner, conversation, 1, rating=1, comment=None, connection_id=None)

    first = feedback.approve(
        owner.workspace_id, good.id, reviewer=owner.user_id, sql=SQL, tables=[]
    )
    again = feedback.approve(
        owner.workspace_id, good.id, reviewer=owner.user_id, sql=SQL, tables=["orders"]
    )

    assert first.question == question
    assert again.id == first.id and again.tables == ["orders"]  # the same example, updated
    assert feedback.remove_example(owner.workspace_id, first.id) is not None


def test_a_rating_stays_in_the_workspace_of_its_conversation(
    stores: tuple[ConversationStore, FeedbackStore], owner: Owner, owner_elsewhere: Owner
) -> None:
    """Audit QM-05: the same user, in another workspace, can't rate this conversation (it would
    reach that workspace's review queue), see their rating of it, or take that rating back."""
    conversations, feedback = stores
    conversation = saved_answer(conversations, owner, "How many orders in 1997?")
    mine = feedback.rate(owner, conversation, 1, rating=1, comment=None, connection_id=None)

    with pytest.raises(ConversationNotFoundError):
        feedback.rate(owner_elsewhere, conversation, 1, rating=-1, comment="x", connection_id=None)
    assert feedback.for_review(owner_elsewhere.workspace_id) == []
    assert feedback.ratings(owner_elsewhere, conversation) == {}
    feedback.unrate(owner_elsewhere, conversation, 1)  # not this workspace's: nothing happens
    assert [(f.id, f.rating) for f in feedback.ratings(owner, conversation).values()] == [
        (mine.id, 1)
    ]

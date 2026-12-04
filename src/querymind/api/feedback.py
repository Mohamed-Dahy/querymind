"""👍/👎 on answers and the review queue that turns good ones into examples (9.5).

The asker rates their own saved turns; only an admin of the same workspace reviews them. An
approved example is the saved turn's question and SQL (read here, never sent by a client),
checked again by the SQL validator. A 👎 also tells the answer cache (9.2) to forget that SQL, so
a wrong answer is never reused for the next person who asks the same thing.
"""

import logging
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from querymind.agent.schemas import LearnedExample
from querymind.api import audit_trail
from querymind.api.conversations import Store
from querymind.api.deps import AdminUser, CurrentUser, get_audit, owner_of
from querymind.api.schemas import ErrorResponse
from querymind.auth.tokens import AuthUser
from querymind.cache.answer_cache import AnswerCache
from querymind.safety.sql_validator import tables_read, validate_sql
from querymind.store.audit import Action, AuditEntry, AuditStore
from querymind.store.errors import FeedbackStateError, StoreUnavailableError, TurnNotFoundError
from querymind.store.feedback import COMMENT_MAX, Feedback, FeedbackStore, Rating, Status

logger = logging.getLogger(__name__)

router = APIRouter(tags=["feedback"])

EXAMPLE_ROWS = 100_000  # the validator's cap when an example's SQL is checked again

_ERRORS: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "Not logged in"},
    403: {"model": ErrorResponse, "description": "Not an admin (the review routes)"},
    404: {"model": ErrorResponse, "description": "No such turn, rating or example (of yours)"},
    409: {"model": ErrorResponse, "description": "A 👎 can't become an example"},
    422: {"model": ErrorResponse, "description": "An invalid body"},
    503: {"model": ErrorResponse, "description": "Feedback isn't available"},
}


class FeedbackBody(BaseModel):
    rating: Literal[1, -1] = Field(description="1 = a good answer (👍), -1 = a wrong one (👎)")
    comment: str | None = Field(
        default=None, max_length=COMMENT_MAX, description="What was wrong (optional)"
    )


class MyRating(BaseModel):
    n: int
    rating: int
    comment: str | None


class MyRatings(BaseModel):
    ratings: list[MyRating]


class FeedbackPage(BaseModel):
    items: list[Feedback]


class ExampleList(BaseModel):
    examples: list[LearnedExample]


def get_feedback(request: Request) -> FeedbackStore:
    """The feedback store created at startup.

    Raises:
        StoreUnavailableError: the app was started without it (HTTP 503).
    """
    feedback: FeedbackStore | None = getattr(request.app.state, "feedback", None)
    if feedback is None:
        raise StoreUnavailableError("Feedback isn't available on this server.")
    return feedback


def get_answer_cache(request: Request) -> AnswerCache | None:
    cache: AnswerCache | None = getattr(request.app.state, "answer_cache", None)
    return cache


Feedbacks = Annotated[FeedbackStore, Depends(get_feedback)]
Cache = Annotated[AnswerCache | None, Depends(get_answer_cache)]
Audit = Annotated[AuditStore | None, Depends(get_audit)]


# --- The asker ---------------------------------------------------------------------------------


@router.put(
    "/conversations/{conversation_id}/turns/{n}/feedback",
    response_model=MyRating,
    responses=_ERRORS,
)
def rate_turn(
    conversation_id: UUID,
    n: int,
    body: FeedbackBody,
    user: CurrentUser,
    store: Store,
    feedback: Feedbacks,
    cache: Cache,
    audit: Audit,
) -> MyRating:
    """Rate one of your answers: 👍 (it can become an example) or 👎 (with what was wrong).
    Rating again changes it."""
    owner = owner_of(user)
    turn = store.get_turn(conversation_id, n, owner=owner)  # 404 for someone else's
    if turn.kind != "answer" or turn.sql is None:
        raise TurnNotFoundError("Only an answer with SQL can be rated.")
    _, database = store.database_of(conversation_id, owner=owner)
    saved = feedback.rate(
        owner, conversation_id, n, rating=body.rating, comment=body.comment, connection_id=database
    )
    if body.rating == -1 and cache is not None:
        _forget(cache, database, turn.sql)
    audit_trail.write(
        audit,
        AuditEntry(
            action="feedback_given",
            outcome="good" if body.rating == 1 else "wrong",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            conversation_id=conversation_id,
            connection_id=database,
            question=turn.question,
            sql=turn.sql,
            detail=body.comment,
        ),
    )
    return MyRating(n=saved.n, rating=saved.rating, comment=saved.comment)


@router.delete(
    "/conversations/{conversation_id}/turns/{n}/feedback",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=_ERRORS,
)
def unrate_turn(conversation_id: UUID, n: int, user: CurrentUser, feedback: Feedbacks) -> None:
    """Take your rating back. Already gone is fine."""
    feedback.unrate(owner_of(user), conversation_id, n)


@router.get(
    "/conversations/{conversation_id}/feedback", response_model=MyRatings, responses=_ERRORS
)
def my_ratings(conversation_id: UUID, user: CurrentUser, feedback: Feedbacks) -> MyRatings:
    """Your ratings in one conversation, to show the thumbs as you left them."""
    ratings = feedback.ratings(owner_of(user), conversation_id)
    return MyRatings(
        ratings=[MyRating(n=r.n, rating=r.rating, comment=r.comment) for r in ratings.values()]
    )


# --- The reviewer (admins) ---------------------------------------------------------------------


@router.get("/admin/feedback", response_model=FeedbackPage, responses=_ERRORS)
def review_queue(
    user: AdminUser,
    feedback: Feedbacks,
    rating: Annotated[Literal["good", "wrong"] | None, Query()] = None,
    review: Annotated[Status | None, Query(alias="status")] = None,
) -> FeedbackPage:
    """This workspace's ratings, newest first: all, or only 👍/👎, or only one status."""
    wanted: Rating | None = 1 if rating == "good" else -1 if rating == "wrong" else None
    items = feedback.for_review(user.workspace_id, rating=wanted, status=review)
    return FeedbackPage(items=items)


@router.post(
    "/admin/feedback/{feedback_id}/approve", response_model=LearnedExample, responses=_ERRORS
)
def approve(
    feedback_id: UUID, user: AdminUser, feedback: Feedbacks, audit: Audit
) -> LearnedExample:
    """Make a 👍 answer a learned example: its question and SQL, shown to the LLM next time a
    close question is asked on the same database in this workspace."""
    item = feedback.get(user.workspace_id, feedback_id)
    if item.sql is None:
        raise FeedbackStateError("This answer has no SQL to learn from.")
    # Checked again (it was when it ran): one SELECT, allowed functions, no catalogs. Which
    # tables a user may see is checked each time an example is used (agent/graph.py).
    # The saved SQL keeps its own LIMIT (the validator only lowers one): the cap is generous.
    checked = validate_sql(item.sql, allowed_tables=tables_read(item.sql), max_rows=EXAMPLE_ROWS)
    example = feedback.approve(
        user.workspace_id,
        feedback_id,
        reviewer=user.user_id,
        sql=checked.sql,
        tables=sorted(checked.tables),
    )
    _review_line(audit, user, "example_approved", item)
    return example


@router.post("/admin/feedback/{feedback_id}/dismiss", response_model=Feedback, responses=_ERRORS)
def dismiss(feedback_id: UUID, user: AdminUser, feedback: Feedbacks, audit: Audit) -> Feedback:
    """Mark a rating reviewed, with nothing to keep."""
    item = feedback.dismiss(user.workspace_id, feedback_id, reviewer=user.user_id)
    _review_line(audit, user, "feedback_dismissed", item)
    return item


@router.get("/admin/examples", response_model=ExampleList, responses=_ERRORS)
def learned_examples(user: AdminUser, feedback: Feedbacks) -> ExampleList:
    """This workspace's learned examples, newest first."""
    return ExampleList(examples=feedback.examples(user.workspace_id))


@router.delete(
    "/admin/examples/{example_id}", status_code=status.HTTP_204_NO_CONTENT, responses=_ERRORS
)
def remove_example(example_id: UUID, user: AdminUser, feedback: Feedbacks, audit: Audit) -> None:
    """Stop using a learned example. Already gone is fine."""
    removed = feedback.remove_example(user.workspace_id, example_id)
    if removed is None:
        return
    audit_trail.write(
        audit,
        AuditEntry(
            action="example_removed",
            outcome="ok",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            connection_id=removed.connection_id,
            question=removed.question,
            sql=removed.sql,
        ),
    )


def _review_line(audit: AuditStore | None, user: AuthUser, action: Action, item: Feedback) -> None:
    audit_trail.write(
        audit,
        AuditEntry(
            action=action,
            outcome="ok",
            user_id=user.user_id,
            workspace_id=user.workspace_id,
            email=user.email,
            conversation_id=item.conversation_id,
            connection_id=item.connection_id,
            question=item.question,
            sql=item.sql,
        ),
    )


def _forget(cache: AnswerCache, database: UUID | None, sql: str) -> None:
    """A wrong answer's SQL must not be reused. A failure only leaves it until it expires."""
    try:
        cache.forget(database, sql)
    except Exception:
        logger.warning("answer cache not cleared after a 👎", exc_info=True)

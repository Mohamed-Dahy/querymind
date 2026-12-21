"""Fakes for the watch tests (8.1): a watch store, a pipeline, accounts and an audit log, all in
memory. No database, no LLM, no clock."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from querymind.auth.tokens import Role
from querymind.db.executor import QueryResult
from querymind.scheduler.schedule import Schedule, next_run
from querymind.store.accounts import Account
from querymind.store.audit import AuditEntry
from querymind.store.conversations import Owner
from querymind.store.errors import WatchLimitError, WatchNotFoundError
from querymind.store.watches import MAX_WATCHES, InboxItem, ItemKind, NewWatch, Watch
from tests.auth_helpers import TEST_USER

NOW = datetime(2026, 11, 29, 10, 15, tzinfo=UTC)
HOURLY = Schedule(every="hour")

# 20 ordinary months around 100, as rows of (month, sales).
NORMAL = [100 + n for n in (3, -2, 4, -5, 1, 0, -3, 2, 5, -4, 2, -1, 3, -2, -4, 1, 0, 4, -3, 2)]


def monthly(*newest: float, truncated: bool = False) -> QueryResult:
    """Monthly sales (a line chart): the normal months, then `newest`. In reverse order, as SQL
    without ORDER BY may give them: the runner must sort."""
    values = [*NORMAL, *newest]
    rows: list[list[Any]] = [[i + 1, float(v)] for i, v in enumerate(values)]
    return QueryResult(
        columns=["month", "sales"],
        rows=rows[::-1],
        row_count=len(rows),
        truncated=truncated,
        duration_ms=1,
        column_kinds=["number", "number"],
    )


def by_category() -> QueryResult:
    """Sales per category (a bar chart, not a line)."""
    return QueryResult(
        columns=["category", "sales"],
        rows=[["Dairy", 300.0], ["Seafood", 120.0]],
        row_count=2,
        truncated=False,
        duration_ms=1,
        column_kinds=["text", "number"],
    )


def a_watch(kind: str = "alert", **changes: Any) -> Watch:
    fields: dict[str, Any] = {
        "id": uuid4(),
        "user_id": TEST_USER.user_id,
        "workspace_id": TEST_USER.workspace_id,
        "connection_id": None,
        "kind": kind,
        "name": "Monthly sales",
        "question": "Sales per month?",
        "sql": "SELECT month, sales FROM monthly_sales",
        "schedule": HOURLY,
        "email": False,
        "next_run_at": NOW,
        "last_run_at": None,
        "last_status": None,
        "last_value": None,
        "failures": 0,
        "paused_reason": None,
        "created_at": NOW,
    }
    return Watch.model_validate({**fields, **changes})


class FakeWatches:
    """The watch store in memory. Notes every run and inbox item."""

    def __init__(self, *watches: Watch) -> None:
        self.saved: dict[UUID, Watch] = {w.id: w for w in watches}
        self.runs: list[dict[str, Any]] = []
        self.items: list[dict[str, Any]] = []
        self.due: list[Watch] = []
        self.given_back: list[Watch] = []

    def _mine(self, watch_id: UUID, owner: Owner) -> Watch:
        watch = self.saved.get(watch_id)
        if watch is None or (watch.user_id, watch.workspace_id) != (
            owner.user_id,
            owner.workspace_id,
        ):
            raise WatchNotFoundError("This watch doesn't exist.")
        return watch

    def add(self, new: NewWatch, *, owner: Owner, now: datetime) -> Watch:
        if len(self.saved) >= MAX_WATCHES:
            raise WatchLimitError(f"You already have {MAX_WATCHES} watches.")
        watch = a_watch(
            **new.model_dump(),
            user_id=owner.user_id,
            workspace_id=owner.workspace_id,
            next_run_at=next_run(new.schedule, now),
        )
        self.saved[watch.id] = watch
        return watch

    def watches(self, *, owner: Owner) -> list[Watch]:
        return [w for w in self.saved.values() if w.user_id == owner.user_id]

    def get(self, watch_id: UUID, *, owner: Owner) -> Watch:
        return self._mine(watch_id, owner)

    def remove(self, watch_id: UUID, *, owner: Owner) -> None:
        self._mine(watch_id, owner)
        del self.saved[watch_id]

    def resume(self, watch_id: UUID, *, owner: Owner, now: datetime) -> Watch:
        watch = self._mine(watch_id, owner).model_copy(
            update={"paused_reason": None, "failures": 0}
        )
        self.saved[watch_id] = watch
        return watch

    def claim_due(self, now: datetime) -> list[Watch]:
        due, self.due = self.due, []
        return due

    def give_back(self, watches: list[Watch], *, claimed_at: datetime) -> None:
        self.given_back.extend(watches)

    def record_run(self, watch_id: UUID, **run: Any) -> None:
        self.runs.append({"watch_id": watch_id, **run})
        if watch_id in self.saved:
            self.saved[watch_id] = self.saved[watch_id].model_copy(
                update={
                    "last_status": run["status"],
                    "failures": run["failures"],
                    "paused_reason": run.get("paused_reason"),
                }
            )

    def add_item(
        self,
        watch: Watch,
        *,
        kind: ItemKind,
        title: str,
        body: str,
        numbers: dict[str, Any] | None = None,
    ) -> None:
        self.items.append(
            {"watch_id": watch.id, "kind": kind, "title": title, "body": body, "numbers": numbers}
        )

    def inbox(self, *, owner: Owner) -> tuple[list[InboxItem], int]:
        items = [
            InboxItem(
                id=uuid4(), created_at=NOW, read_at=None, **{**i, "numbers": i["numbers"] or {}}
            )
            for i in self.items
        ]
        return items, len(items)

    def mark_read(self, item_id: UUID | None, *, owner: Owner, at: datetime) -> None:
        self.runs.append({"read": item_id})


class FakePipeline:
    """`rerun` gives `result` (or raises `error`) and notes how it was called."""

    def __init__(self, result: QueryResult | None = None, error: Exception | None = None) -> None:
        self.result = result or monthly(104)
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def forget(self, conversation_id: str) -> None: ...

    def rerun(self, question: str, sql: str, **options: Any) -> QueryResult:
        self.calls.append({"question": question, "sql": sql, **options})
        if self.error is not None:
            raise self.error
        return self.result


class FakeAccounts:
    """The owner's account, with `role`; `gone=True`: no longer a member."""

    def __init__(self, role: Role = "admin", *, gone: bool = False) -> None:
        self.role = role
        self.gone = gone

    def account(self, user_id: UUID, workspace_id: UUID) -> Account | None:
        if self.gone:
            return None
        return Account(
            user_id=user_id,
            email=TEST_USER.email,
            workspace_id=workspace_id,
            workspace_name="Test",
            role=self.role,
        )


class FakeAudit:
    def __init__(self) -> None:
        self.lines: list[AuditEntry] = []

    def record(self, entry: AuditEntry) -> None:
        self.lines.append(entry)

"""Watches and the inbox on the real app database (8.1, store/watches.py).

Needs `data/setup_app_db.py` (CI runs it). Skipped when APP_DB_USER isn't set, like the other
app-storage tests.
"""

from datetime import UTC, datetime, timedelta

import pytest

from querymind.config import Settings
from querymind.scheduler.schedule import Schedule
from querymind.store.conversations import Owner
from querymind.store.errors import WatchLimitError, WatchNotFoundError
from querymind.store.watches import MAX_WATCHES, NewWatch, WatchStore

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 29, 10, 15, tzinfo=UTC)
HOURLY = Schedule(every="hour")


@pytest.fixture
def store(settings: Settings) -> WatchStore:
    if not settings.history_enabled:
        pytest.skip("APP_DB_USER isn't set: no app storage (see .env.example)")
    return WatchStore(settings)


def new(name: str = "Monthly sales") -> NewWatch:
    return NewWatch(
        kind="alert",
        name=name,
        question="Sales per month in 1997?",
        sql="SELECT 1 AS month, 2 AS sales",
        connection_id=None,
        schedule=HOURLY,
    )


def test_a_watch_is_saved_with_its_first_run_and_scoped_to_its_owner(
    store: WatchStore, owner: Owner, other_owner: Owner
) -> None:
    watch = store.add(new(), owner=owner, now=NOW)

    assert watch.next_run_at == datetime(2026, 11, 29, 11, tzinfo=UTC)
    assert watch.schedule == HOURLY
    assert [w.id for w in store.watches(owner=owner)] == [watch.id]
    assert store.watches(owner=other_owner) == []
    with pytest.raises(WatchNotFoundError):
        store.get(watch.id, owner=other_owner)
    store.remove(watch.id, owner=other_owner)  # someone else's: nothing happens
    assert store.get(watch.id, owner=owner).id == watch.id


def test_a_due_watch_is_claimed_once_and_moved_on(store: WatchStore, owner: Owner) -> None:
    watch = store.add(new(), owner=owner, now=NOW)
    later = NOW + timedelta(hours=1)

    first = [w.id for w in store.claim_due(later, limit=1000)]
    second = [w.id for w in store.claim_due(later, limit=1000)]

    assert watch.id in first
    assert watch.id not in second  # already claimed: its next run is an hour on
    assert store.get(watch.id, owner=owner).next_run_at == datetime(2026, 11, 29, 12, tzinfo=UTC)


def test_a_claimed_watch_given_back_is_due_again(store: WatchStore, owner: Owner) -> None:
    # Audit QM-14: the server stopped before running it; the next start must run it.
    watch = store.add(new(), owner=owner, now=NOW)
    later = NOW + timedelta(hours=1)
    [claimed] = [w for w in store.claim_due(later, limit=1000) if w.id == watch.id]

    store.give_back([claimed], claimed_at=later)

    assert store.get(watch.id, owner=owner).next_run_at == claimed.next_run_at
    assert watch.id in [w.id for w in store.claim_due(later, limit=1000)]


def test_giving_back_leaves_a_watch_that_changed_since(store: WatchStore, owner: Owner) -> None:
    watch = store.add(new(), owner=owner, now=NOW)
    later = NOW + timedelta(hours=1)
    [claimed] = [w for w in store.claim_due(later, limit=1000) if w.id == watch.id]
    moved = store.resume(watch.id, owner=owner, now=later + timedelta(days=1))  # a new next run

    store.give_back([claimed], claimed_at=later)

    assert store.get(watch.id, owner=owner).next_run_at == moved.next_run_at


def test_a_paused_watch_is_not_claimed_until_resumed(store: WatchStore, owner: Owner) -> None:
    watch = store.add(new(), owner=owner, now=NOW)
    store.record_run(watch.id, at=NOW, status="failed", failures=3, paused_reason="3 failures")
    later = NOW + timedelta(hours=2)

    assert watch.id not in [w.id for w in store.claim_due(later, limit=1000)]
    resumed = store.resume(watch.id, owner=owner, now=later)
    assert (resumed.paused_reason, resumed.failures) == (None, 0)


def test_a_run_keeps_the_last_number_when_it_has_none(store: WatchStore, owner: Owner) -> None:
    watch = store.add(new(), owner=owner, now=NOW)

    store.record_run(watch.id, at=NOW, status="ok", failures=0, value=41_200.0)
    store.record_run(watch.id, at=NOW, status="failed", failures=1)

    saved = store.get(watch.id, owner=owner)
    assert (saved.last_value, saved.last_status, saved.failures) == (41_200.0, "failed", 1)


def test_the_eleventh_watch_is_refused(store: WatchStore, owner: Owner) -> None:
    for i in range(MAX_WATCHES):
        store.add(new(f"Watch {i}"), owner=owner, now=NOW)

    with pytest.raises(WatchLimitError):
        store.add(new("One too many"), owner=owner, now=NOW)


def test_the_inbox_counts_unread_items_and_marks_them_read(
    store: WatchStore, owner: Owner, other_owner: Owner
) -> None:
    watch = store.add(new(), owner=owner, now=NOW)
    store.add_item(watch, kind="anomaly", title="Unusual sales", body="160 is far above 100.")
    store.add_item(watch, kind="report", title="Sales", body="Sales: 90.", numbers={"value": 90})

    items, unread = store.inbox(owner=owner)
    assert (len(items), unread) == (2, 2)
    assert store.inbox(owner=other_owner) == ([], 0)

    store.mark_read(items[0].id, owner=other_owner, at=NOW)  # someone else's: nothing changes
    store.mark_read(items[0].id, owner=owner, at=NOW)
    assert store.inbox(owner=owner)[1] == 1
    store.mark_read(None, owner=owner, at=NOW)
    assert store.inbox(owner=owner)[1] == 0


def test_deleting_a_watch_deletes_its_inbox_items(store: WatchStore, owner: Owner) -> None:
    watch = store.add(new(), owner=owner, now=NOW)
    store.add_item(watch, kind="report", title="Sales", body="Sales: 90.")

    store.remove(watch.id, owner=owner)

    assert store.inbox(owner=owner) == ([], 0)

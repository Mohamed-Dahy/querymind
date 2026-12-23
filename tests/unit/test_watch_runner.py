"""One scheduled run of a watch (8.1, scheduler/runner.py), on fakes: no database, no LLM."""

import logging
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from querymind.db.errors import DatabaseUnavailableError
from querymind.db.executor import QueryResult
from querymind.scheduler.mailer import MailError
from querymind.scheduler.runner import MAX_FAILURES, WatchRunner
from querymind.store.errors import StoreUnavailableError
from querymind.store.watches import Watch
from tests.auth_helpers import TEST_USER
from tests.watch_fakes import (
    NOW,
    FakeAccounts,
    FakeAudit,
    FakePipeline,
    FakeWatches,
    a_watch,
    by_category,
    monthly,
)


def run(
    watch: Watch, pipeline: FakePipeline, accounts: FakeAccounts | None = None
) -> tuple[Any, FakeWatches, FakeAudit]:
    watches, audit = FakeWatches(watch), FakeAudit()
    runner = WatchRunner(
        watches=watches,
        pipeline=pipeline,
        audit=audit,  # type: ignore[arg-type]
        accounts=accounts or FakeAccounts(),
    )
    return runner.run(watch, NOW), watches, audit


def test_a_planted_spike_puts_one_alert_in_the_inbox() -> None:
    result, watches, _ = run(a_watch(), FakePipeline(monthly(160)))

    assert result.fired
    [item] = watches.items
    assert item["kind"] == "anomaly"
    assert item["title"] == "Unusual: Monthly sales"
    assert item["body"].startswith("sales on 21: 160 is far above the usual")
    [finding] = item["numbers"]["findings"]
    assert (finding["at"], finding["value"], finding["direction"]) == ("21", 160.0, "up")
    assert "rows" not in item["numbers"]


def test_normal_data_writes_nothing_to_the_inbox() -> None:
    result, watches, _ = run(a_watch(), FakePipeline(monthly(104)))

    assert not result.fired
    assert watches.items == []
    assert watches.runs[0]["status"].startswith("Normal: 104 is within the usual range")
    assert watches.runs[0]["failures"] == 0


def test_a_cut_off_result_is_not_checked() -> None:
    result, watches, _ = run(a_watch(), FakePipeline(monthly(160, truncated=True)))

    assert not result.fired
    assert watches.items == []
    assert result.status.startswith("Too many rows to check")


def test_an_answer_that_is_no_longer_a_line_is_not_checked() -> None:
    result, _, _ = run(a_watch(), FakePipeline(by_category()))

    assert not result.fired and not result.failed
    assert result.status.startswith("Nothing to check")


def test_a_report_writes_its_sentence_every_time_and_remembers_the_number() -> None:
    watch = a_watch("report", name="Sales by category", last_value=400.0)

    result, watches, _ = run(watch, FakePipeline(by_category()))

    [item] = watches.items
    assert item["kind"] == "report"
    assert item["body"] == (
        "Sales by category: total 420, up 5% since the last report. Top: Dairy 300, Seafood 120."
    )
    assert watches.runs[0]["value"] == 420.0
    assert result.status == item["body"]


def test_it_runs_as_the_owner_with_today_s_role() -> None:
    pipeline = FakePipeline(monthly(104))

    run(a_watch(), pipeline, FakeAccounts(role="viewer"))

    [call] = pipeline.calls
    assert call["sql"] == "SELECT month, sales FROM monthly_sales"
    assert call["mask_pii"] is True  # a viewer's personal data is masked (5.4)


def test_an_owner_who_left_the_workspace_pauses_the_watch() -> None:
    pipeline = FakePipeline()

    result, watches, audit = run(a_watch(), pipeline, FakeAccounts(gone=True))

    assert result.paused
    assert pipeline.calls == []  # nothing ran on their behalf
    assert watches.runs[0]["paused_reason"].startswith("Paused: you're no longer a member")
    assert watches.items[0]["kind"] == "paused"
    assert audit.lines[0].outcome == "paused"


def test_a_failure_is_counted_and_the_third_in_a_row_pauses() -> None:
    down = FakePipeline(error=DatabaseUnavailableError("The database isn't reachable."))

    first, watches, _ = run(a_watch(failures=0), down)
    assert first.failed and not first.paused
    assert watches.runs[0]["failures"] == 1
    assert watches.items == []

    third, watches, _ = run(a_watch(failures=MAX_FAILURES - 1), down)
    assert third.paused
    assert watches.runs[0]["paused_reason"].startswith("Paused after 3 failed runs in a row")
    assert watches.items[0]["kind"] == "paused"


def test_every_run_gets_an_audit_line_with_its_sql() -> None:
    _, _, ok = run(a_watch(), FakePipeline(monthly(104)))
    down = FakePipeline(error=DatabaseUnavailableError("The database isn't reachable."))
    _, _, failed = run(a_watch(), down)

    [line] = ok.lines
    assert (line.action, line.outcome) == ("watch_ran", "ok")
    assert line.sql == "SELECT month, sales FROM monthly_sales"
    assert line.row_count == 21
    [line] = failed.lines
    assert (line.action, line.outcome) == ("watch_ran", "db_unavailable")


# --- Email (8.3) ---


class CheckedEmails:
    def __init__(self, checked: bool) -> None:
        self.at = NOW if checked else None

    def checked(self, user_id: UUID) -> datetime | None:
        return self.at


class FakeMailer:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.fail = fail

    @property
    def enabled(self) -> bool:
        return True

    def send(self, to: str, subject: str, text: str) -> None:
        if self.fail:
            raise MailError("Email not sent: SMTPServerDisconnected")
        self.sent.append((to, subject, text))


def run_with_email(
    watch: Watch, result: QueryResult, *, checked: bool = True, fail: bool = False
) -> tuple[Any, FakeWatches, FakeMailer]:
    watches, mailer = FakeWatches(watch), FakeMailer(fail=fail)
    runner = WatchRunner(
        watches=watches,
        pipeline=FakePipeline(result),
        accounts=FakeAccounts(),
        mailer=mailer,
        emails=CheckedEmails(checked),
        app_base_url="https://querymind.example/",
    )
    return runner.run(watch, NOW), watches, mailer


def test_an_alert_emails_the_numbers_but_no_label_from_the_rows() -> None:
    _, _, mailer = run_with_email(a_watch(email=True), monthly(160))

    [(to, subject, text)] = mailer.sent
    assert (to, subject) == (TEST_USER.email, "Unusual value: Monthly sales")
    assert text.startswith("Monthly sales: an unusual value. sales is 160, usually about 100.15.")
    assert " on 21" not in text  # the point's label stays in the app
    assert "https://querymind.example/alerts" in text


def test_a_report_emails_its_short_form_without_bar_labels() -> None:
    watch = a_watch("report", name="Sales by category", email=True, last_value=400.0)

    _, watches, mailer = run_with_email(watch, by_category())

    [(_, subject, text)] = mailer.sent
    assert subject == "Sales by category"
    assert text.startswith("Sales by category: total 420, up 5% since the last report.")
    assert "Dairy" not in text
    assert "Dairy" in watches.items[0]["body"]  # the inbox has the full sentence


def test_no_email_unless_asked_for_and_the_address_is_checked() -> None:
    _, _, not_asked = run_with_email(a_watch(email=False), monthly(160))
    _, watches, unchecked = run_with_email(a_watch(email=True), monthly(160), checked=False)
    _, _, quiet = run_with_email(a_watch(email=True), monthly(104))

    assert not_asked.sent == []
    assert unchecked.sent == []
    assert watches.items[0]["kind"] == "anomaly"  # the inbox still has it
    assert quiet.sent == []  # nothing unusual: nothing to say


def test_a_mail_failure_doesn_t_fail_the_run() -> None:
    result, watches, _ = run_with_email(a_watch(email=True), monthly(160), fail=True)

    assert result.fired and not result.failed
    assert watches.runs[0]["failures"] == 0
    assert len(watches.items) == 1


# --- Audit first: a step after the SQL can't cost the run its audit line (audit QM-11) ---


class InboxDown(FakeWatches):
    def add_item(self, watch: Watch, **item: Any) -> None:
        raise StoreUnavailableError("The store is down.")


class RecordDown(FakeWatches):
    def record_run(self, watch_id: UUID, **run: Any) -> None:
        raise StoreUnavailableError("The store is down.")


class BadHeaderMailer(FakeMailer):
    def send(self, to: str, subject: str, text: str) -> None:
        raise ValueError("Header values may not contain linefeed or carriage return characters")


DOWN = DatabaseUnavailableError("The database isn't reachable.")


@pytest.mark.parametrize(
    ("watches_type", "pipeline", "accounts", "mailer", "outcome"),
    [
        pytest.param(InboxDown, FakePipeline(monthly(160)), FakeAccounts(), None, "ok", id="inbox"),
        pytest.param(
            FakeWatches,
            FakePipeline(monthly(160)),
            FakeAccounts(),
            BadHeaderMailer(),
            "ok",
            id="email",
        ),
        pytest.param(
            RecordDown, FakePipeline(monthly(160)), FakeAccounts(), None, "ok", id="record"
        ),
        pytest.param(
            RecordDown,
            FakePipeline(error=DOWN),
            FakeAccounts(),
            None,
            "db_unavailable",
            id="record-after-a-failed-run",
        ),
        pytest.param(
            InboxDown,
            FakePipeline(error=DOWN),
            FakeAccounts(),
            None,
            "db_unavailable",
            id="paused-item-after-a-failed-run",
        ),
        pytest.param(
            RecordDown,
            FakePipeline(),
            FakeAccounts(gone=True),
            None,
            "paused",
            id="record-on-pause",
        ),
    ],
)
def test_a_failing_step_after_the_run_still_leaves_one_audit_line(
    watches_type: type[FakeWatches],
    pipeline: FakePipeline,
    accounts: FakeAccounts,
    mailer: FakeMailer | None,
    outcome: str,
) -> None:
    watch = a_watch(email=mailer is not None, failures=MAX_FAILURES - 1)
    watches, audit = watches_type(watch), FakeAudit()
    runner = WatchRunner(
        watches=watches,
        pipeline=pipeline,
        audit=audit,  # type: ignore[arg-type]
        accounts=accounts,
        mailer=mailer,
        emails=CheckedEmails(True),
    )

    runner.run(watch, NOW)  # doesn't raise

    [line] = audit.lines
    assert (line.action, line.outcome) == ("watch_ran", outcome)
    if outcome != "paused":  # a pause runs nothing: no SQL to note
        assert line.sql == watch.sql


def test_one_failing_step_doesn_t_skip_the_others() -> None:
    inbox_down = InboxDown(a_watch())
    WatchRunner(
        watches=inbox_down, pipeline=FakePipeline(monthly(160)), accounts=FakeAccounts()
    ).run(a_watch(), NOW)
    mail_down = FakeWatches(a_watch(email=True))
    WatchRunner(
        watches=mail_down,
        pipeline=FakePipeline(monthly(160)),
        accounts=FakeAccounts(),
        mailer=BadHeaderMailer(),
        emails=CheckedEmails(True),
    ).run(a_watch(email=True), NOW)

    assert inbox_down.runs[0]["failures"] == 0  # the run is still recorded
    assert len(mail_down.items) == 1 and len(mail_down.runs) == 1


class AuditDown(FakeAudit):
    def record(self, entry: Any) -> None:
        raise StoreUnavailableError("The audit store is down.")


def test_an_audit_store_that_is_down_doesn_t_skip_the_inbox_or_the_status() -> None:
    watch = a_watch()
    watches = FakeWatches(watch)
    WatchRunner(
        watches=watches,
        pipeline=FakePipeline(monthly(160)),
        audit=AuditDown(),  # type: ignore[arg-type]
        accounts=FakeAccounts(),
    ).run(watch, NOW)

    assert len(watches.items) == 1
    assert len(watches.runs) == 1


def test_a_result_that_can_t_be_checked_is_still_audited_as_a_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr("querymind.scheduler.runner.describe_report", broken)

    result, watches, audit = run(a_watch("report"), FakePipeline(by_category()))

    [line] = audit.lines
    assert (line.action, line.outcome, line.sql) == ("watch_ran", "ok", a_watch().sql)
    assert result.status == "Ran, but its result couldn't be checked."
    assert watches.runs[0]["status"] == result.status
    assert watches.runs[0]["failures"] == 0
    assert watches.items == []


def test_a_result_that_can_t_be_checked_is_logged_without_the_error_s_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Audit QM-16: an exception's message can quote a row value; the frames say where it broke.
    def broken(*args: Any, **kwargs: Any) -> None:
        value = "ana@" + "example.com"  # a row value: in the message, not in the code's text
        raise ValueError(f"could not read {value!r}")

    monkeypatch.setattr("querymind.scheduler.runner.describe_report", broken)

    with caplog.at_level(logging.ERROR, logger="querymind.scheduler.runner"):
        run(a_watch("report"), FakePipeline(by_category()))

    [record] = caplog.records
    assert record.getMessage() == "watch result not checked"
    assert record.__dict__["error"] == "ValueError"
    assert "broken" in record.__dict__["trace"]  # the frame where it failed
    assert record.exc_info is None
    assert "ana@example.com" not in str(record.__dict__)

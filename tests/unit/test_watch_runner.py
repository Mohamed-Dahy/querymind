"""One scheduled run of a watch (8.1, scheduler/runner.py), on fakes: no database, no LLM."""

from datetime import datetime
from typing import Any
from uuid import UUID

from querymind.db.errors import DatabaseUnavailableError
from querymind.db.executor import QueryResult
from querymind.scheduler.mailer import MailError
from querymind.scheduler.runner import MAX_FAILURES, WatchRunner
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

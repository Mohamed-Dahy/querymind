"""One scheduled run of a watch (8.1): re-run its frozen SQL as its owner, then check or report.

    runner.run(watch, now)            # the scheduler's loop: looks the owner up first
    runner.run_as(watch, user, now)   # "Run now" in the API: the logged-in owner

Each run, in order:
1. **Who.** The owner's account in the watch's workspace, with their role of **today**. If they
   left the workspace (or the account is off) the watch pauses: it must not keep reading a
   database for someone who lost access.
2. **Fresh rows.** The saved SQL runs again through `api/rerun.py`: validated again, as the
   read-only role, with today's table permissions (5.2), masking (5.4) and rows (5.3). No LLM.
3. **What it means.** An *alert* takes each line of the chart (sorted by time) and asks
   `insights/anomaly.py` whether the newest point is unusual; only then is there an inbox item.
   A *report* always writes one: `insights/report.py`'s sentence.
4. **Records.** How it went on the watch (`record_run`), and one `watch_ran` line in the audit
   log (CLAUDE.md §8.7: every SQL that runs is audited, scheduled or not).

A failed run counts; after MAX_FAILURES in a row the watch pauses, with a note in the inbox, so a
broken watch doesn't fail every hour forever. Any success resets the count.
"""

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from querymind.agent.registry import PipelineRegistry
from querymind.api import audit_trail
from querymind.api.deps import ManagesConversations
from querymind.api.errors import error_response
from querymind.api.rerun import rerun_for
from querymind.auth.tokens import AuthUser
from querymind.db.executor import QueryResult
from querymind.insights.anomaly import Verdict, detect
from querymind.insights.change import format_number
from querymind.insights.charts import ChartSpec, line_points, pick_chart
from querymind.insights.report import describe_report
from querymind.scheduler.mailer import Mailer, MailError
from querymind.store.accounts import Account
from querymind.store.audit import AuditEntry, AuditStore
from querymind.store.errors import StoreError
from querymind.store.row_scope import RowScopeStore
from querymind.store.table_access import TableAccessStore
from querymind.store.watches import ItemKind, Watch

logger = logging.getLogger(__name__)

MAX_FAILURES = 3  # failed runs in a row before a watch pauses

_OWNER_GONE = "Paused: you're no longer a member of this workspace, so it can't run as you."


class RecordsRuns(Protocol):
    """What the runner writes to (store/watches.py WatchStore, or a test fake)."""

    def record_run(
        self,
        watch_id: UUID,
        *,
        at: datetime,
        status: str,
        failures: int,
        value: float | None = None,
        paused_reason: str | None = None,
    ) -> None: ...

    def add_item(
        self,
        watch: Watch,
        *,
        kind: ItemKind,
        title: str,
        body: str,
        numbers: dict[str, Any] | None = None,
    ) -> None: ...


class ChecksEmails(Protocol):
    """Whether an address is checked (store/email_checks.py EmailCheckStore, or a test fake)."""

    def checked(self, user_id: UUID) -> datetime | None: ...


class FindsAccounts(Protocol):
    """The owner's account today (store/accounts.py AccountStore, or a test fake)."""

    def account(self, user_id: UUID, workspace_id: UUID) -> Account | None: ...


@dataclass(frozen=True)
class RunResult:
    """How one run went (the loop logs it; tests check it)."""

    status: str
    fired: bool = False  # an alert found an unusual value
    failed: bool = False
    paused: bool = False


class WatchRunner:
    """Runs watches. Built once by the app (the loop), or per request ("Run now")."""

    def __init__(
        self,
        *,
        watches: RecordsRuns,
        pipeline: ManagesConversations,
        pipelines: PipelineRegistry | None = None,
        access: TableAccessStore | None = None,
        scopes: RowScopeStore | None = None,
        audit: AuditStore | None = None,
        accounts: FindsAccounts | None = None,
        mailer: Mailer | None = None,
        emails: ChecksEmails | None = None,
        app_base_url: str = "http://localhost:5173",
    ) -> None:
        self._watches = watches
        self._pipeline = pipeline
        self._pipelines = pipelines
        self._access = access
        self._scopes = scopes
        self._audit = audit
        self._accounts = accounts
        self._mailer = mailer
        self._emails = emails
        self._app_base_url = app_base_url.rstrip("/")

    def run(self, watch: Watch, now: datetime) -> RunResult:
        """A scheduled run: as the owner, with their role of today."""
        if self._accounts is None:
            raise RuntimeError("A scheduled run needs the account store to find its owner.")
        account = self._accounts.account(watch.user_id, watch.workspace_id)
        if account is None:
            return self._pause(watch, now, _OWNER_GONE)
        return self.run_as(watch, account.auth_user(), now)

    def run_as(self, watch: Watch, user: AuthUser, now: datetime) -> RunResult:
        """Run `watch` as `user` (its owner) now."""
        started = time.perf_counter()
        try:
            result = rerun_for(
                user,
                question=watch.question,
                sql=watch.sql,
                database=watch.connection_id,
                conversation_id=None,
                pipeline=self._pipeline,
                pipelines=self._pipelines,
                access=self._access,
                scopes=self._scopes,
            )
        except Exception as exc:
            return self._failed(watch, user, now, exc, started)

        chart = pick_chart(result)
        value: float | None = None
        fired = False
        if watch.kind == "alert":
            status, fired, email = self._check(watch, result, chart)
            if email is not None:
                self._email(watch, user, f"Unusual value: {watch.name}", email)
        else:
            report = describe_report(watch.name, result, chart, previous=watch.last_value)
            self._watches.add_item(
                watch,
                kind="report",
                title=watch.name,
                body=report.headline,
                numbers={"value": report.value},
            )
            status, value = report.headline, report.value
            self._email(watch, user, watch.name, report.short)
        self._watches.record_run(watch.id, at=now, status=status, failures=0, value=value)
        self._write_audit(
            watch,
            user,
            outcome="ok",
            started=started,
            row_count=result.row_count,
            detail=f"{watch.name}: {status}",
        )
        return RunResult(status=status, fired=fired)

    def _check(
        self, watch: Watch, result: QueryResult, chart: ChartSpec
    ) -> tuple[str, bool, str | None]:
        """An alert: is the newest point of any line unusual? Returns (status, fired, the email's
        line when it fired)."""
        if chart.kind != "line":
            return "Nothing to check: the answer is no longer a line over time.", False, None
        if result.truncated:
            # The row limit may have cut off the newest points: checking the rest would be wrong.
            return "Too many rows to check: the row limit cut off the newest points.", False, None
        verdicts: list[tuple[str, str, Verdict]] = []
        for column in chart.series:
            points = line_points(result, chart, column)
            newest = str(points[-1][0]) if points else ""
            verdicts.append((result.columns[column], newest, detect(points)))
        unusual = [(name, at, v) for name, at, v in verdicts if v.fired]
        if not unusual:
            return f"Normal: {verdicts[0][2].reason}", False, None
        body = " ".join(f"{name} on {at}: {v.reason}" for name, at, v in unusual)
        self._watches.add_item(
            watch,
            kind="anomaly",
            title=f"Unusual: {watch.name}",
            body=body,
            numbers={
                "findings": [
                    {
                        "column": name,
                        "at": at,
                        "value": v.value,
                        "expected": v.expected,
                        "z": v.z,
                        "direction": v.direction,
                    }
                    for name, at, v in unusual
                ]
            },
        )
        # The email names the column (the answer's own words) and the numbers, never a value from
        # the rows such as the point's label.
        email = f"{watch.name}: an unusual value. " + " ".join(
            f"{name} is {format_number(v.value or 0)}, usually about "
            f"{format_number(v.expected or 0)}."
            for name, _, v in unusual
        )
        return f"Unusual value: {body}", True, email

    def _email(self, watch: Watch, user: AuthUser, subject: str, line: str) -> None:
        """Email the owner, when the watch asks for it, email is on, and their address is
        checked (8.3). A failure is logged: the inbox item is already written."""
        if not watch.email or self._mailer is None or not self._mailer.enabled:
            return
        try:
            if self._emails is None or self._emails.checked(user.user_id) is None:
                return
            self._mailer.send(
                user.email,
                subject,
                f"{line}\n\n"
                f"See it in QueryMind: {self._app_base_url}/alerts\n\n"
                f'You get this because you asked QueryMind to watch "{watch.name}". '
                "To stop it, delete the watch on the Alerts page.\n",
            )
        except (MailError, StoreError) as exc:
            logger.warning(
                "watch email not sent", extra={"watch_id": str(watch.id), "error": str(exc)}
            )

    def _failed(
        self, watch: Watch, user: AuthUser, now: datetime, exc: Exception, started: float
    ) -> RunResult:
        """A run that raised: counted, audited, and the watch paused after MAX_FAILURES."""
        _, body = error_response(exc)  # the API's safe wording, never a stack trace
        failures = watch.failures + 1
        status = f"Failed: {body.message}"
        paused = failures >= MAX_FAILURES
        reason = f"Paused after {failures} failed runs in a row. Last: {body.message}"
        self._watches.record_run(
            watch.id,
            at=now,
            status=status,
            failures=failures,
            paused_reason=reason if paused else None,
        )
        if paused:
            self._watches.add_item(watch, kind="paused", title=f"Paused: {watch.name}", body=reason)
        line = audit_trail.for_error(
            exc,
            action="watch_ran",
            user=user,
            question=watch.question,
            started=started,
            sql=watch.sql,
            connection_id=watch.connection_id,
        )
        audit_trail.write(self._audit, line)
        logger.warning("watch run failed", extra={"watch_id": str(watch.id), "error": body.error})
        return RunResult(status=status, failed=True, paused=paused)

    def _pause(self, watch: Watch, now: datetime, reason: str) -> RunResult:
        """Stop the watch (it can't run as its owner) and say why in the inbox."""
        self._watches.record_run(
            watch.id, at=now, status=reason, failures=watch.failures, paused_reason=reason
        )
        self._watches.add_item(watch, kind="paused", title=f"Paused: {watch.name}", body=reason)
        audit_trail.write(
            self._audit,
            AuditEntry(
                action="watch_ran",
                outcome="paused",
                user_id=watch.user_id,
                workspace_id=watch.workspace_id,
                connection_id=watch.connection_id,
                question=watch.question,
                detail=reason,
            ),
        )
        return RunResult(status=reason, paused=True)

    def _write_audit(
        self,
        watch: Watch,
        user: AuthUser,
        *,
        outcome: str,
        started: float,
        row_count: int,
        detail: str,
    ) -> None:
        audit_trail.write(
            self._audit,
            AuditEntry(
                action="watch_ran",
                outcome=outcome,
                user_id=user.user_id,
                workspace_id=user.workspace_id,
                email=user.email,
                connection_id=watch.connection_id,
                question=watch.question,
                sql=watch.sql,
                row_count=row_count,
                duration_ms=audit_trail.elapsed_ms(started),
                detail=detail[:500],
            ),
        )

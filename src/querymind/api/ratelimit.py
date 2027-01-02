"""Rate limits (5.6): how many questions, re-runs, logins and sign-ups, per user, per IP, in total.

    limits = RateLimits.from_settings(settings)
    limits.check_question(user_id, demo_key=True)   # raises RateLimitedError(retry_after_seconds=…)

Each limit is a **sliding window**: "at most N in the last W seconds", counted from timestamps, so
there is no burst at the turn of a minute the way a fixed "per calendar minute" counter allows.
A request is checked against all its limits first, and counted in all of them only if every one
has room: a refused request uses up nothing.

Why each one:
- questions per user (minute, day): each one runs SQL, and on the demo key costs LLM calls;
- questions for everyone, per day: open sign-up means many accounts could add up to any bill on
  our demo key. Only questions on that key count (audit QM-07): a workspace on its own key (5.8)
  pays its own LLM calls, so five throwaway accounts can't lock it out for the day;
- re-runs per user: no LLM, but each runs SQL on the database;
- logins per IP and per email: password guessing, and Argon2id spends ~64 MiB on each attempt;
- sign-ups per IP: creating accounts in bulk.

In this process's memory: right for one server. Several servers (Phase 6) need one shared store
(Redis or Postgres), or each would allow the full limit.
"""

import math
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID

from querymind.config import Settings

MINUTE = 60.0
HOUR = 3600.0
DAY = 86_400.0
MAX_KEYS = 50_000  # a sweep drops idle keys first; past this, the oldest go (memory stays bounded)


# Which limit was reached (U7.5): the web says one sentence per limit. The questions have three,
# and only the API knows which one refused.
LimitName = Literal[
    "questions_minute",
    "questions_day",
    "questions_everyone",
    "questions_at_once",
    "questions_busy",
    "reruns",
    "logins",
    "signups",
    "key_checks",
    "connection_checks",
    "member_adds",
]


class RateLimitedError(Exception):
    """Over a limit. The message is safe to show; `retry_after_seconds` is when one more fits."""

    def __init__(self, message: str, retry_after_seconds: float, limit: LimitName) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        self.limit: LimitName = limit


# A refused "at once" question: how long to wait (one of the running ones is likely done by then).
AT_ONCE_RETRY_SECONDS = 5


@dataclass(frozen=True)
class Rule:
    limit: int
    window_seconds: float


class SlidingWindow:
    """At most `rule.limit` hits per key in any `rule.window_seconds`. Thread-safe."""

    def __init__(self, rule: Rule, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.rule = rule
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def wait(self, key: str) -> float:
        """Seconds until `key` has room for one more (0 = now). Counts nothing."""
        with self._lock:
            hits = self._fresh(key, self._clock())
            if len(hits) < self.rule.limit:
                return 0.0
            return hits[0] + self.rule.window_seconds - self._clock()

    def add(self, key: str) -> None:
        """Count one hit for `key`."""
        with self._lock:
            now = self._clock()
            self._fresh(key, now).append(now)
            if len(self._hits) > MAX_KEYS:
                self._sweep(now)

    def _fresh(self, key: str, now: float) -> deque[float]:
        """The key's hits still inside the window (older ones dropped)."""
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - self.rule.window_seconds:
            hits.popleft()
        return hits

    def _sweep(self, now: float) -> None:
        for key in [
            k
            for k, hits in self._hits.items()
            if not hits or hits[-1] <= now - self.rule.window_seconds
        ]:
            del self._hits[key]
        while len(self._hits) > MAX_KEYS:  # still too many live keys: forget the oldest
            del self._hits[next(iter(self._hits))]


class RateLimits:
    """Every limit the API applies, from Settings. One object per app (it holds the counts)."""

    def __init__(
        self,
        *,
        questions_per_minute: int,
        questions_per_day: int,
        questions_total_per_day: int,
        reruns_per_minute: int,
        logins_per_ip_per_minute: int,
        logins_per_email_per_minute: int,
        signups_per_ip_per_hour: int,
        key_checks_per_hour: int = 10,
        connection_checks_per_hour: int = 10,
        member_adds_per_hour: int = 30,
        questions_at_once_per_user: int = 3,
        questions_at_once_total: int = 24,
        demo_questions_per_minute: int | None = None,
        demo_questions_per_day: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Check-then-count over several windows as one step: two requests can't both take the
        # last free place.
        self._lock = threading.Lock()

        def window(limit: int, seconds: float) -> SlidingWindow:
            return SlidingWindow(Rule(limit, seconds), clock=clock)

        self._questions_minute = window(questions_per_minute, MINUTE)
        self._questions_day = window(questions_per_day, DAY)
        self._questions_total = window(questions_total_per_day, DAY)
        # On the demo key only (11.2): a small free quota needs tighter per-user limits than a
        # workspace's own key, where a board is 7 questions in a minute. They replace the user's
        # minute and day limits for demo-key questions; None = the general ones apply.
        self._demo_minute: SlidingWindow | None = None
        self._demo_day: SlidingWindow | None = None
        self._demo_messages: dict[LimitName, str] = {}
        if demo_questions_per_minute:
            self._demo_minute = window(demo_questions_per_minute, MINUTE)
            self._demo_messages["questions_minute"] = (
                f"On QueryMind's demo key you can ask {demo_questions_per_minute} questions a "
                "minute. Please wait a moment, or save your own LLM key in Settings → Key."
            )
        if demo_questions_per_day:
            self._demo_day = window(demo_questions_per_day, DAY)
            self._demo_messages["questions_day"] = (
                f"On QueryMind's demo key you can ask {demo_questions_per_day} questions a day, "
                "and you've reached that. Save your own LLM key in Settings → Key to ask more."
            )
        self._reruns = window(reruns_per_minute, MINUTE)
        self._logins_ip = window(logins_per_ip_per_minute, MINUTE)
        self._logins_email = window(logins_per_email_per_minute, MINUTE)
        self._signups_ip = window(signups_per_ip_per_hour, HOUR)
        self._key_checks = window(key_checks_per_hour, HOUR)
        self._connection_checks = window(connection_checks_per_hour, HOUR)
        self._member_adds = window(member_adds_per_hour, HOUR)
        # Questions running now (audit QM-13): each holds a worker thread while it waits on the LLM
        # or the database, and the threads are shared with logins and every other request.
        self._at_once_per_user = questions_at_once_per_user
        self._at_once_total = questions_at_once_total
        self._running: dict[str, int] = {}
        self._running_total = 0
        # What each limit says when it refuses, with its number (the user can plan around it).
        self._messages: dict[LimitName, str] = {
            "questions_minute": (
                f"You can ask {questions_per_minute} questions a minute. "
                "Please wait a moment before asking again."
            ),
            "questions_day": (
                f"You can ask {questions_per_day} questions a day, and you've reached that. "
                "Each one counts for 24 hours."
            ),
            "questions_everyone": (
                "QueryMind has answered as many questions today as it can for everyone. "
                "Please try again later."
            ),
            "questions_at_once": (
                f"You can have {questions_at_once_per_user} questions running at once. "
                "Please wait for one of them to finish."
            ),
            "questions_busy": (
                "QueryMind is answering as many questions as it can right now. "
                "Please try again in a few seconds."
            ),
            "reruns": (
                f"You can re-run {reruns_per_minute} questions a minute. Please wait a moment."
            ),
            "logins": "Too many login attempts. Please wait a moment before trying again.",
            "signups": "Too many new accounts from here. Please try again later.",
            "key_checks": (
                f"You can try {key_checks_per_hour} keys an hour. "
                "Please wait before trying another."
            ),
            "connection_checks": (
                f"You can test {connection_checks_per_hour} database connections an hour. "
                "Please wait before trying again."
            ),
            "member_adds": (
                f"You can add {member_adds_per_hour} people an hour. "
                "Please wait before adding more."
            ),
        }

    @classmethod
    def from_settings(
        cls, settings: Settings, *, clock: Callable[[], float] = time.monotonic
    ) -> Self:
        return cls(
            questions_per_minute=settings.rate_questions_per_minute,
            questions_per_day=settings.rate_questions_per_day,
            questions_total_per_day=settings.rate_questions_total_per_day,
            reruns_per_minute=settings.rate_reruns_per_minute,
            logins_per_ip_per_minute=settings.rate_logins_per_ip_per_minute,
            logins_per_email_per_minute=settings.rate_logins_per_email_per_minute,
            signups_per_ip_per_hour=settings.rate_signups_per_ip_per_hour,
            key_checks_per_hour=settings.rate_key_checks_per_hour,
            connection_checks_per_hour=settings.rate_connection_checks_per_hour,
            member_adds_per_hour=settings.rate_member_adds_per_hour,
            questions_at_once_per_user=settings.rate_questions_at_once_per_user,
            questions_at_once_total=settings.rate_questions_at_once_total,
            demo_questions_per_minute=settings.rate_demo_questions_per_minute,
            demo_questions_per_day=settings.rate_demo_questions_per_day,
            clock=clock,
        )

    def _check(
        self,
        checks: list[tuple[SlidingWindow, str, LimitName]],
        messages: Mapping[LimitName, str] | None = None,
    ) -> None:
        """All the limits a request falls under: room in every one, or none is counted.

        Refused: the limit with the longest wait is the one named (the minute and the day both
        full means waiting for the day). `messages`: other wording for some limits (the demo's).
        """
        with self._lock:
            wait, name = max((window.wait(key), name) for window, key, name in checks)
            if wait > 0:
                message = (messages or {}).get(name, self._messages[name])
                raise RateLimitedError(message, retry_after_seconds=math.ceil(wait), limit=name)
            for window, key, _ in checks:
                window.add(key)

    def check_question(self, user_id: UUID, *, demo_key: bool) -> None:
        """A question: the user's own limits always; the total for everyone only on the demo key.
        On the demo key, the demo's own per-user limits replace the minute and day ones where set
        (11.2), so a workspace's own key keeps the general limits.

        `demo_key` has no default: each caller must say whose LLM key answers (audit QM-07).
        """
        user = str(user_id)
        minute = self._demo_minute if demo_key and self._demo_minute else self._questions_minute
        day = self._demo_day if demo_key and self._demo_day else self._questions_day
        checks: list[tuple[SlidingWindow, str, LimitName]] = [
            (minute, user, "questions_minute"),
            (day, user, "questions_day"),
        ]
        if demo_key:
            checks.append((self._questions_total, "everyone", "questions_everyone"))
        self._check(checks, self._demo_messages if demo_key else None)

    def start_question(self, user_id: UUID) -> None:
        """One more question running now, if the user and the server have room (audit QM-13).
        Every successful call needs exactly one `end_question` (`limit_questions` does both).

        Raises:
            RateLimitedError: the user has `questions_at_once_per_user` running
                (`questions_at_once`), or the server `questions_at_once_total` (`questions_busy`).
        """
        user = str(user_id)
        with self._lock:
            mine = self._running.get(user, 0)
            if mine >= self._at_once_per_user:
                name: LimitName = "questions_at_once"
            elif self._running_total >= self._at_once_total:
                name = "questions_busy"
            else:
                self._running[user] = mine + 1
                self._running_total += 1
                return
        raise RateLimitedError(
            self._messages[name], retry_after_seconds=AT_ONCE_RETRY_SECONDS, limit=name
        )

    def end_question(self, user_id: UUID) -> None:
        """The question that `start_question` let in has ended (answered, failed or cancelled)."""
        user = str(user_id)
        with self._lock:
            left = self._running.get(user, 0) - 1
            if left > 0:
                self._running[user] = left
            else:
                self._running.pop(user, None)
            self._running_total = max(0, self._running_total - 1)

    def check_rerun(self, user_id: UUID) -> None:
        self._check([(self._reruns, str(user_id), "reruns")])

    def check_login(self, ip: str, email: str) -> None:
        self._check([(self._logins_ip, ip, "logins"), (self._logins_email, email, "logins")])

    def check_key_check(self, user_id: UUID) -> None:
        """Saving an LLM key (5.8): each save is a call to the provider with that key."""
        self._check([(self._key_checks, str(user_id), "key_checks")])

    def check_connection_check(self, user_id: UUID) -> None:
        """Saving or testing a database (5.9): each one connects to an address a user typed."""
        self._check([(self._connection_checks, str(user_id), "connection_checks")])

    def check_member_add(self, user_id: UUID) -> None:
        """Adding a member by email (5.12): each try tells whether that email has an account."""
        self._check([(self._member_adds, str(user_id), "member_adds")])

    def check_signup(self, ip: str) -> None:
        self._check([(self._signups_ip, ip, "signups")])

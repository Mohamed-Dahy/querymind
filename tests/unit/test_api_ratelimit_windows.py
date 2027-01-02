"""Rate limits (5.6): sliding windows on a fake clock, and the limits the API applies.

Not to be confused with test_ratelimit.py: that one tests the evals' LLM token limiter (4.3)."""

import threading
from uuid import uuid4

import pytest

from querymind.api import ratelimit
from querymind.api.ratelimit import RateLimitedError, RateLimits, Rule, SlidingWindow


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def limits(clock: Clock, **changes: int) -> RateLimits:
    settings = {
        "questions_per_minute": 3,
        "questions_per_day": 5,
        "questions_total_per_day": 8,
        "reruns_per_minute": 2,
        "logins_per_ip_per_minute": 4,
        "logins_per_email_per_minute": 2,
        "signups_per_ip_per_hour": 1,
    } | changes
    return RateLimits(**settings, clock=clock)


def test_a_window_allows_the_limit_then_says_how_long_to_wait() -> None:
    clock = Clock()
    window = SlidingWindow(Rule(limit=2, window_seconds=60), clock=clock)
    window.add("ana")
    clock.now += 10
    window.add("ana")

    assert window.wait("ana") == pytest.approx(50)  # the first hit leaves the window at +60
    assert window.wait("ben") == 0  # each key counts on its own


def test_it_slides_instead_of_resetting_each_minute() -> None:
    # A fixed "per minute" counter would allow 2 at 0:59 and 2 more at 1:00.
    clock = Clock()
    window = SlidingWindow(Rule(limit=2, window_seconds=60), clock=clock)
    clock.now = 59
    window.add("ana")
    window.add("ana")
    clock.now = 61

    assert window.wait("ana") > 0
    clock.now = 119.1
    assert window.wait("ana") == 0


def test_questions_per_user_per_minute() -> None:
    clock = Clock()
    rules = limits(clock)
    user = uuid4()
    for _ in range(3):
        rules.check_question(user, demo_key=True)

    with pytest.raises(RateLimitedError) as info:
        rules.check_question(user, demo_key=True)
    assert info.value.retry_after_seconds == 60
    assert info.value.limit == "questions_minute"  # U7.5: the web names the limit
    assert str(info.value).startswith("You can ask 3 questions a minute.")
    rules.check_question(uuid4(), demo_key=True)  # someone else still can


def test_questions_per_user_per_day() -> None:
    clock = Clock()
    rules = limits(clock)
    user = uuid4()
    for _ in range(5):
        rules.check_question(user, demo_key=True)
        clock.now += 61  # never three in a minute

    with pytest.raises(RateLimitedError) as info:
        rules.check_question(user, demo_key=True)
    assert info.value.retry_after_seconds > 60 * 60  # hours: the day's first one must age out
    assert info.value.limit == "questions_day"
    assert "5 questions a day" in str(info.value)


def test_the_minute_and_the_day_both_full_names_the_day() -> None:
    # The longest wait is the one that matters: "wait a minute" would be wrong.
    rules = limits(Clock(), questions_per_minute=3, questions_per_day=3)
    user = uuid4()
    for _ in range(3):
        rules.check_question(user, demo_key=True)

    with pytest.raises(RateLimitedError) as info:
        rules.check_question(user, demo_key=True)
    assert info.value.limit == "questions_day"


def test_a_total_for_everyone_so_many_accounts_cant_add_up() -> None:
    clock = Clock()
    rules = limits(clock)
    for _ in range(8):
        rules.check_question(uuid4(), demo_key=True)  # 8 different users, one question each

    with pytest.raises(RateLimitedError) as info:
        rules.check_question(uuid4(), demo_key=True)
    assert info.value.limit == "questions_everyone"


def test_a_refused_request_uses_up_nothing() -> None:
    clock = Clock()
    rules = limits(clock, questions_total_per_day=1)
    rules.check_question(uuid4(), demo_key=True)  # the total is now full
    user = uuid4()
    for _ in range(5):
        with pytest.raises(RateLimitedError):
            rules.check_question(user, demo_key=True)

    # If refused tries counted, this user's minute (3) would be full too.
    assert rules._questions_minute.wait(str(user)) == 0


def test_questions_on_a_workspaces_own_key_dont_count_toward_the_total() -> None:
    # Audit QM-07: accounts on the demo key fill the total, but a workspace that pays its own
    # LLM calls isn't locked out by them.
    rules = limits(Clock(), questions_total_per_day=1)
    rules.check_question(uuid4(), demo_key=True)  # the total is now full
    for _ in range(3):
        rules.check_question(uuid4(), demo_key=False)  # own key: still answered

    with pytest.raises(RateLimitedError) as info:
        rules.check_question(uuid4(), demo_key=True)
    assert info.value.limit == "questions_everyone"


def test_own_key_questions_leave_the_total_to_the_demo_key() -> None:
    rules = limits(Clock(), questions_total_per_day=1)
    for _ in range(3):
        rules.check_question(uuid4(), demo_key=False)

    rules.check_question(uuid4(), demo_key=True)  # the total's one place is still free


def test_a_user_on_their_own_key_keeps_their_own_limits() -> None:
    # Each question still runs SQL on our server: the per-user minute and day still apply.
    clock = Clock()
    rules = limits(clock)
    user = uuid4()
    for _ in range(3):
        rules.check_question(user, demo_key=False)
    with pytest.raises(RateLimitedError) as info:
        rules.check_question(user, demo_key=False)
    assert info.value.limit == "questions_minute"

    for _ in range(2):
        clock.now += 61
        rules.check_question(user, demo_key=False)  # 5 today: the day is full
    clock.now += 61
    with pytest.raises(RateLimitedError) as info:
        rules.check_question(user, demo_key=False)
    assert info.value.limit == "questions_day"


# --- Tighter limits on the demo key only (11.2); own keys still build boards ---


def test_the_demo_key_has_its_own_tighter_minute_and_day() -> None:
    clock = Clock()
    rules = RateLimits(
        questions_per_minute=8,
        questions_per_day=50,
        questions_total_per_day=25,
        reruns_per_minute=2,
        logins_per_ip_per_minute=4,
        logins_per_email_per_minute=2,
        signups_per_ip_per_hour=1,
        demo_questions_per_minute=2,
        demo_questions_per_day=3,
        clock=clock,
    )
    demo, own = uuid4(), uuid4()

    for _ in range(2):
        rules.check_question(demo, demo_key=True)
    with pytest.raises(RateLimitedError) as info:
        rules.check_question(demo, demo_key=True)
    assert info.value.limit == "questions_minute"  # the same code: the web knows it
    assert "demo key you can ask 2 questions a minute" in str(info.value)
    assert "Settings → Key" in str(info.value)

    clock.now += 61
    rules.check_question(demo, demo_key=True)  # 3 today: the demo's day is full
    clock.now += 61
    with pytest.raises(RateLimitedError) as info:
        rules.check_question(demo, demo_key=True)
    assert info.value.limit == "questions_day" and "3 questions a day" in str(info.value)

    # A workspace's own key: a board (its plan + 6 questions) fits in one minute.
    for _ in range(7):
        rules.check_question(own, demo_key=False)


def test_without_demo_limits_the_demo_key_uses_the_general_ones() -> None:
    rules = limits(Clock())  # 3 a minute
    user = uuid4()
    for _ in range(3):
        rules.check_question(user, demo_key=True)
    with pytest.raises(RateLimitedError) as info:
        rules.check_question(user, demo_key=True)
    assert "You can ask 3 questions a minute" in str(info.value)


def test_logins_per_email_and_per_address() -> None:
    clock = Clock()
    rules = limits(clock)
    rules.check_login("1.2.3.4", "ana@example.com")
    rules.check_login("5.6.7.8", "ana@example.com")  # guessing Ana's password from two places

    with pytest.raises(RateLimitedError, match="Too many login attempts"):
        rules.check_login("9.9.9.9", "ana@example.com")
    for email in ("b@x.co", "c@x.co", "d@x.co"):
        rules.check_login("1.2.3.4", email)  # one address trying many accounts: 4 with Ana's
    with pytest.raises(RateLimitedError):
        rules.check_login("1.2.3.4", "e@x.co")


def test_signups_and_reruns() -> None:
    clock = Clock()
    rules = limits(clock)
    rules.check_signup("1.2.3.4")
    with pytest.raises(RateLimitedError) as info:
        rules.check_signup("1.2.3.4")
    assert info.value.retry_after_seconds == 3600
    assert info.value.limit == "signups"

    user = uuid4()
    rules.check_rerun(user)
    rules.check_rerun(user)
    with pytest.raises(RateLimitedError) as info:
        rules.check_rerun(user)
    assert info.value.limit == "reruns"


def test_many_threads_at_once_never_get_past_the_limit() -> None:
    rules = limits(Clock(), questions_per_minute=10, questions_per_day=100)
    user = uuid4()
    allowed: list[bool] = []

    def ask() -> None:
        try:
            rules.check_question(user, demo_key=True)
            allowed.append(True)
        except RateLimitedError:
            allowed.append(False)

    threads = [threading.Thread(target=ask) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert allowed.count(True) == 8  # the total (8) is the tightest limit here


def test_memory_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ratelimit, "MAX_KEYS", 100)
    clock = Clock()
    window = SlidingWindow(Rule(limit=1, window_seconds=60), clock=clock)
    for number in range(1000):
        window.add(f"address-{number}")

    assert len(window._hits) <= 101

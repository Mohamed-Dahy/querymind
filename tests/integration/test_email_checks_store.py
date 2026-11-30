"""The email check on the real app database (8.3, store/email_checks.py).

Needs `data/setup_app_db.py` (CI runs it). Skipped when APP_DB_USER isn't set.
"""

from datetime import UTC, datetime, timedelta

import pytest

from querymind.auth.tokens import hash_refresh_token, new_refresh_token
from querymind.config import Settings
from querymind.store.accounts import AccountStore
from querymind.store.conversations import Owner
from querymind.store.email_checks import LINK_LIFETIME, MAX_PER_HOUR, EmailCheckStore
from querymind.store.errors import EmailCheckInvalidError, EmailCheckLimitError

pytestmark = pytest.mark.integration

NOW = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)


@pytest.fixture
def store(settings: Settings) -> EmailCheckStore:
    if not settings.history_enabled:
        pytest.skip("APP_DB_USER isn't set: no app storage (see .env.example)")
    return EmailCheckStore(settings)


def email_of(settings: Settings, owner: Owner) -> str:
    account = AccountStore(settings).account(owner.user_id, owner.workspace_id)
    assert account is not None
    return account.email


def a_link(store: EmailCheckStore, owner: Owner, email: str, now: datetime = NOW) -> str:
    token = new_refresh_token()
    store.start(owner.user_id, email, hash_refresh_token(token), now=now)
    return hash_refresh_token(token)


def test_a_link_checks_the_address_once(
    store: EmailCheckStore, settings: Settings, owner: Owner
) -> None:
    email = email_of(settings, owner)
    link = a_link(store, owner, email)
    assert store.checked(owner.user_id) is None

    assert store.confirm(owner.user_id, link, now=NOW) == email
    assert store.checked(owner.user_id) == NOW
    with pytest.raises(EmailCheckInvalidError):
        store.confirm(owner.user_id, link, now=NOW)  # used


def test_a_link_works_only_for_its_user_and_before_it_expires(
    store: EmailCheckStore, settings: Settings, owner: Owner, other_owner: Owner
) -> None:
    link = a_link(store, owner, email_of(settings, owner))

    with pytest.raises(EmailCheckInvalidError):
        store.confirm(other_owner.user_id, link, now=NOW)
    with pytest.raises(EmailCheckInvalidError):
        store.confirm(owner.user_id, link, now=NOW + LINK_LIFETIME)
    assert store.checked(owner.user_id) is None


def test_at_most_three_links_an_hour(
    store: EmailCheckStore, settings: Settings, owner: Owner
) -> None:
    email = email_of(settings, owner)
    for _ in range(MAX_PER_HOUR):
        a_link(store, owner, email)

    with pytest.raises(EmailCheckLimitError):
        a_link(store, owner, email)
    a_link(store, owner, email, now=NOW + timedelta(hours=1, minutes=1))  # an hour later: fine

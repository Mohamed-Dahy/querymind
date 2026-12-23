"""The daily clean-up on the real app database (store/housekeeping.py, audit QM-19, QM-20).

Needs `data/setup_app_db.py` (CI runs it). Skipped when APP_DB_USER isn't set, like the other
app-storage tests. Runs as the app's role, like the scheduler.
"""

import secrets
from uuid import uuid4

import pytest

from querymind.config import Settings
from querymind.db.connection import connect_app
from querymind.store.conversations import Owner
from querymind.store.housekeeping import Housekeeping

pytestmark = pytest.mark.integration


def test_only_rows_that_can_never_be_used_again_are_deleted(
    settings: Settings, owner: Owner
) -> None:
    if not settings.history_enabled:
        pytest.skip("APP_DB_USER isn't set: no app storage (see .env.example)")
    tag = f"test-{uuid4().hex[:12]}"
    tokens = {name: secrets.token_hex(32) for name in ("old", "recent")}
    links = {name: secrets.token_hex(32) for name in ("old", "recent")}
    with connect_app(settings) as conn:
        for name, age in (("old", "31 days"), ("recent", "29 days")):
            conn.execute(
                "INSERT INTO querymind_app.answer_cache (schema_tag, question, norm_question, sql, "
                "created_at) VALUES (%s, %s, %s, 'SELECT 1', now() - %s::interval)",
                (tag, name, name, age),
            )
        # A refresh token / link that expired two days ago goes; one that expired an hour ago
        # stays a day longer (as at login: a late refresh is still told "dead", not "unknown").
        for name, expired in (("old", "2 days"), ("recent", "1 hour")):
            conn.execute(
                "INSERT INTO querymind_app.refresh_tokens (user_id, workspace_id, family_id, "
                "token_hash, expires_at) VALUES (%s, %s, %s, %s, now() - %s::interval)",
                (owner.user_id, owner.workspace_id, uuid4(), tokens[name], expired),
            )
            conn.execute(
                "INSERT INTO querymind_app.email_checks (token_hash, user_id, email, expires_at) "
                "VALUES (%s, %s, 'ana@example.com', now() - %s::interval)",
                (links[name], owner.user_id, expired),
            )

    deleted = Housekeeping(settings.model_copy(update={"cache_ttl_days": 30})).run(
        stop=lambda: False
    )

    with connect_app(settings) as conn:
        cache = conn.execute(
            "SELECT question FROM querymind_app.answer_cache WHERE schema_tag = %s", (tag,)
        ).fetchall()
        token_rows = conn.execute(
            "SELECT token_hash FROM querymind_app.refresh_tokens WHERE token_hash = ANY(%s)",
            (list(tokens.values()),),
        ).fetchall()
        link_rows = conn.execute(
            "SELECT token_hash FROM querymind_app.email_checks WHERE token_hash = ANY(%s)",
            (list(links.values()),),
        ).fetchall()
        conn.execute("DELETE FROM querymind_app.answer_cache WHERE schema_tag = %s", (tag,))

    assert cache == [("recent",)]
    assert token_rows == [(tokens["recent"],)]
    assert link_rows == [(links["recent"],)]
    assert min(deleted.values()) >= 1  # at least ours, in each table

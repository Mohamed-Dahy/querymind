"""Create the app's own storage: a schema for saved conversations, and a role that can only use it.

Run (after `docker compose up -d --wait` and data/seed_northwind.py, with APP_DB_USER and
APP_DB_PASSWORD in .env):
    uv run python data/setup_app_db.py

Safe to re-run: no table or row is dropped, and the role's password and privileges are reset every
time. Also on a live database (audit QM-23): it waits at most LOCK_TIMEOUT for a table the app is
using, then stops instead of making the app's requests wait behind it, and a re-run that changes
nothing scans no table.

Since 5.1 it also holds the accounts (users, workspaces, memberships, refresh tokens), and
conversations belong to a user. Since 5.7 it holds users' encrypted secrets, since 5.8 each
workspace's LLM choice, since 5.9 its own databases, since 5.10 their data dictionaries and
schema indexes, since 5.2 which tables each role may use, since 5.3 the rows each member sees.
Since 5.12 an admin adds other users to a workspace. Conversations saved before 5.1
have no owner; give them to your account with
    uv run python data/setup_app_db.py --owner you@example.com

The agent and the app never share a role. `analyst_ro` reads business tables and can't see this
schema; the app's role reads and writes this schema and can't see business tables. The admin owns
the tables, so the app's role can change rows but can't drop or alter anything.
"""

import argparse
import logging
import re
import sys

import psycopg
from psycopg import errors, sql

from querymind.config import ConfigError, get_settings

logger = logging.getLogger("setup_app_db")

SCHEMA = "querymind_app"

# What the audit log may record (src/querymind/store/audit.py `Action`). 5.8 added the LLM key
# events: a key saved, deleted, or refused by its provider's check.
AUDIT_ACTIONS = (
    "ask",
    "rerun",
    "signup",
    "login",
    "login_failed",
    "logout",
    "llm_key_saved",
    "llm_key_deleted",
    "llm_key_refused",
    "connection_saved",
    "connection_tested",
    "connection_refused",
    "connection_deleted",
    "onboarding_started",
    "dictionary_edited",
    "table_access_changed",
    "row_scope_changed",
    "member_added",
    "role_changed",
    "member_removed",
    "workspace_switched",
    # 8.1-8.3: watches saved and deleted, each scheduled run, an email address checked.
    "watch_saved",
    "watch_deleted",
    "watch_ran",
    "email_checked",
    "feedback_given",  # 9.5: 👍/👎 on an answer
    "example_approved",  # an admin turned a 👍 into a learned example
    "feedback_dismissed",
    "example_removed",
)
_ACTIONS_SQL = ", ".join(f"'{action}'" for action in AUDIT_ACTIONS)
APP_STATEMENT_TIMEOUT = "5s"  # these are small queries: anything slower is a bug
# How long setup waits for a table the app is using (audit QM-23). While an ALTER TABLE waits, the
# app's requests on that table queue behind it, so this stays well under APP_STATEMENT_TIMEOUT: a
# busy table fails the setup in 2 s instead of failing the app's requests.
LOCK_TIMEOUT = "2s"

# Indexes added after their tables went live (audit QM-19 to QM-21): (name, table and columns).
# Built by build_indexes after the commit, CONCURRENTLY: a plain CREATE INDEX stops every write to
# its table until the end of the transaction, and audit_log is written on every question. So never
# in TABLES.
LATER_INDEXES: tuple[tuple[str, str], ...] = (
    ("answer_cache_by_age", "answer_cache (created_at)"),  # QM-19: the expiry DELETE on each store
    ("refresh_tokens_per_user", "refresh_tokens (user_id, expires_at)"),  # QM-20: login's cleanup
    # QM-21: deleting a watch, a saved database or a user looks for its rows in these.
    ("inbox_per_watch", "inbox (watch_id)"),
    ("watches_per_connection", "watches (connection_id)"),
    ("conversations_per_connection", "conversations (connection_id)"),
    ("audit_log_per_user", "audit_log (user_id)"),
    ("feedback_per_user", "feedback (user_id)"),
)
# A concurrent build waits for the transactions already using its table, but its lock never makes
# the app wait. So a longer limit: only one that never ends (left open by mistake) stops it.
BUILD_LOCK_TIMEOUT = "60s"

# IF NOT EXISTS: running this again leaves saved conversations as they are.
TABLES = (
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.conversations (
        id uuid PRIMARY KEY,
        title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
        pinned boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.turns (
        conversation_id uuid NOT NULL REFERENCES {SCHEMA}.conversations (id) ON DELETE CASCADE,
        n integer NOT NULL CHECK (n >= 1),
        question text NOT NULL,
        kind text NOT NULL CHECK (kind IN ('answer', 'clarification', 'refusal')),
        sql text,
        -- The API's reply. Rows may hold personal data, so the database itself refuses them.
        reply jsonb NOT NULL CHECK (NOT reply ? 'rows'),
        trace jsonb NOT NULL DEFAULT '[]',
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (conversation_id, n)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.saved_questions (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        question text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # One row per wording (per user, below). On a hash, because a plain index refuses a value over
    # 2,704 bytes, and 1,000 characters (the longest question) can be 4,000. The DROP is for a
    # database set up before that index existed.
    f"ALTER TABLE {SCHEMA}.saved_questions DROP CONSTRAINT IF EXISTS saved_questions_question_key",
    # --- Accounts (5.1) ---
    # Emails are stored lowercased, so "Ana@X.com" and "ana@x.com" are one account.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.users (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        email text NOT NULL UNIQUE CHECK (email = lower(email) AND char_length(email) <= 254),
        password_hash text NOT NULL,
        disabled boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.workspaces (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.memberships (
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        user_id uuid NOT NULL REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
        role text NOT NULL CHECK (role IN ('admin', 'analyst', 'viewer')),
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (workspace_id, user_id)
    )
    """,
    # Only hashes of refresh tokens. One family per login (see src/querymind/store/accounts.py).
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.refresh_tokens (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id uuid NOT NULL REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        family_id uuid NOT NULL,
        token_hash text NOT NULL UNIQUE,
        expires_at timestamptz NOT NULL,
        used_at timestamptz,
        revoked_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    f"CREATE INDEX IF NOT EXISTS refresh_tokens_family ON {SCHEMA}.refresh_tokens (family_id)",
    # Every saved conversation and question belongs to a user, in a workspace. Rows saved before
    # 5.1 have none: nobody sees them until `--owner` gives them to someone.
    *(
        f"""
        ALTER TABLE {SCHEMA}.{table}
            ADD COLUMN IF NOT EXISTS user_id uuid REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
            ADD COLUMN IF NOT EXISTS workspace_id uuid
                REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE
        """
        for table in ("conversations", "saved_questions")
    ),
    # The same words saved once per user and workspace (audit QM-05), not once for everyone. A new
    # name, because CREATE INDEX IF NOT EXISTS keeps an old index of the same name as it was.
    f"DROP INDEX IF EXISTS {SCHEMA}.saved_questions_wording",
    f"DROP INDEX IF EXISTS {SCHEMA}.saved_questions_wording_per_user",
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS saved_questions_wording_per_owner
    ON {SCHEMA}.saved_questions (user_id, workspace_id, md5(question))
    """,
    # --- The audit log (5.5): one row per question, re-run, sign-up, login and logout. ---
    # Users can be deleted; their lines stay (SET NULL), with the email kept as written.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.audit_log (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        at timestamptz NOT NULL DEFAULT now(),
        action text NOT NULL
            CHECK (action IN ({_ACTIONS_SQL})),
        outcome text NOT NULL CHECK (char_length(outcome) BETWEEN 1 AND 50),
        user_id uuid REFERENCES {SCHEMA}.users (id) ON DELETE SET NULL,
        workspace_id uuid REFERENCES {SCHEMA}.workspaces (id) ON DELETE SET NULL,
        email text,
        conversation_id uuid,
        question text,
        sql text,
        tables text[] NOT NULL DEFAULT '{{}}',
        row_count integer,
        duration_ms integer,
        sql_attempts integer,
        detail text
    )
    """,
    # A database set up with an older action list gets the new one from _update_action_check.
    f"""
    CREATE INDEX IF NOT EXISTS audit_log_per_workspace
        ON {SCHEMA}.audit_log (workspace_id, id DESC)
    """,
    # --- The secrets store (5.7): users' LLM keys and database passwords, encrypted. ---
    # `ciphertext` is a Fernet token bound to (workspace, id): see src/querymind/secrets/cipher.py.
    # No DEFAULT on id: the app makes it before encrypting. `hint` = an LLM key's last 4 characters.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.secrets (
        id uuid PRIMARY KEY,
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        kind text NOT NULL CHECK (kind IN ('llm_key', 'db_password')),
        ciphertext text NOT NULL,
        hint text CHECK (hint IS NULL OR (kind = 'llm_key' AND char_length(hint) = 4)),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    f"CREATE INDEX IF NOT EXISTS secrets_per_workspace ON {SCHEMA}.secrets (workspace_id)",
    # --- Each workspace's own LLM (5.8): one per workspace; the key is a secret (above). ---
    # Deleting the secret deletes this row; deleting the workspace deletes both.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.llm_keys (
        workspace_id uuid PRIMARY KEY REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        provider text NOT NULL CHECK (char_length(provider) BETWEEN 1 AND 50),
        model text NOT NULL CHECK (char_length(model) BETWEEN 1 AND 200),
        secret_id uuid NOT NULL UNIQUE REFERENCES {SCHEMA}.secrets (id) ON DELETE CASCADE,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # --- Users' own databases (5.9): several per workspace; the password is a secret (above). ---
    # Deleting the secret deletes the connection; deleting the workspace deletes both.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.connections (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
        host text NOT NULL CHECK (char_length(host) BETWEEN 1 AND 253),
        port integer NOT NULL CHECK (port BETWEEN 1 AND 65535),
        dbname text NOT NULL CHECK (char_length(dbname) BETWEEN 1 AND 63),
        username text NOT NULL CHECK (char_length(username) BETWEEN 1 AND 63),
        sslmode text NOT NULL CHECK (sslmode IN ('verify-full', 'require', 'prefer', 'disable')),
        secret_id uuid NOT NULL UNIQUE REFERENCES {SCHEMA}.secrets (id) ON DELETE CASCADE,
        checked_at timestamptz NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (workspace_id, name)
    )
    """,
    # --- Onboarding a saved database (5.10): its drafted data dictionary and the run's state. ---
    # `dictionary_version` changes only when the content does (a finished run, an admin's edit), so
    # the pipeline isn't rebuilt on every progress update.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.connection_dictionaries (
        connection_id uuid PRIMARY KEY
            REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        status text NOT NULL
            CHECK (status IN ('queued', 'reading', 'drafting', 'ready', 'failed')),
        tables_total integer NOT NULL DEFAULT 0,
        tables_drafted integer NOT NULL DEFAULT 0,
        tables_skipped integer NOT NULL DEFAULT 0,
        error text,
        generated_by text NOT NULL DEFAULT '',
        dictionary jsonb NOT NULL DEFAULT '{{}}',
        dictionary_version integer NOT NULL DEFAULT 0,
        started_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # --- A saved database's schema index (5.10b): what keyword search reads to pick the tables a
    # question needs. One document per table (its name, description, columns), synced from the
    # schema and the dictionary at the pipeline's first question. Keyword search only (no
    # embeddings), so no pgvector here. Same `words` column as the demo's index (3.4).
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.connection_schema_docs (
        connection_id uuid NOT NULL
            REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        id text NOT NULL,
        kind text NOT NULL,
        name text NOT NULL,
        table_name text NOT NULL,
        text text NOT NULL,
        hash text NOT NULL,
        words tsvector GENERATED ALWAYS AS (
            setweight(to_tsvector('english', name), 'A')
            || setweight(to_tsvector('english', text), 'B')
        ) STORED,
        PRIMARY KEY (connection_id, id)
    )
    """,
    f"""
    CREATE INDEX IF NOT EXISTS connection_schema_docs_words
        ON {SCHEMA}.connection_schema_docs USING gin (words)
    """,
    # --- Table permissions (5.2): which tables a role may use, per workspace and database. No row:
    # every table. A row: only these tables, so a table added later stays hidden until granted.
    # connection_id NULL = the shared demo (the rule holds only in this workspace). Admins are never
    # restricted, so there is no admin row. NULLS NOT DISTINCT: one demo row per role (PG 15+).
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.table_access (
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        connection_id uuid REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        role text NOT NULL CHECK (role IN ('analyst', 'viewer')),
        tables text[] NOT NULL,
        updated_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE NULLS NOT DISTINCT (workspace_id, connection_id, role)
    )
    """,
    # 5.11: a conversation belongs to one database: NULL = the demo, else a workspace's own.
    # Deleting a saved database deletes its conversations (they can't go on without it).
    f"""
    ALTER TABLE {SCHEMA}.conversations ADD COLUMN IF NOT EXISTS connection_id uuid
        REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE
    """,
    # Which database a question ran on (no foreign key: the line outlives the database).
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS connection_id uuid",
    # 5.3: the rows a member may see (row-level security): tags such as the demo's sales regions.
    # NULL = every row. Never an empty list: that would be "no row", which an admin can't mean.
    f"""
    ALTER TABLE {SCHEMA}.memberships
        ADD COLUMN IF NOT EXISTS row_scope text[]
            CHECK (row_scope IS NULL OR cardinality(row_scope) > 0)
    """,
    # 5.12: a user's workspaces (login, the switcher), in the order they joined them.
    f"""
    CREATE INDEX IF NOT EXISTS memberships_per_user
        ON {SCHEMA}.memberships (user_id, created_at, workspace_id)
    """,
    # 5.8b: each question's LLM, on whose key, its tokens and list-price cost (null = unknown).
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS llm text",
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS own_key boolean",
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS input_tokens integer",
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS output_tokens integer",
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS cost_usd numeric(12, 6)",
    # 9.1: the question's Langfuse trace id, when tracing is on.
    f"ALTER TABLE {SCHEMA}.audit_log ADD COLUMN IF NOT EXISTS trace_id text",
    # What the history list sorts by: one user's conversations in one workspace (audit QM-05).
    f"DROP INDEX IF EXISTS {SCHEMA}.conversations_list",
    f"DROP INDEX IF EXISTS {SCHEMA}.conversations_per_user",
    f"""
    CREATE INDEX IF NOT EXISTS conversations_per_owner
        ON {SCHEMA}.conversations (user_id, workspace_id, pinned DESC, updated_at DESC)
    """,
    # --- Watches (8.1): an answer's checked SQL, re-run on a schedule (scheduler/runner.py). ---
    # Deleting a saved database deletes its watches (they can't run without it). `schedule` is a
    # scheduler/schedule.py Schedule; `next_run_at` is in UTC.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.watches (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id uuid NOT NULL REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        connection_id uuid REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        kind text NOT NULL CHECK (kind IN ('alert', 'report')),
        name text NOT NULL CHECK (char_length(name) BETWEEN 1 AND 100),
        question text NOT NULL,
        sql text NOT NULL,
        schedule jsonb NOT NULL CHECK (jsonb_typeof(schedule) = 'object'),
        email boolean NOT NULL DEFAULT false,
        next_run_at timestamptz NOT NULL,
        last_run_at timestamptz,
        last_status text CHECK (char_length(last_status) <= 300),
        last_value double precision,
        failures integer NOT NULL DEFAULT 0 CHECK (failures >= 0),
        paused_reason text CHECK (char_length(paused_reason) <= 300),
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # What the scheduler's loop asks every minute: the due watches that aren't paused.
    f"""
    CREATE INDEX IF NOT EXISTS watches_due
        ON {SCHEMA}.watches (next_run_at) WHERE paused_reason IS NULL
    """,
    f"""
    CREATE INDEX IF NOT EXISTS watches_per_user
        ON {SCHEMA}.watches (user_id, workspace_id, created_at)
    """,
    # The alerts inbox: words and a few numbers, never rows (they may hold personal data).
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.inbox (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        watch_id uuid NOT NULL REFERENCES {SCHEMA}.watches (id) ON DELETE CASCADE,
        user_id uuid NOT NULL REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        kind text NOT NULL CHECK (kind IN ('anomaly', 'report', 'paused')),
        title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 200),
        body text NOT NULL CHECK (char_length(body) <= 2000),
        numbers jsonb NOT NULL DEFAULT '{{}}'
            CHECK (jsonb_typeof(numbers) = 'object' AND NOT numbers ? 'rows'),
        created_at timestamptz NOT NULL DEFAULT now(),
        read_at timestamptz
    )
    """,
    f"""
    CREATE INDEX IF NOT EXISTS inbox_per_user
        ON {SCHEMA}.inbox (user_id, workspace_id, created_at DESC)
    """,
    # --- The email check (8.3): email goes only to an address its owner proved is theirs. ---
    # Sign-up doesn't check addresses (open sign-up), so a scheduled report could otherwise be sent
    # to anyone's inbox. NULL = not checked.
    f"ALTER TABLE {SCHEMA}.users ADD COLUMN IF NOT EXISTS email_checked_at timestamptz",
    # --- The answer cache (9.2, cache/answer_cache.py): a question's checked SQL, for the
    # next time it (or a close paraphrase) is asked on the same database. Never rows. pgvector is
    # already in this database (the schema index); here it's for the questions' embeddings.
    # connection_id NULL = the demo database, shared; else one saved database's (and so one
    # workspace's): deleting it deletes its entries. NULLS NOT DISTINCT: the demo's NULL counts
    # as one value, so one entry per question there too.
    # In `public` (where seed_northwind.py puts it too): the cache names it `public.vector`.
    "CREATE EXTENSION IF NOT EXISTS vector SCHEMA public",
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.answer_cache (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        connection_id uuid REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        schema_tag text NOT NULL CHECK (char_length(schema_tag) <= 64),
        question text NOT NULL CHECK (char_length(question) <= 2000),
        norm_question text NOT NULL,
        sql text NOT NULL,
        tables text[] NOT NULL DEFAULT '{{}}',
        embedding vector(768),
        source_cost_usd numeric(12, 6),
        created_at timestamptz NOT NULL DEFAULT now(),
        hits integer NOT NULL DEFAULT 0 CHECK (hits >= 0),
        last_hit_at timestamptz,
        UNIQUE NULLS NOT DISTINCT (connection_id, schema_tag, norm_question)
    )
    """,
    # --- Feedback (9.5): 👍/👎 on an answer, one per turn and user, and the examples admins
    # approve from them. The question and SQL stay in `turns`; a learned example copies them (it
    # outlives the conversation). `words`: the question as stemmed words, for full-text search.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.feedback (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        conversation_id uuid NOT NULL,
        n integer NOT NULL,
        user_id uuid NOT NULL REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        connection_id uuid REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        rating smallint NOT NULL CHECK (rating IN (-1, 1)),
        comment text CHECK (char_length(comment) <= 500),
        status text NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'approved', 'dismissed')),
        reviewed_by uuid REFERENCES {SCHEMA}.users (id) ON DELETE SET NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY (conversation_id, n) REFERENCES {SCHEMA}.turns (conversation_id, n)
            ON DELETE CASCADE,
        UNIQUE (conversation_id, n, user_id)
    )
    """,
    f"""
    CREATE INDEX IF NOT EXISTS feedback_for_review
        ON {SCHEMA}.feedback (workspace_id, created_at DESC)
    """,
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.learned_examples (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        workspace_id uuid NOT NULL REFERENCES {SCHEMA}.workspaces (id) ON DELETE CASCADE,
        connection_id uuid REFERENCES {SCHEMA}.connections (id) ON DELETE CASCADE,
        question text NOT NULL CHECK (char_length(question) <= 2000),
        sql text NOT NULL,
        tables text[] NOT NULL DEFAULT '{{}}',
        words tsvector GENERATED ALWAYS AS (to_tsvector('english', question)) STORED,
        approved_by uuid REFERENCES {SCHEMA}.users (id) ON DELETE SET NULL,
        feedback_id uuid REFERENCES {SCHEMA}.feedback (id) ON DELETE SET NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    # One example per wording, workspace and database. On a hash, like saved_questions: a plain
    # index refuses a value over 2,704 bytes, and 2,000 characters can be 8,000 (audit QM-22).
    # The DROP is the old unique constraint on the raw question. Both in this transaction, not
    # CONCURRENTLY: approve's ON CONFLICT needs one of the two at every moment, and the table is
    # small and written only when an admin approves an example.
    f"""
    ALTER TABLE {SCHEMA}.learned_examples
        DROP CONSTRAINT IF EXISTS learned_examples_workspace_id_connection_id_question_key
    """,
    f"""
    CREATE UNIQUE INDEX IF NOT EXISTS learned_examples_wording
        ON {SCHEMA}.learned_examples (workspace_id, connection_id, md5(question)) NULLS NOT DISTINCT
    """,
    f"""
    CREATE INDEX IF NOT EXISTS learned_examples_words
        ON {SCHEMA}.learned_examples USING gin (words)
    """,
    # Only each link's token hash, like refresh tokens: a database leak gives no working link.
    f"""
    CREATE TABLE IF NOT EXISTS {SCHEMA}.email_checks (
        token_hash text PRIMARY KEY CHECK (char_length(token_hash) = 64),
        user_id uuid NOT NULL REFERENCES {SCHEMA}.users (id) ON DELETE CASCADE,
        email text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL,
        used_at timestamptz
    )
    """,
    f"""
    CREATE INDEX IF NOT EXISTS email_checks_per_user
        ON {SCHEMA}.email_checks (user_id, created_at DESC)
    """,
)


def set_up(conn: psycopg.Connection, *, db_name: str, user: str, password: str) -> None:
    """Create (or reset) the role, the schema and its tables, in the caller's transaction."""
    role = sql.Identifier(user)
    schema = sql.Identifier(SCHEMA)
    database = sql.Identifier(db_name)
    # A login role with no special powers. sql.Literal quotes the password safely.
    attributes = sql.SQL(
        "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD {}"
    ).format(sql.Literal(password))
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
    verb = sql.SQL("ALTER" if exists else "CREATE")
    conn.execute(sql.SQL("{} ROLE {} WITH {}").format(verb, role, attributes))

    # Every lock taken from here on is held until the commit, and an ALTER TABLE takes the one
    # that stops even reads: wait for it at most LOCK_TIMEOUT (audit QM-23).
    conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(LOCK_TIMEOUT)))
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(schema))
    for table in TABLES:
        conn.execute(table.encode())
    _update_action_check(conn)

    tables = sql.SQL("ALL TABLES IN SCHEMA {}").format(schema)
    statements: list[sql.Composed] = [
        sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
            role, sql.Literal(APP_STATEMENT_TIMEOUT)
        ),
        # An unqualified name can only ever mean this schema.
        sql.SQL("ALTER ROLE {} SET search_path = {}").format(role, schema),
        # seed_northwind.py already took CONNECT away from PUBLIC, so each role is granted its own.
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, role),
        sql.SQL("REVOKE ALL ON SCHEMA {} FROM PUBLIC").format(schema),
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, role),
        # pgvector's type and operator live in `public` (9.2's cache uses them by their full
        # name). USAGE only lets the role find names there: it is granted no table in it, so
        # Northwind's data stays out of reach. Its search_path still leaves `public` out.
        sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role),
        # Start clean, then grant exactly this: rows only, so no DROP, ALTER or TRUNCATE.
        sql.SQL("REVOKE ALL ON {} FROM {}").format(tables, role),
        sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON {} TO {}").format(tables, role),
        # The audit log is append-only for the app (5.5): lines can be added, never changed.
        sql.SQL("REVOKE UPDATE, DELETE ON {} FROM {}").format(
            sql.Identifier(SCHEMA, "audit_log"), role
        ),
    ]
    for statement in statements:
        conn.execute(statement)


def actions_in(definition: str) -> set[str]:
    """The quoted values in a CHECK as Postgres prints it (`pg_get_constraintdef`):
    `CHECK ((action = ANY (ARRAY['ask'::text, 'rerun'::text])))` → {"ask", "rerun"}."""
    return {value.replace("''", "'") for value in re.findall(r"'((?:[^']|'')*)'", definition)}


def _update_action_check(conn: psycopg.Connection) -> None:
    """Give audit_log the current action list, only if it has another one (audit QM-23).

    Adding a CHECK reads every audit line under a lock that stops even reads, held until the
    commit. So an unchanged list is left alone, and a new one is added NOT VALID (it checks new
    lines only); `validate_pending` checks the old ones after the commit, under a lock that
    lets the app go on reading and writing."""
    row = conn.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = %s::regclass AND conname = 'audit_log_action_check'",
        (f"{SCHEMA}.audit_log",),
    ).fetchone()
    if row is not None and actions_in(row[0]) == set(AUDIT_ACTIONS):
        return
    conn.execute(
        f"""
        ALTER TABLE {SCHEMA}.audit_log
            DROP CONSTRAINT IF EXISTS audit_log_action_check,
            ADD CONSTRAINT audit_log_action_check CHECK (action IN ({_ACTIONS_SQL})) NOT VALID
        """.encode()
    )


def validate_pending(conn: psycopg.Connection) -> list[str]:
    """Check the existing rows against every NOT VALID constraint in the schema, in the
    caller's transaction (a new one, after set_up's commit). Returns their names.

    VALIDATE CONSTRAINT reads the whole table, but its lock (SHARE UPDATE EXCLUSIVE) only stops
    other schema changes and VACUUM, not the app's reads and writes. A constraint left NOT
    VALID (this step failed, or never ran) still checks every new row; the next run retries.

    Raises:
        psycopg.errors.CheckViolation: an old row breaks it (the list dropped an action in use).
    """
    conn.execute(sql.SQL("SET LOCAL lock_timeout = {}").format(sql.Literal(LOCK_TIMEOUT)))
    pending = conn.execute(
        "SELECT t.relname, c.conname FROM pg_constraint AS c "
        "JOIN pg_class AS t ON t.oid = c.conrelid "
        "WHERE c.connamespace = %s::regnamespace AND NOT c.convalidated ORDER BY 1, 2",
        (SCHEMA,),
    ).fetchall()
    for table, name in pending:
        conn.execute(
            sql.SQL("ALTER TABLE {} VALIDATE CONSTRAINT {}").format(
                sql.Identifier(SCHEMA, table), sql.Identifier(name)
            )
        )
    return [name for _table, name in pending]


def build_indexes(conn: psycopg.Connection) -> list[str]:
    """Build each missing LATER_INDEXES index CONCURRENTLY. Returns the names built.

    The app reads and writes the table all the while (the build's lock, SHARE UPDATE EXCLUSIVE,
    doesn't stop them). CONCURRENTLY can't run in a transaction, so this switches `conn`, which
    must have none open, to autocommit. A build that fails half-way leaves the index INVALID:
    never used, still kept up to date, and skipped by IF NOT EXISTS forever. So an invalid one is
    dropped and built again.
    """
    conn.autocommit = True
    conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(BUILD_LOCK_TIMEOUT)))
    built: list[str] = []
    for name, target in LATER_INDEXES:
        row = conn.execute(
            "SELECT i.indisvalid FROM pg_index AS i JOIN pg_class AS c ON c.oid = i.indexrelid "
            "WHERE c.relnamespace = %s::regnamespace AND c.relname = %s",
            (SCHEMA, name),
        ).fetchone()
        if row is not None and row[0]:
            continue
        if row is not None:  # left INVALID by a build that failed
            conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {SCHEMA}.{name}".encode())
        create = f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {SCHEMA}.{target}"
        conn.execute(create.encode())
        built.append(name)
    return built


def give_unowned_rows_to(conn: psycopg.Connection, email: str) -> int:
    """Give conversations and saved questions saved before 5.1 (no owner) to the account with
    `email`, in its first workspace. Returns how many rows changed.

    Never automatic: with open sign-up, "the first user" could be anyone.

    Raises:
        ConfigError: no account has that email (sign up first).
    """
    owner = conn.execute(
        f"""
        SELECT u.id, m.workspace_id FROM {SCHEMA}.users AS u
        JOIN {SCHEMA}.memberships AS m ON m.user_id = u.id
        WHERE u.email = %s ORDER BY m.created_at, m.workspace_id LIMIT 1
        """.encode(),
        (email.lower(),),
    ).fetchone()
    if owner is None:
        raise ConfigError(f"No account for {email!r}: sign up in the app first, then run it again")
    changed = 0
    for table in ("conversations", "saved_questions"):
        cursor = conn.execute(
            sql.SQL("UPDATE {} SET user_id = %s, workspace_id = %s WHERE user_id IS NULL").format(
                sql.Identifier(SCHEMA, table)
            ),
            owner,
        )
        changed += cursor.rowcount
    return changed


def main() -> int:
    """Set up the app's storage. Returns a process exit code (0 = success)."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Create or update the app's own storage.")
    parser.add_argument(
        "--owner",
        metavar="EMAIL",
        help="give conversations saved before logins existed to this account (sign up first)",
    )
    args = parser.parse_args()
    try:
        settings = get_settings()
        if settings.app_db_user is None or settings.app_db_password is None:
            raise ConfigError("Set APP_DB_USER and APP_DB_PASSWORD in .env first (.env.example)")
        # Like seeding, this is a job for the admin role. `with` = one transaction.
        with psycopg.connect(settings.admin_conninfo()) as conn:
            set_up(
                conn,
                db_name=settings.postgres_db,
                user=settings.app_db_user,
                password=settings.app_db_password.get_secret_value(),
            )
            if args.owner:
                changed = give_unowned_rows_to(conn, args.owner)
                logger.info("Gave %d unowned rows to %s.", changed, args.owner)
            conn.commit()  # saved; the slow parts come next, none of them blocks the app
            for name in validate_pending(conn):
                logger.info("Checked the existing rows against %s.", name)
            conn.commit()
            for name in build_indexes(conn):
                logger.info("Built the index %s.", name)
    except errors.LockNotAvailable:
        logger.error(
            "A table stayed in use for too long (lock_timeout), so setup stopped instead of "
            "making the app wait. Run it again, in a quieter moment: it only adds what is still "
            "missing."
        )
        return 1
    except (ConfigError, psycopg.Error) as exc:
        logger.error("Setting up the app's storage failed: %s", exc)
        return 1
    logger.info("App storage is ready: schema %r, role %r.", SCHEMA, settings.app_db_user)
    return 0


if __name__ == "__main__":
    sys.exit(main())

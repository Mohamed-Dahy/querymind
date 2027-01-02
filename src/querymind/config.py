"""Application settings, loaded once from environment variables and `.env`.

Usage:
    from querymind.config import get_settings

    settings = get_settings()
    settings.max_rows
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from cryptography.fernet import Fernet
from psycopg.conninfo import make_conninfo
from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ConfigError(Exception):
    """Required settings are missing or invalid."""


# (API key env var, model env var) each LLM provider needs.
_LLM_ENV_VARS = {
    "groq": ("GROQ_API_KEY", "GROQ_MODEL"),
    "gemini": ("GOOGLE_API_KEY", "GEMINI_MODEL"),
}


def _is_placeholder(secret: str) -> bool:
    """An example value from .env.example: `change-me-admin`, `gsk_your_key_here`, …"""
    value = secret.strip().lower()
    return value.startswith("change-me") or value.endswith("_here")


# Audit QM-10: the only SMTP hosts a password may be sent to without STARTTLS (this machine).
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Audit QM-01: the most bytes one query's rows may add up to. A 1,000-row answer is usually well
# under 1 MB; 5 MB leaves room for wide tables and stops a query built to fill the API's memory.
DEFAULT_MAX_RESULT_BYTES = 5_000_000
# The most it may be set to. The eval harness uses it for its own SQL (gold answers, BIRD's
# 50,000 rows): it is not the shared API process.
MAX_RESULT_BYTES_CEILING = 100_000_000


class Settings(BaseSettings):
    """Every setting QueryMind needs. Each field maps to an env var of the same name in CAPS."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",  # .env may hold variables for other tools (e.g. Docker Compose)
    )

    # --- Where this runs (audit QM-C1). prod: the API hides /docs, /redoc and /openapi.json,
    # and any secret still holding an example value from .env.example stops the start.
    app_env: Literal["dev", "prod"] = "dev"

    # --- Database ---
    postgres_host: str
    postgres_port: int = Field(gt=0, le=65535)
    postgres_db: str
    # TLS to our own database (6.7, ADR 033). Not set: libpq's default (prefer, or PGSSLMODE),
    # right for the local Docker database. A hosted one (Neon) wants verify-full: encrypted AND
    # the server's certificate checked against the trusted CAs, so nobody in between can pose as
    # it. Only our own connections: users' saved databases choose their own (db/remote.py).
    postgres_sslmode: Literal["disable", "prefer", "require", "verify-full"] | None = None
    # Superuser: the setup and seed scripts only (data/, scripts/build_index.py). Optional (audit
    # QM-09): the API and the scheduler never need it, so a server doesn't have to hold it. Both
    # or neither; empty = not set (the production compose blanks them for the API).
    postgres_admin_user: str | None = None
    postgres_admin_password: SecretStr | None = None
    # Read-only role the agent connects with.
    analyst_ro_user: str
    analyst_ro_password: SecretStr
    # The app's own role, for saved conversations (data/setup_app_db.py). Optional: not set =
    # history is off, and scripts, evals and CI jobs that don't need it work without it.
    app_db_user: str | None = None
    app_db_password: SecretStr | None = None
    # The API keeps these connections open and reuses them (Step 0, ADR 017): opening one costs
    # ~35-50 ms, and every logged-in request reads the app database (5.12). Scripts don't pool.
    app_pool_min_size: int = Field(default=2, ge=1)
    app_pool_max_size: int = Field(default=10, ge=1)
    # All busy or the database down this long: the request gets a 503 (like a 5 s query).
    app_pool_timeout_seconds: float = Field(default=5.0, gt=0)

    # --- Logins (5.1). The API needs both the app's role and JWT_SECRET; scripts and evals don't.
    # Signs the access tokens: anyone who has it can make a token for any user. 32+ characters.
    jwt_secret: SecretStr | None = Field(default=None, min_length=32)
    access_token_minutes: int = Field(default=15, ge=1, le=60)
    refresh_token_days: int = Field(default=14, ge=1, le=90)
    # The refresh cookie. Its path is what the *browser* sees: the Vite proxy (and later the
    # production server) puts the API under /api. Secure: sent over HTTPS only (and localhost).
    auth_cookie_path: str = "/api/auth"
    auth_cookie_secure: bool = True

    # --- Secrets store (5.7): encrypts saved LLM keys and database passwords. Comma-separated
    # Fernet keys: the first encrypts, every one decrypts (so a key can be rotated). Not set = the
    # secrets store can't be used; scripts and evals don't need it.
    secrets_key: Annotated[list[SecretStr], NoDecode] | None = None

    # --- Rate limits (5.6), per process. Questions on the demo key cost LLM calls on our key. ---
    rate_questions_per_minute: int = Field(default=10, ge=1)  # per user
    rate_questions_per_day: int = Field(default=200, ge=1)  # per user
    rate_questions_total_per_day: int = Field(default=1000, ge=1)  # all, on the demo key only
    # Per user, on the demo key only (11.2): tighter than the two above for a small free quota,
    # while a workspace's own key keeps those (a board is 7 questions). None = the same limits.
    rate_demo_questions_per_minute: int | None = Field(default=None, ge=1)
    rate_demo_questions_per_day: int | None = Field(default=None, ge=1)
    rate_reruns_per_minute: int = Field(default=30, ge=1)  # per user
    # Questions running at the same time (audit QM-13). Each holds one of the API's 40 worker
    # threads while it waits on the LLM or the database; the total leaves the rest for logins,
    # the health check and every other request.
    rate_questions_at_once_per_user: int = Field(default=3, ge=1)
    rate_questions_at_once_total: int = Field(default=24, ge=1)
    # "Build a board" (7.3) on the demo key: its plan and up to 6 questions, about 13 LLM calls in
    # a minute. False (the live demo, 11.2): boards need the workspace's own key, because a small
    # free quota (Groq: 10 requests a minute) can't run one; single questions still can.
    boards_on_demo_key: bool = True
    rate_logins_per_ip_per_minute: int = Field(default=10, ge=1)
    rate_logins_per_email_per_minute: int = Field(default=5, ge=1)
    rate_signups_per_ip_per_hour: int = Field(default=5, ge=1)
    # Saving an LLM key makes one test call (5.8): limited, so our server can't be used to try
    # out a list of stolen keys.
    rate_key_checks_per_hour: int = Field(default=10, ge=1)  # per user
    # Saving or re-testing a database connection (5.9) connects out to an address a user typed.
    rate_connection_checks_per_hour: int = Field(default=10, ge=1)  # per user
    # Adding a member by email (5.12) says whether that email has an account.
    rate_member_adds_per_hour: int = Field(default=30, ge=1)  # per admin

    # --- Users' own databases (5.9) ---
    # Development and tests only: lets a saved connection point at a private address (the Docker
    # database on 127.0.0.1) and skip TLS. Never on a shared server: it turns off the SSRF guard.
    allow_private_databases: bool = False
    # Alerts and scheduled reports (8.1): the API's loop wakes this often and runs what is due.
    # Off: watches are kept but don't run (e.g. a second API copy you want to keep quiet).
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = Field(default=60, ge=5, le=3600)
    # Email (8.3): alerts and reports by email, and the link that checks an address. No SMTP_HOST:
    # email is off (the inbox still works). The password is a secret like the others.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str = "QueryMind <alerts@localhost>"
    # Encrypt the connection (port 587) and check the server's certificate. False only for a test
    # server on this machine: with a password, anything else is refused (it would go unencrypted).
    smtp_starttls: bool = True
    # Where the web app is, for links in emails (the check link, "Open Alerts").
    app_base_url: str = "http://localhost:5173"
    # Onboarding (5.10): at most this many tables are described per run, one LLM call each on the
    # workspace's own key. Tables beyond it still work, without a description.
    onboarding_max_tables: int = Field(default=100, ge=1, le=1000)

    # --- Tracing (9.1): Langfuse Cloud; off unless both keys are set (CI, tests, laptops) ---
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    # The region is a choice: EU (this default) or https://us.cloud.langfuse.com. Demo questions
    # are sent there; own-key runs send only numbers (llm/tracing.py).
    langfuse_host: str = "https://cloud.langfuse.com"
    # Only to link each answer to its trace (Settings → Project in Langfuse); None = no link.
    langfuse_project_id: str | None = None
    langfuse_environment: str = Field(default="development", pattern=r"^[a-z0-9-_]{1,40}$")

    # --- LLM (Bedrock is added in Phase 6) ---
    llm_provider: Literal["groq", "gemini"]
    # 0 = most predictable output, which is what we want for SQL. (Gemini 3.x ignores it.)
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_timeout_seconds: int = Field(default=60, gt=0, le=600)
    # Each provider has its own key + model; only the active provider's pair is required.
    groq_api_key: SecretStr | None = None
    groq_model: str | None = None
    # 9.3: a cheaper model of the same provider (and key) for easy questions and the light steps
    # (agent/router.py), e.g. openai/gpt-oss-20b on Groq. Unset = no routing. Our key only.
    router_small_model: str | None = None
    google_api_key: SecretStr | None = None
    gemini_model: str | None = None

    # --- Query limits ---
    query_timeout_seconds: int = Field(default=10, gt=0, le=300)
    max_rows: int = Field(default=1000, gt=0, le=100_000)
    # Audit QM-01: rows are added up on the database (their text form) and the query is stopped
    # before the row that would go past this many bytes is sent (db/executor.py).
    max_result_bytes: int = Field(
        default=DEFAULT_MAX_RESULT_BYTES, ge=10_000, le=MAX_RESULT_BYTES_CEILING
    )
    # How many SQL queries the agent may try per question: the first + repairs after an error.
    max_sql_attempts: int = Field(default=3, ge=1, le=5)
    # 9.4: the planner's estimate (EXPLAIN, in its own units) is checked before each query runs.
    # Above `query_cost_warn` the answer says it may be slow; above `query_cost_max` the query is
    # refused and repaired. Users' own databases only warn (agent/registry.py: their units differ).
    # Northwind's answers cost under 1,000. A cross join of 3 big tables counted in full lands near
    # the refusal line (parallel plans estimate lower); 4 are far above it.
    query_cost_check: bool = True
    query_cost_warn: float = Field(default=100_000, gt=0)
    query_cost_max: float | None = Field(default=10_000_000, gt=0)

    # --- Answer cache (9.2): a question asked before reuses its checked SQL (cache/) ---
    answer_cache: bool = True
    # How alike two questions' embeddings must be (cosine, 1 = the same) to share SQL; the
    # literal guard still checks names and numbers. Tuned with `evals.cache`.
    cache_similarity: float = Field(default=0.95, gt=0, le=1)
    cache_ttl_days: int = Field(default=30, ge=1, le=365)
    # Per database and schema (audit QM-19): a lookup compares the question with every entry of its
    # scope, so this bounds its work; the least recently used are dropped first.
    cache_max_entries: int = Field(default=2000, ge=1, le=100_000)

    # --- Semantic layer (3.1, 3.2) ---
    # Business definitions shown to the LLM (metrics, synonyms, joins), one file per part of the
    # database. In .env: comma-separated, relative to where the app starts (the repo root).
    # Empty = none. NoDecode: read the env value as plain text, not as JSON.
    # The evals lab (UI U5.1): the committed results, and BIRD's downloaded questions (optional:
    # only they hold BIRD's text, which isn't committed).
    evals_snapshot_path: Path = Path("evals/snapshot.json")
    bird_questions_path: Path = Path("data/raw/bird/mini_dev_postgresql.json")
    semantic_layer_paths: Annotated[list[Path], NoDecode] = [
        Path("semantic_layer/northwind.yaml"),
        Path("semantic_layer/chinook.yaml"),
    ]

    # --- Schema retrieval (3.3) ---
    # Send the LLM only the tables a question needs. auto = only when the database has more than
    # RETRIEVAL_MIN_TABLES tables; on = always (needs GOOGLE_API_KEY and the index built by
    # scripts/build_index.py); off = always the whole schema.
    schema_retrieval: Literal["auto", "on", "off"] = "auto"
    retrieval_min_tables: int = Field(default=15, ge=0)
    retrieval_top_k: int = Field(default=5, ge=1, le=25)  # tables the search picks
    retrieval_max_tables: int = Field(default=8, ge=1, le=50)  # incl. follow-ups and join paths
    # How tables are ranked (3.4): vector (meaning) · keyword (exact words, Postgres full-text) ·
    # hybrid (both, fused by rank) · hybrid_rerank (hybrid + one LLM call reorders the top 10).
    retrieval_mode: Literal["vector", "keyword", "hybrid", "hybrid_rerank"] = "hybrid"
    # Few-shot examples (3.5): how many verified question → SQL pairs (semantic_layer/
    # <db>.examples.yaml) to show, the closest to the question. 0 = none. They come with
    # schema retrieval (same embedding, same index): with the whole schema there are none.
    few_shot_examples: int = Field(default=3, ge=0, le=10)
    # Query rewriting (3.6): a follow-up ("who looks after them?") is also rewritten into a
    # standalone question by one small LLM call, and both are searched. Only with history and
    # schema retrieval; the SQL prompt still gets the original question + the history. Off by
    # default: carry-over already got every follow-up its tables (ADR 005).
    query_rewriting: bool = False
    # Embeddings always use Google (GOOGLE_API_KEY), whatever LLM_PROVIDER is.
    embedding_model: str = "gemini-embedding-001"

    @field_validator("jwt_secret", mode="before")
    @classmethod
    def _empty_secret_is_unset(cls, value: object) -> object:
        """`JWT_SECRET=` (as in .env.example) means not set: scripts still run, the API won't."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("postgres_admin_user", "postgres_admin_password", mode="before")
    @classmethod
    def _empty_admin_is_unset(cls, value: object) -> object:
        """`POSTGRES_ADMIN_PASSWORD=` means not set. Docker Compose can't remove a variable that
        `env_file` brings, only override it with an empty value (docker-compose.prod.yml)."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("secrets_key", mode="before")
    @classmethod
    def _secret_keys_list(cls, value: object) -> object:
        """`SECRETS_KEY=new,old` → two keys; empty (as in .env.example) = not set."""
        if isinstance(value, str):
            keys = [part.strip() for part in value.split(",") if part.strip()]
            return keys or None
        return value

    @field_validator("secrets_key", mode="after")
    @classmethod
    def _secret_keys_are_fernet_keys(cls, keys: list[SecretStr] | None) -> list[SecretStr] | None:
        """Fail at start, not at the first save. The message never repeats the key itself."""
        for number, key in enumerate(keys or [], start=1):
            try:
                Fernet(key.get_secret_value())
            except ValueError:
                raise ValueError(
                    f"key {number} isn't a valid Fernet key (.env.example says how to make one)"
                ) from None
        return keys

    @field_validator("semantic_layer_paths", mode="before")
    @classmethod
    def _comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @model_validator(mode="after")
    def _app_role_is_its_own(self) -> Self:
        """Both or neither, never a role the agent or the setup scripts use; a pool that fits."""
        if (self.app_db_user is None) != (self.app_db_password is None):
            raise ValueError("APP_DB_USER and APP_DB_PASSWORD must be set together")
        if (self.postgres_admin_user is None) != (self.postgres_admin_password is None):
            raise ValueError("POSTGRES_ADMIN_USER and POSTGRES_ADMIN_PASSWORD must be set together")
        # Only the roles that are set: two unset ones (None) aren't "the same role".
        taken = {role for role in (self.analyst_ro_user, self.postgres_admin_user) if role}
        if self.app_db_user is not None and self.app_db_user in taken:
            raise ValueError("APP_DB_USER must be a role of its own, not the agent's or admin's")
        if self.app_pool_min_size > self.app_pool_max_size:
            raise ValueError("APP_POOL_MIN_SIZE can't be larger than APP_POOL_MAX_SIZE")
        return self

    @model_validator(mode="after")
    def _no_example_secrets_in_prod(self) -> Self:
        """Audit QM-C1: in prod, refuse the placeholders of .env.example (`change-me…`,
        `…_your_key_here`), so a copied example can't go live. Every secret is checked, also ones
        added later; the message names the variables, never a value."""
        if self.app_env != "prod":
            return self
        found = [
            name.upper()
            for name, value in self
            if isinstance(value, SecretStr) and _is_placeholder(value.get_secret_value())
        ]
        if found:
            raise ValueError(
                f"APP_ENV=prod refuses the example values of {', '.join(found)} "
                "(from .env.example): set real ones"
            )
        return self

    @model_validator(mode="after")
    def _smtp_password_is_never_sent_unencrypted(self) -> Self:
        """Audit QM-10: SMTP_STARTTLS=false with a password sends it in clear text. Only allowed to
        a server on this machine (a local test server), where nothing crosses a network."""
        if (
            self.smtp_host is not None
            and self.smtp_password is not None
            and not self.smtp_starttls
            and self.smtp_host.strip().lower() not in _LOCAL_HOSTS
        ):
            raise ValueError(
                "SMTP_STARTTLS=false would send SMTP_PASSWORD unencrypted to "
                f"{self.smtp_host}: turn STARTTLS on (allowed off only for localhost)"
            )
        return self

    @model_validator(mode="after")
    def _active_provider_is_configured(self) -> Self:
        """Runs after all fields load: the chosen LLM provider must have its key and model."""
        missing = self._missing_llm_settings()
        if missing:
            raise ValueError(
                f"{' and '.join(missing)} required when LLM_PROVIDER={self.llm_provider}"
            )
        return self

    def llm_credentials(self) -> tuple[str, SecretStr]:
        """Model name and API key of the active provider (LLM_PROVIDER)."""
        model, api_key = self._llm_pair()
        # Validation already guarantees both; this check also tells mypy they aren't None.
        if model is None or api_key is None:
            raise ConfigError(f"{' and '.join(self._missing_llm_settings())} not set")
        return model, api_key

    def _llm_pair(self) -> tuple[str | None, SecretStr | None]:
        match self.llm_provider:
            case "groq":
                return self.groq_model, self.groq_api_key
            case "gemini":
                return self.gemini_model, self.google_api_key

    def _missing_llm_settings(self) -> list[str]:
        """Env var names the active provider needs but that aren't set."""
        model, api_key = self._llm_pair()
        key_var, model_var = _LLM_ENV_VARS[self.llm_provider]
        missing = []
        if api_key is None:
            missing.append(key_var)
        if model is None:
            missing.append(model_var)
        return missing

    def readonly_conninfo(self) -> str:
        """Connection string for the read-only role. This is what the agent uses."""
        return self._conninfo(self.analyst_ro_user, self.analyst_ro_password)

    def admin_conninfo(self) -> str:
        """Connection string for the admin role. Setup and seed scripts only.

        Raises:
            ConfigError: POSTGRES_ADMIN_USER / POSTGRES_ADMIN_PASSWORD aren't set (the API runs
                without them, audit QM-09; the scripts that create roles and tables need them).
        """
        if self.postgres_admin_user is None or self.postgres_admin_password is None:
            raise ConfigError(
                "POSTGRES_ADMIN_USER and POSTGRES_ADMIN_PASSWORD are not set: the setup and seed "
                "scripts need the database's admin role (.env.example). The API doesn't."
            )
        return self._conninfo(self.postgres_admin_user, self.postgres_admin_password)

    def require_logins(self) -> SecretStr:
        """What the API needs for logins (5.1): the app's role and JWT_SECRET. Returns the secret.

        Raises:
            ConfigError: one of them isn't set; the API refuses to start.
        """
        missing = [
            name
            for name, value in (("APP_DB_USER", self.app_db_user), ("JWT_SECRET", self.jwt_secret))
            if value is None
        ]
        if missing or self.jwt_secret is None:
            raise ConfigError(f"The API needs {' and '.join(missing)} for logins (.env.example)")
        return self.jwt_secret

    def require_secrets_keys(self) -> list[SecretStr]:
        """The keys the secrets store encrypts with (5.7), newest first.

        Raises:
            ConfigError: SECRETS_KEY isn't set.
        """
        if not self.secrets_key:
            raise ConfigError("SECRETS_KEY is not set: the secrets store needs it (.env.example)")
        return self.secrets_key

    @property
    def email_enabled(self) -> bool:
        """Whether email is sent (8.3): only with an SMTP server configured."""
        return self.smtp_host is not None

    @property
    def history_enabled(self) -> bool:
        """Whether conversations are saved: only when the app's role is configured."""
        return self.app_db_user is not None

    def app_conninfo(self) -> str:
        """Connection string for the app's role: saved conversations only, never agent queries."""
        if self.app_db_user is None or self.app_db_password is None:
            raise ConfigError("APP_DB_USER and APP_DB_PASSWORD are not set")
        return self._conninfo(self.app_db_user, self.app_db_password)

    def _conninfo(self, user: str, password: SecretStr) -> str:
        # make_conninfo quotes each value correctly, even passwords with spaces or quotes.
        tls: dict[str, str] = {}
        if self.postgres_sslmode is not None:
            tls["sslmode"] = self.postgres_sslmode
        if self.postgres_sslmode == "verify-full":
            # The operating system's trusted CAs (libpq 16+), as db/remote.py does. psycopg's own
            # libpq finds them through SSL_CERT_FILE, which the API images set.
            tls["sslrootcert"] = "system"
        return make_conninfo(
            host=self.postgres_host,
            port=self.postgres_port,
            dbname=self.postgres_db,
            user=user,
            password=password.get_secret_value(),
            connect_timeout=10,
            **tls,
        )


def load_settings(env_file: str | None = ".env") -> Settings:
    """Build Settings, turning pydantic's validation error into one clear message.

    Pass `env_file=None` to read only real environment variables (used by tests).
    """
    try:
        return Settings(_env_file=env_file)
    except ValidationError as exc:
        raise ConfigError(_describe(exc)) from None


@lru_cache
def get_settings() -> Settings:
    """Return the settings, loaded once and then reused (fail fast on first call)."""
    return load_settings()


def _describe(exc: ValidationError) -> str:
    """List each bad setting by its env var name, e.g. 'POSTGRES_PORT: Input should be ...'."""
    lines = []
    for error in exc.errors():
        name = str(error["loc"][0]).upper() if error["loc"] else "SETTINGS"
        reason = "missing" if error["type"] == "missing" else error["msg"]
        lines.append(f"  - {name}: {reason}")
    return (
        "Invalid QueryMind configuration:\n"
        + "\n".join(lines)
        + "\nSet these in .env (see .env.example) or as environment variables."
    )

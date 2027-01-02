"""deploy/blitz.env.example (11.1; was render.yaml, 6.7/6.5): the live demo's settings are ones the
app reads, and secrets stay out.

Settings ignores variables it doesn't know (`extra="ignore"`: .env also holds Docker Compose's),
so a misspelled name in the dashboard would not fail anywhere: `RATE_QUESTIONS_TOTAL_PER_DAY`
written wrong means the default 1000 questions a day on our key, silently. These tests read the
file (nothing is deployed) and load its values into Settings as the container would.
"""

from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from querymind.config import Settings, load_settings
from querymind.insights.board import MAX_QUESTIONS
from querymind.llm import create_embedding_provider, create_llm_provider

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / "deploy" / "blitz.env.example"

# Read by the container, not by Settings: the host's port and the client-IP lines
# deploy/render-start.sh writes for nginx.
NOT_SETTINGS = {"PORT", "REAL_IP_HEADER", "REAL_IP_FROM"}

# Empty in the file, set in the dashboard: stand-ins of the right shape.
STAND_INS = {
    "POSTGRES_HOST": "ep-example.eu-central-1.aws.neon.tech",
    "ANALYST_RO_PASSWORD": "ro-stand-in",
    "APP_DB_PASSWORD": "app-stand-in",
    "JWT_SECRET": "j" * 48,
    "SECRETS_KEY": Fernet.generate_key().decode(),
    "GROQ_API_KEY": "gsk_stand_in",
}


def _env_vars() -> dict[str, str]:
    """NAME=value lines; comments (also commented-out names) and blank lines are skipped."""
    env: dict[str, str] = {}
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        assert sep, f"not NAME=value: {line!r}"
        assert name not in env, f"{name} is set twice"
        env[name] = value
    return env


def _is_secret(name: str) -> bool:
    field = Settings.model_fields.get(name.lower())
    return field is not None and "SecretStr" in str(field.annotation)


@pytest.fixture
def live_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings from the file's values and stand-ins for what it leaves empty, nothing else."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for name, value in _env_vars().items():
        if name not in NOT_SETTINGS:
            monkeypatch.setenv(name, value or STAND_INS.get(name, ""))
    return load_settings(env_file=None)


def test_every_variable_is_one_the_app_reads() -> None:
    unknown = [
        name
        for name in _env_vars()
        if name not in NOT_SETTINGS and name.lower() not in Settings.model_fields
    ]
    assert unknown == []


def test_secrets_are_set_in_the_dashboard_never_written_here() -> None:
    env = _env_vars()
    secrets = {name for name in env if _is_secret(name)}
    assert secrets >= {"JWT_SECRET", "SECRETS_KEY", "ANALYST_RO_PASSWORD", "APP_DB_PASSWORD"}
    assert "GROQ_API_KEY" in secrets
    assert [name for name in secrets if env[name]] == []
    # Every empty one has a stand-in, so the tests below load what the dashboard would.
    assert {name for name, value in env.items() if not value} <= STAND_INS.keys()


def test_the_api_never_gets_the_database_owner() -> None:
    # Audit QM-09: only the laptop's setup scripts use the owner (6.3).
    assert not _env_vars().keys() & {"POSTGRES_ADMIN_USER", "POSTGRES_ADMIN_PASSWORD"}


def test_the_app_starts_in_prod_at_its_address(live_settings: Settings) -> None:
    assert live_settings.app_env == "prod"
    assert live_settings.postgres_sslmode == "verify-full"
    assert live_settings.allow_private_databases is False
    assert live_settings.app_base_url == "https://querymind.prod.page"


def test_the_demo_runs_on_groq_gpt_oss_120b(live_settings: Settings) -> None:
    assert live_settings.llm_provider == "groq"
    assert live_settings.llm_credentials()[0] == "openai/gpt-oss-120b"
    assert create_llm_provider(live_settings).name == "groq"
    assert live_settings.router_small_model is None  # routing would spend a second model's quota


def test_no_request_goes_to_google(live_settings: Settings) -> None:
    # 6.10 / 11.2: Google's terms rule out its free tier for an app offered in the EEA. The LLM is
    # Groq (above); embeddings are the only other Google call, and there are none without a key.
    assert "GOOGLE_API_KEY" not in _env_vars()
    assert live_settings.google_api_key is None
    assert create_embedding_provider(live_settings) is None
    # So tables are found by keyword search, the one mode that needs no embeddings.
    assert live_settings.retrieval_mode == "keyword"
    assert live_settings.retrieval_max_tables == 10


def test_a_blank_google_key_still_means_no_call_to_google(
    live_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Emptied in the dashboard instead of deleted: still no embedder, so still no call.
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    blank = load_settings(env_file=None)
    assert blank.google_api_key is not None  # Settings reads it as an empty secret...
    assert create_embedding_provider(blank) is None  # ...which builds nothing


def test_the_caps_fit_groqs_free_quota(live_settings: Settings) -> None:
    s = live_settings
    # Groq's free 100 requests a day for gpt-oss-120b, 4 LLM calls a question at most.
    assert s.rate_questions_total_per_day * 4 <= 100
    # Per person on the demo key: under the total, and 8K tokens a minute with a question of
    # about 4,000-5,300 tokens means two a minute at most.
    assert (
        s.rate_demo_questions_per_day is not None and s.rate_demo_questions_per_minute is not None
    )
    assert s.rate_demo_questions_per_day < s.rate_questions_total_per_day
    assert s.rate_demo_questions_per_minute <= 2
    # A board (its plan + up to 6 questions) can't fit on the demo key, so it needs the visitor's
    # own key, whose general limits must then fit one within about a minute.
    assert s.boards_on_demo_key is False
    assert s.rate_questions_per_minute >= MAX_QUESTIONS + 1
    assert s.rate_questions_at_once_total == 4

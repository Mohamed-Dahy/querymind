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
    "GOOGLE_API_KEY": "google-stand-in",
    "GROQ_API_KEY": "groq-stand-in",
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


def test_the_demo_runs_on_gemini_flash_lite(live_settings: Settings) -> None:
    assert live_settings.llm_credentials()[0] == "gemini-3.5-flash-lite"
    assert live_settings.llm_provider == "gemini"
    assert live_settings.router_small_model is None  # routing would spend a second model's quota


def test_the_caps_are_set_and_fit_a_board(live_settings: Settings) -> None:
    s = live_settings
    # Flash-Lite's free 500 requests a day, 4 LLM calls a question at most (default: 1000).
    assert s.rate_questions_total_per_day * 4 <= 500
    assert s.rate_questions_per_day <= s.rate_questions_total_per_day
    # A board: its plan and its questions, one after another, within about a minute.
    assert s.rate_questions_per_minute >= MAX_QUESTIONS + 1
    assert s.rate_questions_at_once_total == 4

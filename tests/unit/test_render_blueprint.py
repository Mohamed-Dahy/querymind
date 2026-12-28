"""render.yaml (6.7, 6.5): the live demo's settings are ones the app reads, and secrets stay out.

Settings ignores variables it doesn't know (`extra="ignore"`: .env also holds Docker Compose's),
so a misspelled name in the Blueprint would not fail anywhere: `RATE_QUESTIONS_TOTAL_PER_DAY`
written wrong means the default 1000 questions a day on our key, silently. These tests read the
file (nothing is deployed) and load its values into Settings as Render would.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.fernet import Fernet

from querymind.config import Settings, load_settings
from querymind.insights.board import MAX_QUESTIONS

ROOT = Path(__file__).resolve().parents[2]
BLUEPRINT = ROOT / "render.yaml"

# Read by the container, not by Settings: nginx's port (Render's PORT) and the client-IP lines
# deploy/render-start.sh writes for nginx (6.8).
NOT_SETTINGS = {"PORT", "REAL_IP_HEADER", "REAL_IP_FROM"}

# What Render asks for in its Dashboard (`sync: false`), with stand-ins of the right shape.
STAND_INS = {
    "POSTGRES_HOST": "ep-example.eu-central-1.aws.neon.tech",
    "ANALYST_RO_PASSWORD": "ro-stand-in",
    "APP_DB_PASSWORD": "app-stand-in",
    "JWT_SECRET": "j" * 48,
    "SECRETS_KEY": Fernet.generate_key().decode(),
    "APP_BASE_URL": "https://querymind.onrender.com",
    "GOOGLE_API_KEY": "google-stand-in",
    "GROQ_API_KEY": "groq-stand-in",
}


def _env_vars() -> list[dict[str, Any]]:
    with BLUEPRINT.open(encoding="utf-8") as handle:
        blueprint: dict[str, Any] = yaml.safe_load(handle)
    (service,) = blueprint["services"]
    env_vars: list[dict[str, Any]] = service["envVars"]
    return env_vars


def _is_secret(name: str) -> bool:
    field = Settings.model_fields.get(name.lower())
    return field is not None and "SecretStr" in str(field.annotation)


@pytest.fixture
def render_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Settings from the Blueprint's values and stand-ins for its secrets, nothing else."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for var in _env_vars():
        if var["key"] not in NOT_SETTINGS:
            monkeypatch.setenv(var["key"], str(var.get("value", STAND_INS.get(var["key"], ""))))
    return load_settings(env_file=None)


def test_every_variable_is_one_the_app_reads() -> None:
    unknown = [
        var["key"]
        for var in _env_vars()
        if var["key"] not in NOT_SETTINGS and var["key"].lower() not in Settings.model_fields
    ]
    assert unknown == []


def test_secrets_are_asked_for_in_the_dashboard_never_written_here() -> None:
    secrets = [var for var in _env_vars() if _is_secret(var["key"])]
    assert {var["key"] for var in secrets} >= {"JWT_SECRET", "SECRETS_KEY", "GOOGLE_API_KEY"}
    written = [var["key"] for var in secrets if "value" in var or var.get("sync") is not False]
    assert written == []


def test_the_api_never_gets_the_database_owner() -> None:
    # Audit QM-09: only the laptop's setup scripts use the owner (6.3).
    keys = {var["key"] for var in _env_vars()}
    assert not keys & {"POSTGRES_ADMIN_USER", "POSTGRES_ADMIN_PASSWORD"}


def test_the_blueprint_starts_the_app_in_prod(render_settings: Settings) -> None:
    assert render_settings.app_env == "prod"
    assert render_settings.postgres_sslmode == "verify-full"
    assert render_settings.allow_private_databases is False


def test_the_demo_runs_on_gemini_flash_lite(render_settings: Settings) -> None:
    assert render_settings.llm_credentials()[0] == "gemini-3.5-flash-lite"
    assert render_settings.llm_provider == "gemini"
    assert render_settings.router_small_model is None  # routing would spend the Groq quota


def test_the_caps_are_set_and_fit_a_board(render_settings: Settings) -> None:
    s = render_settings
    # Flash-Lite's free 500 requests a day, 4 LLM calls a question at most (default: 1000).
    assert s.rate_questions_total_per_day * 4 <= 500
    assert s.rate_questions_per_day <= s.rate_questions_total_per_day
    # A board: its plan and its questions, one after another, within about a minute.
    assert s.rate_questions_per_minute >= MAX_QUESTIONS + 1
    assert s.rate_questions_at_once_total == 4

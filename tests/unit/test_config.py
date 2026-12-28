"""Tests for querymind.config: values load, types are checked, and bad config fails clearly."""

from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from querymind.config import ConfigError, Settings, load_settings

VALID_ENV = {
    "POSTGRES_HOST": "127.0.0.1",
    "POSTGRES_PORT": "5433",
    "POSTGRES_DB": "northwind",
    "POSTGRES_ADMIN_USER": "admin",
    "POSTGRES_ADMIN_PASSWORD": "admin-secret",
    "ANALYST_RO_USER": "analyst_ro",
    "ANALYST_RO_PASSWORD": "ro-secret",
    "LLM_PROVIDER": "groq",
    "GROQ_API_KEY": "gsk-secret",
    "GROQ_MODEL": "groq-model",
}


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Remove every QueryMind variable from the environment, so tests never see the real .env."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    return monkeypatch


@pytest.fixture
def valid_env(clean_env: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """A complete, valid environment."""
    for name, value in VALID_ENV.items():
        clean_env.setenv(name, value)
    return clean_env


def test_loads_values_and_converts_types(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)
    assert settings.postgres_port == 5433  # "5433" text became an int
    assert settings.llm_provider == "groq"
    assert settings.analyst_ro_password.get_secret_value() == "ro-secret"


def test_limits_have_safe_defaults(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)
    assert settings.query_timeout_seconds == 10
    assert settings.max_rows == 1000
    assert settings.max_sql_attempts == 3  # the first try + up to 2 repairs


def test_missing_required_variables_fail_with_their_names(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("POSTGRES_HOST", "127.0.0.1")
    with pytest.raises(ConfigError) as exc_info:
        load_settings(env_file=None)
    message = str(exc_info.value)
    assert "ANALYST_RO_PASSWORD: missing" in message
    assert "POSTGRES_ADMIN" not in message  # optional since audit QM-09
    assert "LLM_PROVIDER: missing" in message
    assert ".env.example" in message


@pytest.mark.parametrize(
    ("name", "bad_value"),
    [
        ("POSTGRES_PORT", "not-a-number"),
        ("POSTGRES_PORT", "70000"),
        ("LLM_PROVIDER", "openai"),
        ("MAX_ROWS", "0"),
        ("QUERY_TIMEOUT_SECONDS", "-5"),
    ],
)
def test_invalid_values_fail_with_their_names(
    valid_env: pytest.MonkeyPatch, name: str, bad_value: str
) -> None:
    valid_env.setenv(name, bad_value)
    with pytest.raises(ConfigError, match=name):
        load_settings(env_file=None)


def test_secrets_are_hidden_when_printed(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)
    text = repr(settings) + str(settings.model_dump())
    assert "admin-secret" not in text
    assert "ro-secret" not in text
    assert "gsk-secret" not in text


def test_llm_settings_have_safe_defaults(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)
    assert settings.llm_temperature == 0.0
    assert settings.llm_timeout_seconds == 60


@pytest.mark.parametrize(
    ("removed", "expected"),
    [
        (["GROQ_API_KEY"], "GROQ_API_KEY required when LLM_PROVIDER=groq"),
        (["GROQ_MODEL"], "GROQ_MODEL required when LLM_PROVIDER=groq"),
        (["GROQ_API_KEY", "GROQ_MODEL"], "GROQ_API_KEY and GROQ_MODEL required"),
    ],
)
def test_active_provider_needs_its_key_and_model(
    valid_env: pytest.MonkeyPatch, removed: list[str], expected: str
) -> None:
    for name in removed:
        valid_env.delenv(name)
    with pytest.raises(ConfigError, match=expected):
        load_settings(env_file=None)


def test_gemini_needs_its_own_key_and_model(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("LLM_PROVIDER", "gemini")
    with pytest.raises(ConfigError, match="GOOGLE_API_KEY and GEMINI_MODEL required"):
        load_settings(env_file=None)


def test_only_the_active_provider_is_required(valid_env: pytest.MonkeyPatch) -> None:
    # Gemini selected and configured; Groq's settings can be absent.
    valid_env.setenv("LLM_PROVIDER", "gemini")
    valid_env.setenv("GOOGLE_API_KEY", "google-secret")
    valid_env.setenv("GEMINI_MODEL", "gemini-model")
    valid_env.delenv("GROQ_API_KEY")
    valid_env.delenv("GROQ_MODEL")
    settings = load_settings(env_file=None)
    model, api_key = settings.llm_credentials()
    assert model == "gemini-model"
    assert api_key.get_secret_value() == "google-secret"


def test_llm_credentials_follow_the_active_provider(valid_env: pytest.MonkeyPatch) -> None:
    model, api_key = load_settings(env_file=None).llm_credentials()
    assert model == "groq-model"
    assert api_key.get_secret_value() == "gsk-secret"


def test_conninfo_uses_the_right_role(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)
    readonly = settings.readonly_conninfo()
    admin = settings.admin_conninfo()
    assert "user=analyst_ro" in readonly
    assert "password=ro-secret" in readonly
    assert "admin-secret" not in readonly
    assert "user=admin" in admin
    assert "port=5433" in readonly
    assert "dbname=northwind" in readonly


# --- TLS to our own database (6.7, ADR 033) ------------------------------------------------------


def test_without_postgres_sslmode_libpq_decides(valid_env: pytest.MonkeyPatch) -> None:
    # The local Docker database: no sslmode in the string, so libpq's default (or PGSSLMODE) holds.
    settings = load_settings(env_file=None)
    assert settings.postgres_sslmode is None
    for conninfo in (settings.readonly_conninfo(), settings.admin_conninfo()):
        assert "sslmode" not in conninfo
        assert "sslrootcert" not in conninfo


def test_verify_full_checks_the_certificate_on_every_role(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("POSTGRES_SSLMODE", "verify-full")
    valid_env.setenv("APP_DB_USER", "qm_app")
    valid_env.setenv("APP_DB_PASSWORD", "app-secret")
    settings = load_settings(env_file=None)
    for conninfo in (
        settings.readonly_conninfo(),
        settings.admin_conninfo(),
        settings.app_conninfo(),
    ):
        assert "sslmode=verify-full" in conninfo
        assert "sslrootcert=system" in conninfo  # the trusted CAs, not "any certificate"


def test_require_encrypts_without_a_ca(valid_env: pytest.MonkeyPatch) -> None:
    # The laptop's setup runs against Neon (6.3): encrypted, no CA bundle needed there.
    valid_env.setenv("POSTGRES_SSLMODE", "require")
    conninfo = load_settings(env_file=None).readonly_conninfo()
    assert "sslmode=require" in conninfo
    assert "sslrootcert" not in conninfo


def test_an_unknown_sslmode_fails_with_its_name(valid_env: pytest.MonkeyPatch) -> None:
    # A typo must stop the start, not fall back quietly to an unencrypted connection.
    valid_env.setenv("POSTGRES_SSLMODE", "verify_full")
    with pytest.raises(ConfigError, match="POSTGRES_SSLMODE"):
        load_settings(env_file=None)


# --- The admin role is for the setup scripts only (audit QM-09) --------------------------------


def test_settings_load_without_the_admin_role(valid_env: pytest.MonkeyPatch) -> None:
    # What the API's container has: no superuser login at all (and here no app role either:
    # two unset roles are not "the same role").
    valid_env.delenv("POSTGRES_ADMIN_USER")
    valid_env.delenv("POSTGRES_ADMIN_PASSWORD")

    settings = load_settings(env_file=None)

    assert (settings.postgres_admin_user, settings.postgres_admin_password) == (None, None)
    assert "user=analyst_ro" in settings.readonly_conninfo()  # the agent's role still works


def test_blank_admin_values_mean_not_set(valid_env: pytest.MonkeyPatch) -> None:
    # docker-compose.prod.yml can only blank them for the API (env_file brings them).
    valid_env.setenv("POSTGRES_ADMIN_USER", "")
    valid_env.setenv("POSTGRES_ADMIN_PASSWORD", " ")

    settings = load_settings(env_file=None)

    assert (settings.postgres_admin_user, settings.postgres_admin_password) == (None, None)


def test_without_the_admin_role_the_scripts_get_a_clear_error(
    valid_env: pytest.MonkeyPatch,
) -> None:
    valid_env.setenv("POSTGRES_ADMIN_USER", "")
    valid_env.setenv("POSTGRES_ADMIN_PASSWORD", "")
    settings = load_settings(env_file=None)

    with pytest.raises(ConfigError, match="POSTGRES_ADMIN_USER and POSTGRES_ADMIN_PASSWORD"):
        settings.admin_conninfo()


@pytest.mark.parametrize("name", ["POSTGRES_ADMIN_USER", "POSTGRES_ADMIN_PASSWORD"])
def test_the_admin_role_needs_both_settings(valid_env: pytest.MonkeyPatch, name: str) -> None:
    valid_env.delenv(name)

    with pytest.raises(ConfigError, match="set together") as info:
        load_settings(env_file=None)
    assert "admin-secret" not in str(info.value)


def test_the_api_starts_without_the_admin_role(valid_env: pytest.MonkeyPatch) -> None:
    # Everything the API itself asks of its settings at start, with no superuser login.
    valid_env.delenv("POSTGRES_ADMIN_USER")
    valid_env.delenv("POSTGRES_ADMIN_PASSWORD")
    valid_env.setenv("APP_DB_USER", "qm_app")
    valid_env.setenv("APP_DB_PASSWORD", "secret-app")
    valid_env.setenv("JWT_SECRET", "x" * 32)
    valid_env.setenv("SECRETS_KEY", Fernet.generate_key().decode())
    settings = load_settings(env_file=None)

    settings.require_logins()
    settings.require_secrets_keys()
    assert "user=qm_app" in settings.app_conninfo()


def test_an_unencrypted_smtp_password_stops_the_start_without_repeating_it(
    valid_env: pytest.MonkeyPatch,
) -> None:
    # Audit QM-10: what an operator sees, from .env, when STARTTLS is off for a real server.
    valid_env.setenv("SMTP_HOST", "smtp.example.com")
    valid_env.setenv("SMTP_PASSWORD", "mail-secret-value")
    valid_env.setenv("SMTP_STARTTLS", "false")

    with pytest.raises(ConfigError, match="unencrypted") as refused:
        load_settings(env_file=None)
    assert "mail-secret-value" not in str(refused.value)


# --- APP_ENV=prod refuses .env.example's placeholders (audit QM-C1) ----------------------------


@pytest.mark.parametrize(
    ("name", "example"),
    [
        ("POSTGRES_ADMIN_PASSWORD", "change-me-admin"),
        ("ANALYST_RO_PASSWORD", "change-me-readonly"),
        ("APP_DB_PASSWORD", "change-me-app"),
        ("SMTP_PASSWORD", "change-me"),
        ("GROQ_API_KEY", "gsk_your_key_here"),
        ("GOOGLE_API_KEY", "your_google_key_here"),
    ],
)
def test_prod_refuses_each_example_secret_without_repeating_it(
    valid_env: pytest.MonkeyPatch, name: str, example: str
) -> None:
    valid_env.setenv("APP_ENV", "prod")
    valid_env.setenv("APP_DB_USER", "qm_app")
    valid_env.setenv("APP_DB_PASSWORD", "a-real-app-password")
    valid_env.setenv("SMTP_HOST", "smtp.example.com")  # with STARTTLS on (the default)
    valid_env.setenv(name, example)

    with pytest.raises(ConfigError, match=f"refuses the example values of {name}") as refused:
        load_settings(env_file=None)
    assert example not in str(refused.value)


def test_dev_loads_the_example_secrets(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("ANALYST_RO_PASSWORD", "change-me-readonly")
    valid_env.setenv("GROQ_API_KEY", "gsk_your_key_here")

    assert load_settings(env_file=None).app_env == "dev"  # the default: local work as before


def test_prod_loads_real_secrets_and_names_every_example_left(
    valid_env: pytest.MonkeyPatch,
) -> None:
    valid_env.setenv("APP_ENV", "prod")
    assert load_settings(env_file=None).app_env == "prod"  # VALID_ENV has no examples

    valid_env.setenv("POSTGRES_ADMIN_PASSWORD", "Change-Me-Admin ")
    valid_env.setenv("GROQ_API_KEY", "gsk_your_key_here")
    with pytest.raises(ConfigError, match="POSTGRES_ADMIN_PASSWORD, GROQ_API_KEY"):
        load_settings(env_file=None)


def test_reads_values_from_env_file(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in VALID_ENV.items()), encoding="utf-8")
    settings = load_settings(env_file=str(env_file))
    assert settings.postgres_db == "northwind"


def test_real_env_vars_override_env_file(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in VALID_ENV.items()), encoding="utf-8")
    clean_env.setenv("MAX_ROWS", "50")
    assert load_settings(env_file=str(env_file)).max_rows == 50


def test_history_is_off_without_the_app_role(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)

    assert not settings.history_enabled
    with pytest.raises(ConfigError, match="APP_DB_USER"):
        settings.app_conninfo()


def test_history_is_on_with_the_app_role(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("APP_DB_USER", "qm_app")
    valid_env.setenv("APP_DB_PASSWORD", "secret-app")

    settings = load_settings(env_file=None)

    assert settings.history_enabled
    assert "user=qm_app" in settings.app_conninfo()
    assert "secret-app" not in repr(settings)


@pytest.mark.parametrize("name", ["APP_DB_USER", "APP_DB_PASSWORD"])
def test_the_app_role_needs_both_settings(valid_env: pytest.MonkeyPatch, name: str) -> None:
    valid_env.setenv(name, "value")

    with pytest.raises(ConfigError, match="set together"):
        load_settings(env_file=None)


@pytest.mark.parametrize("user", ["ANALYST_RO_USER", "POSTGRES_ADMIN_USER"])
def test_the_app_role_cant_be_the_agents_or_the_admins(
    valid_env: pytest.MonkeyPatch, user: str
) -> None:
    valid_env.setenv("APP_DB_USER", VALID_ENV[user])
    valid_env.setenv("APP_DB_PASSWORD", "secret-app")

    with pytest.raises(ConfigError, match="role of its own"):
        load_settings(env_file=None)


def test_the_app_pool_has_small_defaults_and_must_fit(valid_env: pytest.MonkeyPatch) -> None:
    settings = load_settings(env_file=None)
    assert (settings.app_pool_min_size, settings.app_pool_max_size) == (2, 10)
    assert settings.app_pool_timeout_seconds == 5.0

    valid_env.setenv("APP_POOL_MIN_SIZE", "11")
    with pytest.raises(ConfigError, match="APP_POOL_MIN_SIZE"):
        load_settings(env_file=None)


# --- Logins (5.1) ---


def test_an_empty_jwt_secret_means_not_set_and_the_api_refuses(
    valid_env: pytest.MonkeyPatch,
) -> None:
    # As in .env.example: scripts and evals still load; only the API needs the secret.
    valid_env.setenv("JWT_SECRET", "")
    valid_env.setenv("APP_DB_USER", "qm_app")
    valid_env.setenv("APP_DB_PASSWORD", "app-password")
    settings = load_settings(env_file=None)

    assert settings.jwt_secret is None
    with pytest.raises(ConfigError, match="JWT_SECRET"):
        settings.require_logins()


def test_a_short_jwt_secret_is_refused(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("JWT_SECRET", "too-short")

    with pytest.raises(ConfigError, match="JWT_SECRET: Value should have at least 32"):
        load_settings(env_file=None)


def test_logins_need_the_app_role_too(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("JWT_SECRET", "x" * 40)
    settings = load_settings(env_file=None)

    with pytest.raises(ConfigError, match="APP_DB_USER"):
        settings.require_logins()
    valid_env.setenv("APP_DB_USER", "qm_app")
    valid_env.setenv("APP_DB_PASSWORD", "app-password")
    assert load_settings(env_file=None).require_logins().get_secret_value() == "x" * 40


# --- Secrets store (5.7) ---


def test_an_empty_secrets_key_means_not_set(valid_env: pytest.MonkeyPatch) -> None:
    valid_env.setenv("SECRETS_KEY", "")  # as in .env.example: scripts and evals still load
    settings = load_settings(env_file=None)

    assert settings.secrets_key is None
    with pytest.raises(ConfigError, match="SECRETS_KEY is not set"):
        settings.require_secrets_keys()


def test_secrets_key_holds_new_and_old_keys_in_order(valid_env: pytest.MonkeyPatch) -> None:
    new, old = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    valid_env.setenv("SECRETS_KEY", f" {new} , {old} ")

    keys = load_settings(env_file=None).require_secrets_keys()

    assert [key.get_secret_value() for key in keys] == [new, old]


def test_a_bad_secrets_key_is_refused_without_repeating_it(
    valid_env: pytest.MonkeyPatch,
) -> None:
    good = Fernet.generate_key().decode()
    valid_env.setenv("SECRETS_KEY", f"{good},not-a-real-key-but-secret")

    with pytest.raises(ConfigError, match=r"SECRETS_KEY: .*key 2 isn't a valid Fernet key") as bad:
        load_settings(env_file=None)

    assert "not-a-real-key-but-secret" not in str(bad.value)
    assert good not in str(bad.value)

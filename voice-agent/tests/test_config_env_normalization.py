"""Hermetic coverage for the pure config-normalization helpers.

The helpers under test (``_apply_env`` and ``_read_secret_file``) only read the
process environment and the local filesystem, so every test here isolates its
inputs with ``monkeypatch`` / ``tmp_path``. No network, model, or audio access.
"""

from __future__ import annotations

import pytest

from voice_agent.config import AppConfig, _apply_env, _read_secret_file, load_config

_ENV_NAMES = (
    "NEO4J_URI",
    "NEO4J_USER",
    "NEO4J_PASSWORD",
    "NEO4J_PASSWORD_FILE",
    "NEO4J_DATABASE",
    "NEO4J_DEFAULT_SPEAKER",
    "SOPHIA_CAPTURE_DIR",
    "SOPHIA_LLM_PROVIDER",
    "SOPHIA_LLM_BASE_URL",
    "SOPHIA_LLM_API_KEY",
    "SOPHIA_LLM_MODEL",
    "SOPHIA_INTENT_PROVIDER",
    "SOPHIA_INTENT_BASE_URL",
    "SOPHIA_INTENT_API_KEY",
    "SOPHIA_INTENT_MODEL",
    "SOPHIA_TASK_MODEL",
    "SOPHIA_LLM_TIMEOUT",
    "SOPHIA_TASK_TIMEOUT",
    "SOPHIA_TASK_EXTRACT_TIMEOUT",
    "SOPHIA_OWNER_USER_ID",
    "SOPHIA_OWNER_OVERRIDE_ENABLED",
    "SOPHIA_OWNER_OVERRIDE_TOKEN",
    "SOPHIA_OWNER_OVERRIDE_TOKEN_FILE",
    "SOPHIA_ENROLLMENT_TOKEN",
    "SOPHIA_ENROLLMENT_TOKEN_FILE",
    "SOPHIA_OWNER_APPEND_MIN_SECONDS",
    "SOPHIA_OWNER_APPEND_MAX_SECONDS",
    "SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED",
    "SOPHIA_GLOBAL_SPEAKER_LINK_THRESHOLD",
    "SOPHIA_ADAPTIVE_THRESHOLD_ENABLED",
    "SOPHIA_ADAPTIVE_THRESHOLD_MIN",
    "SOPHIA_ADAPTIVE_THRESHOLD_MAX",
    "SOPHIA_ADAPTIVE_THRESHOLD_ALPHA",
    "SOPHIA_ADAPTIVE_THRESHOLD_MARGIN",
)


@pytest.fixture
def clean_env(monkeypatch):
    """Remove every config env var so each test starts from a known baseline."""
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize("raw", ["1", "true", "True", "yes", "ON"])
def test_owner_override_truthy_values(clean_env, raw: str) -> None:
    clean_env.setenv("SOPHIA_OWNER_OVERRIDE_ENABLED", raw)
    assert _apply_env(AppConfig()).auth.owner_override_enabled is True


@pytest.mark.parametrize("raw", ["0", "false", "no", "off", "FALSE"])
def test_global_speaker_link_falsey_values(clean_env, raw: str) -> None:
    clean_env.setenv("SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED", raw)
    assert _apply_env(AppConfig()).auth.global_speaker_link_enabled is False


def test_adaptive_threshold_boolean_env(clean_env) -> None:
    clean_env.setenv("SOPHIA_ADAPTIVE_THRESHOLD_ENABLED", "yes")
    assert _apply_env(AppConfig()).auth.adaptive_threshold_enabled is True


def test_empty_boolean_env_keeps_default(clean_env) -> None:
    # An empty string is treated as "unset" rather than as a falsey literal.
    clean_env.setenv("SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED", "")
    clean_env.setenv("SOPHIA_ADAPTIVE_THRESHOLD_ENABLED", "")
    config = _apply_env(AppConfig())
    assert config.auth.global_speaker_link_enabled is True
    assert config.auth.adaptive_threshold_enabled is True


def test_numeric_auth_env_coercion(clean_env) -> None:
    values = {
        "SOPHIA_OWNER_APPEND_MIN_SECONDS": "1.5",
        "SOPHIA_OWNER_APPEND_MAX_SECONDS": "45.25",
        "SOPHIA_GLOBAL_SPEAKER_LINK_THRESHOLD": "0.91",
        "SOPHIA_ADAPTIVE_THRESHOLD_MIN": "0.55",
        "SOPHIA_ADAPTIVE_THRESHOLD_MAX": "0.99",
        "SOPHIA_ADAPTIVE_THRESHOLD_ALPHA": "0.2",
        "SOPHIA_ADAPTIVE_THRESHOLD_MARGIN": "0.075",
    }
    for name, value in values.items():
        clean_env.setenv(name, value)
    auth = _apply_env(AppConfig()).auth
    assert auth.owner_append_min_seconds == 1.5
    assert auth.owner_append_max_seconds == 45.25
    assert auth.global_speaker_link_threshold == 0.91
    assert auth.adaptive_threshold_min == 0.55
    assert auth.adaptive_threshold_max == 0.99
    assert auth.adaptive_threshold_alpha == 0.2
    assert auth.adaptive_threshold_margin == 0.075


def test_llm_timeout_env_coercion(clean_env) -> None:
    clean_env.setenv("SOPHIA_LLM_TIMEOUT", "12.5")
    clean_env.setenv("SOPHIA_TASK_TIMEOUT", "7")
    clean_env.setenv("SOPHIA_TASK_EXTRACT_TIMEOUT", "3.25")
    llm = _apply_env(AppConfig()).llm
    assert llm.timeout == 12.5
    assert llm.task_timeout == 7.0
    assert llm.task_extract_timeout == 3.25


def test_explicit_owner_token_wins_over_file(clean_env, tmp_path) -> None:
    token_file = tmp_path / "owner.token"
    token_file.write_text("from-file\n")
    clean_env.setenv("SOPHIA_OWNER_OVERRIDE_TOKEN", "explicit-token")
    clean_env.setenv("SOPHIA_OWNER_OVERRIDE_TOKEN_FILE", str(token_file))
    assert _apply_env(AppConfig()).auth.owner_override_token == "explicit-token"


def test_token_files_used_when_tokens_absent(clean_env, tmp_path) -> None:
    owner_file = tmp_path / "owner.token"
    owner_file.write_text("  owner-from-file \n")
    enroll_file = tmp_path / "enroll.token"
    enroll_file.write_text("enroll-from-file")
    clean_env.setenv("SOPHIA_OWNER_OVERRIDE_TOKEN_FILE", str(owner_file))
    clean_env.setenv("SOPHIA_ENROLLMENT_TOKEN_FILE", str(enroll_file))
    auth = _apply_env(AppConfig()).auth
    assert auth.owner_override_token == "owner-from-file"
    assert auth.enrollment_token == "enroll-from-file"


def test_empty_secret_files_yield_none(clean_env, tmp_path) -> None:
    empty = tmp_path / "empty.token"
    empty.write_text("   \n\n")
    clean_env.setenv("SOPHIA_OWNER_OVERRIDE_TOKEN_FILE", str(empty))
    clean_env.setenv("SOPHIA_ENROLLMENT_TOKEN_FILE", str(empty))
    auth = _apply_env(AppConfig()).auth
    assert auth.owner_override_token is None
    assert auth.enrollment_token is None


def test_read_secret_file_expands_user_home(clean_env, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    secret = tmp_path / "secret.txt"
    secret.write_text("homed-secret")
    assert _read_secret_file("~/secret.txt") == "homed-secret"


def test_neo4j_default_speaker_env(clean_env) -> None:
    clean_env.setenv("NEO4J_DEFAULT_SPEAKER", "Alice")
    assert _apply_env(AppConfig()).neo4j.default_speaker_name == "Alice"


def test_empty_neo4j_password_file_keeps_password_none(clean_env, tmp_path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("\n")
    clean_env.setenv("NEO4J_PASSWORD_FILE", str(empty))
    assert _apply_env(AppConfig()).neo4j.password is None


def test_env_overrides_yaml_values(clean_env, tmp_path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("llm:\n  provider: yaml-provider\n  timeout: 99\n")
    clean_env.setenv("SOPHIA_LLM_PROVIDER", "env-provider")
    clean_env.setenv("SOPHIA_LLM_TIMEOUT", "4.5")
    config = load_config(str(cfg_file))
    assert config.llm.provider == "env-provider"
    assert config.llm.timeout == 4.5

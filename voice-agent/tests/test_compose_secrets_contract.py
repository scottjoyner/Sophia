from __future__ import annotations

import argparse
import hashlib
import hmac
import shutil
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from voice_agent.auth.enroll import EnrollmentError
from voice_agent.cli import _require_owner_override
from voice_agent.config import (
    AppConfig,
    AuthConfig,
    Neo4jConfig,
    PathsConfig,
    ServerConfig,
    load_config,
)
from voice_agent.server.app import create_app
from voice_agent.server.auth_session import create_session_token, verify_session_token

REPO = Path(__file__).resolve().parents[2]
VOICE_AGENT = REPO / "voice-agent"
COMPOSE_PATH = VOICE_AGENT / "docker-compose.yml"
ENV_EXAMPLE_PATH = VOICE_AGENT / ".env.example"

# Every one of these has an insecure fallback in the code, so compose must not
# be able to boot without it:
#   SOPHIA_ENROLLMENT_TOKEN -> /voiceprints/enroll is anonymous (voice poisoning)
#   SOPHIA_SESSION_SECRET   -> "insecure-dev-secret-change-me" cookie HMAC key
#   SOPHIA_APP_PASSWORD     -> "sophia" console passphrase
REQUIRED_SECRET_VARS = (
    "SOPHIA_ENROLLMENT_TOKEN",
    "SOPHIA_SESSION_SECRET",
    "SOPHIA_APP_PASSWORD",
)

# Secrets that legitimately stay optional: each has a working default, or the
# deployment can mount the value from a file instead (NEO4J_PASSWORD_FILE).
OPTIONAL_SECRET_VARS = (
    "ASSISTX_VOICE_WEBHOOK_SECRET",
    "VOICE_WEBHOOK_SECRET",
    "NEO4J_PASSWORD",
    "SOPHIA_INTENT_API_KEY",
)


def _compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def _compose_text() -> str:
    return COMPOSE_PATH.read_text(encoding="utf-8")


def _env_example_text() -> str:
    return ENV_EXAMPLE_PATH.read_text(encoding="utf-8")


def _shared_env(compose: dict) -> dict[str, str]:
    """The x-sophia-env anchor that every service inherits."""
    env = compose["x-sophia-env"]
    assert isinstance(env, dict)
    return {str(key): "" if value is None else str(value) for key, value in env.items()}


def _fake_which(name: str) -> str | None:
    return "/usr/bin/ffmpeg" if name == "ffmpeg" else None


def _config(tmp_path: Path, *, auth: AuthConfig | None = None) -> AppConfig:
    return AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
            capture_dir=str(tmp_path / "captures"),
        ),
        auth=auth or AuthConfig(),
        server=ServerConfig(),
        neo4j=Neo4jConfig(password=None),
    )


# --- compose fail-fast contract ------------------------------------------------


def test_compose_requires_the_three_mandatory_secrets() -> None:
    env = _shared_env(_compose())

    for name in REQUIRED_SECRET_VARS:
        assert name in env, f"{name} missing from the compose env anchor"
        value = env[name]
        assert value.startswith("${" + name + ":?"), (
            f"{name} must use ${{VAR:?message}} so compose refuses to render without it, got {value!r}"
        )
        # The message must name the variable and where to set it.
        assert value[len("${" + name + ":?") : -1].strip(), f"{name} needs a non-empty :? message"


def test_compose_uses_no_other_fail_fast_or_required_vars() -> None:
    """Guard against a `:?` creeping onto an optional var and breaking bootstrap."""
    env = _shared_env(_compose())

    fail_fast = {
        name
        for name, value in env.items()
        if "${" in value and ":?" in value
    }
    assert fail_fast == set(REQUIRED_SECRET_VARS)

    required_alt_syntax = {
        name for name, value in env.items() if "${" in value and value.split(":-", 1)[0].endswith(":?")
    }
    assert not required_alt_syntax


def test_compose_keeps_defaults_for_genuinely_optional_vars() -> None:
    env = _shared_env(_compose())

    for name in OPTIONAL_SECRET_VARS:
        value = env[name]
        assert value.startswith("${" + name + ":-"), f"{name} lost its default: {value!r}"
        assert ":?" not in value, f"{name} must stay optional: {value!r}"


def test_compose_still_defaults_the_auto_router_profile() -> None:
    """The ported block must not disturb the strict-offline router defaults."""
    env = _shared_env(_compose())

    assert env["SOPHIA_INTENT_PROVIDER"] == "${SOPHIA_INTENT_PROVIDER:-openai}"
    assert env["SOPHIA_INTENT_MODEL"] == "${SOPHIA_INTENT_MODEL:-auto/fast}"
    assert env["SOPHIA_TASK_MODEL"] == "${SOPHIA_TASK_MODEL:-auto/high-quality}"
    assert env["NEO4J_DATABASE"] == "${NEO4J_DATABASE:-neo4j}"


def test_compose_healthcheck_still_gates_on_readyz_with_start_period() -> None:
    healthcheck = _compose()["services"]["sophia-voice"]["healthcheck"]

    probe = " ".join(healthcheck["test"])
    assert "/readyz" in probe
    assert "/healthz" not in probe
    assert healthcheck["start_period"], "start-period keeps cold starts from flapping the container"


def test_every_service_inherits_the_mandatory_secrets() -> None:
    compose = _compose()
    env = _shared_env(compose)

    for service_name, service in compose["services"].items():
        assert service["environment"] == env, f"{service_name} does not use the shared env anchor"
        for name in REQUIRED_SECRET_VARS:
            assert name in service["environment"], f"{service_name} is missing {name}"


# --- owner override: fail-closed, not required -------------------------------


def test_compose_owner_override_is_off_by_default() -> None:
    """An enabled-but-unkeyed owner override must never be the shipped default."""
    env = _shared_env(_compose())

    assert env["SOPHIA_OWNER_OVERRIDE_ENABLED"] == "${SOPHIA_OWNER_OVERRIDE_ENABLED:-false}"
    assert env["SOPHIA_OWNER_OVERRIDE_TOKEN"] == "${SOPHIA_OWNER_OVERRIDE_TOKEN:-}"
    assert ":?" not in env["SOPHIA_OWNER_OVERRIDE_TOKEN"], (
        "owner override stays optional: it is disabled by default and gated at request time, "
        "so requiring it would tax every dev bootstrap"
    )


def test_owner_override_enabled_without_token_is_rejected_at_request_time(tmp_path, monkeypatch) -> None:
    """The runtime half of the compose decision: enabled + empty token => 503."""
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    monkeypatch.delenv("SOPHIA_OWNER_OVERRIDE_TOKEN", raising=False)

    config = _config(tmp_path, auth=AuthConfig(owner_override_enabled=True, owner_override_token=None))
    with TestClient(create_app(config)) as client:
        response = client.post(
            "/voiceprints/owner-override-enroll",
            files={"audio": ("voice.wav", b"RIFF0000WAVEfmt ", "audio/wav")},
            data={"user_id": config.auth.owner_user_id, "admin_key": "anything"},
        )

    assert response.status_code == 503
    assert "not configured" in response.json()["detail"]


def test_owner_override_enabled_without_token_degrades_readiness_without_blocking(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    monkeypatch.delenv("SOPHIA_OWNER_OVERRIDE_TOKEN", raising=False)

    config = _config(tmp_path, auth=AuthConfig(owner_override_enabled=True, owner_override_token=None))
    with TestClient(create_app(config)) as client:
        response = client.get("/readyz")

    body = response.json()
    override = body["checks"]["owner_override"]
    assert response.status_code == 200, "a misconfigured admin endpoint must not take the service down"
    assert override["ok"] is False
    assert override["blocking"] is False
    assert override["enabled"] is True
    assert override["key_configured"] is False
    assert "SOPHIA_OWNER_OVERRIDE_TOKEN" in override["reason"]


def test_owner_override_cli_refuses_an_empty_token(tmp_path, monkeypatch) -> None:
    """cli.py hard-errors rather than falling back to an anonymous enroll."""
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    monkeypatch.delenv("SOPHIA_OWNER_OVERRIDE_TOKEN", raising=False)
    config = _config(tmp_path, auth=AuthConfig(owner_override_enabled=True, owner_override_token=None))

    with pytest.raises(EnrollmentError, match="SOPHIA_OWNER_OVERRIDE_TOKEN"):
        _require_owner_override(config, config.auth.owner_user_id, "")


# --- mandatory secrets actually change runtime behaviour ----------------------


def test_mandatory_session_secret_disables_the_insecure_cookie_fallback(monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "a-real-session-secret")
    monkeypatch.delenv("SOPHIA_OWNER_OVERRIDE_TOKEN", raising=False)

    token = create_session_token()

    assert verify_session_token(token)
    # A cookie minted under the committed default must not validate here.
    session_id, expires, _ = token.split(".")
    body = f"{session_id}.{int(expires) + 3600}"
    forged = hmac.new(b"insecure-dev-secret-change-me", body.encode(), hashlib.sha256).hexdigest()
    assert not verify_session_token(f"{body}.{forged}")


def test_mandatory_vars_are_the_ones_the_code_actually_reads(monkeypatch) -> None:
    """The three required names must be real config inputs, not invented ones."""
    monkeypatch.setenv("SOPHIA_ENROLLMENT_TOKEN", "enroll-secret")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "session-secret")
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "app-pass")

    config = load_config(None)

    assert config.auth.enrollment_token == "enroll-secret"
    env = _shared_env(_compose())
    assert set(REQUIRED_SECRET_VARS) <= set(env)


# --- .env.example documents the mandate --------------------------------------


def test_env_example_documents_every_mandatory_secret() -> None:
    text = _env_example_text()

    for name in REQUIRED_SECRET_VARS:
        assert f"\n{name}=" in text, f"{name} is not in .env.example"


def test_env_example_explains_why_and_how_to_generate() -> None:
    text = _env_example_text()

    assert "openssl rand -hex 32" in text
    assert "REQUIRED SECRETS" in text
    assert "poisoning" in text
    assert "insecure-dev-secret-change-me" in text
    assert ".env" in text


def test_env_example_owner_override_is_fail_closed() -> None:
    text = _env_example_text()

    assert "\nSOPHIA_OWNER_OVERRIDE_ENABLED=false\n" in text
    assert "SOPHIA_OWNER_OVERRIDE_TOKEN=" in text


# --- the compose file keeps its rationale ------------------------------------


def test_compose_documents_the_fail_fast_rationale() -> None:
    text = _compose_text()

    assert "Mandatory secrets" in text
    assert "poisoning" in text
    assert "forgeable" in text

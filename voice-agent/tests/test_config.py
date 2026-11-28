from __future__ import annotations

from pathlib import Path

import pytest

from voice_agent.config import AppConfig, load_config


def test_load_config_defaults_without_env(monkeypatch) -> None:
    monkeypatch.delenv("NEO4J_URI", raising=False)
    monkeypatch.delenv("SOPHIA_LLM_PROVIDER", raising=False)
    config = load_config(None)
    assert isinstance(config, AppConfig)
    assert config.llm.provider == "mock"
    assert config.auth.owner_user_id == "scott"


def test_load_config_reads_neo4j_env(monkeypatch) -> None:
    monkeypatch.setenv("NEO4J_URI", "bolt://example:7687")
    monkeypatch.setenv("NEO4J_USER", "neo")
    monkeypatch.setenv("NEO4J_PASSWORD", "sekret")
    monkeypatch.setenv("NEO4J_DATABASE", "prod")
    config = load_config(None)
    assert config.neo4j.uri == "bolt://example:7687"
    assert config.neo4j.user == "neo"
    assert config.neo4j.password == "sekret"
    assert config.neo4j.database == "prod"


def test_load_config_reads_llm_and_auth_env(monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_LLM_PROVIDER", "openai")
    monkeypatch.setenv("SOPHIA_LLM_MODEL", "gpt-x")
    monkeypatch.setenv("SOPHIA_INTENT_PROVIDER", "hermes")
    monkeypatch.setenv("SOPHIA_OWNER_USER_ID", "bob")
    monkeypatch.setenv("SOPHIA_OWNER_OVERRIDE_ENABLED", "true")
    monkeypatch.setenv("SOPHIA_ADAPTIVE_THRESHOLD_MIN", "0.5")
    config = load_config(None)
    assert config.llm.provider == "openai"
    assert config.llm.model == "gpt-x"
    assert config.llm.intent_provider == "hermes"
    assert config.auth.owner_user_id == "bob"
    assert config.auth.owner_override_enabled is True
    assert config.auth.adaptive_threshold_min == 0.5


def test_load_config_from_yaml_file(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("SOPHIA_LLM_PROVIDER", raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "llm:\n  provider: openai\n  model: custom-model\n"
        "auth:\n  threshold: 0.9\n"
        "neo4j:\n  password: fromfile\n"
    )
    config = load_config(str(cfg))
    assert config.llm.provider == "openai"
    assert config.llm.model == "custom-model"
    assert config.auth.threshold == 0.9
    assert config.neo4j.password == "fromfile"


def test_read_secret_file(tmp_path) -> None:
    from voice_agent.config import _read_secret_file

    secret = tmp_path / "secret.txt"
    secret.write_text("  topsecret  \n")
    assert _read_secret_file(str(secret)) == "topsecret"
    assert _read_secret_file(str(tmp_path / "missing.txt")) is None


def test_password_file_override(tmp_path, monkeypatch) -> None:
    secret = tmp_path / "neo4j_pass.txt"
    secret.write_text("filepassword")
    monkeypatch.setenv("NEO4J_PASSWORD_FILE", str(secret))
    monkeypatch.delenv("NEO4J_PASSWORD", raising=False)
    config = load_config(None)
    assert config.neo4j.password == "filepassword"


def test_capture_dir_env(tmp_path, monkeypatch) -> None:
    capture = tmp_path / "captures"
    monkeypatch.setenv("SOPHIA_CAPTURE_DIR", str(capture))
    config = load_config(None)
    assert config.paths.capture_dir == str(capture)


def test_runtime_env_overrides_do_not_leak_into_neo4j_config(monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_ALLOW_HF_DOWNLOADS", "true")
    monkeypatch.setenv("SOPHIA_MAX_MEMORY_GB", "4")
    monkeypatch.setenv("SOPHIA_AUDIO_CONVERSION_ENABLED", "false")
    monkeypatch.setenv("NEO4J_URI", "bolt://example:7687")

    config = load_config(None)

    assert config.runtime.allow_hf_downloads is True
    assert config.runtime.max_memory_gb == 4.0
    assert config.runtime.audio_conversion_enabled is False
    assert config.neo4j.uri == "bolt://example:7687"
    assert "allow_hf_downloads" not in config.neo4j.model_dump()


def test_meeting_queue_defaults_are_conservative_for_a_cpu_only_box(monkeypatch) -> None:
    """One meeting at a time: an in-flight job holds the decoded clip in RAM."""

    for name in (
        "SOPHIA_MEETING_MAX_CONCURRENCY",
        "SOPHIA_MEETING_MAX_QUEUE",
        "SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)

    config = load_config(None)

    assert config.runtime.meeting_max_concurrency == 1
    assert config.runtime.meeting_max_queue == 2
    assert config.runtime.meeting_queue_retry_after_seconds == 30.0


def test_meeting_queue_env_overrides(monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_MEETING_MAX_CONCURRENCY", "3")
    monkeypatch.setenv("SOPHIA_MEETING_MAX_QUEUE", "5")
    monkeypatch.setenv("SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS", "12.5")

    config = load_config(None)

    assert config.runtime.meeting_max_concurrency == 3
    assert config.runtime.meeting_max_queue == 5
    assert config.runtime.meeting_queue_retry_after_seconds == 12.5


def test_meeting_queue_yaml_config(tmp_path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("runtime:\n  meeting_max_concurrency: 2\n  meeting_max_queue: 0\n")

    config = load_config(str(cfg))

    assert config.runtime.meeting_max_concurrency == 2
    assert config.runtime.meeting_max_queue == 0
    assert config.runtime.meeting_task_ttl_hours == 24.0  # untouched defaults survive

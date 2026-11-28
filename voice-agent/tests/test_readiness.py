from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from voice_agent.config import (
    AppConfig,
    Neo4jConfig,
    PathsConfig,
    RuntimeConfig,
    ServerConfig,
    STTConfig,
)
from voice_agent.server.app import create_app
from voice_agent.server.readiness import (
    REQUIRED_REGISTRY_TABLES,
    Neo4jWriteProbe,
    build_readiness_report,
    graph_write_status,
)

EXPECTED_CHECKS = {
    "artifacts_dir",
    "capture_dir",
    "voiceprint_registry",
    "relay_store",
    "ffmpeg",
    "protocol",
    "model_config",
    "providers",
    "stt_engine",
    "memory_graph",
    "owner_override",
}

# P1.2: ``/readyz`` also reports the bounded meeting queue. It is added by the
# route (with the live queue it owns), so it is not part of the config-only
# ``build_readiness_report`` matrix below — and it is informational by contract.
ROUTE_CHECKS = EXPECTED_CHECKS | {"meeting_queue"}

BLOCKING_CHECKS = {
    "artifacts_dir",
    "capture_dir",
    "voiceprint_registry",
    "ffmpeg",
    "protocol",
    "model_config",
}


def _fake_which(name: str) -> str | None:
    """Pretend the host has the binaries the container image installs."""
    return "/usr/bin/ffmpeg" if name == "ffmpeg" else None


def _config(tmp_path: Path, **kwargs) -> AppConfig:
    return AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
            capture_dir=str(tmp_path / "captures"),
        ),
        **kwargs,
    )


def _prepared_config(tmp_path: Path, **kwargs) -> AppConfig:
    """Config for direct ``build_readiness_report`` calls, with stores created.

    ``create_app`` is the only thing that materialises the registry/relay SQLite
    files, so it is reused here instead of hand-rolling schema.
    """
    config = _config(tmp_path, **kwargs)
    create_app(config)
    return config


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs) -> TestClient:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    monkeypatch.setattr(shutil, "which", _fake_which)
    return TestClient(create_app(_config(tmp_path, **kwargs)))


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {
            str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }


def test_readyz_reports_full_check_matrix(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)

    response = client.get("/readyz")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["blocking_failures"] == []
    # No graph credentials (and no faster-whisper) here: degraded, never not ready.
    assert body["status"] == "degraded"
    assert set(body["degraded"]) == {"memory_graph", "stt_engine"}
    assert set(body["checks"]) == ROUTE_CHECKS
    for name, check in body["checks"].items():
        assert "ok" in check, name
        assert "blocking" in check, name
    assert body["checks"]["ffmpeg"]["ok"] is True
    assert body["checks"]["protocol"]["value"] == "native_ws"
    assert body["checks"]["voiceprint_registry"]["integrity"]["ok"] is True
    assert body["checks"]["voiceprint_registry"]["missing_tables"] == []
    assert body["voiceprint_db"].endswith("results.sqlite")


def test_readyz_reports_required_checks_as_blocking(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)

    report = build_readiness_report(_prepared_config(tmp_path))

    blocking = {name for name, check in report["checks"].items() if check["blocking"]}
    assert blocking == BLOCKING_CHECKS
    for name in EXPECTED_CHECKS - blocking:
        assert report["checks"][name]["blocking"] is False, name


def test_readyz_creates_missing_capture_dir(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)
    capture_dir = tmp_path / "captures"
    assert not capture_dir.exists()

    report = build_readiness_report(_prepared_config(tmp_path))

    assert report["ok"] is True
    assert capture_dir.is_dir()
    assert report["checks"]["capture_dir"]["created"] is True


def test_healthz_stays_local_when_artifacts_dir_is_gone(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    shutil.rmtree(tmp_path / "runs")

    assert client.get("/healthz").json() == {"ok": True, "service": "sophia-voice-agent"}
    response = client.get("/readyz")
    assert response.status_code == 503
    assert "artifacts_dir" in response.json()["blocking_failures"]


def test_readyz_fails_when_artifacts_dir_is_a_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)
    artifacts = tmp_path / "runs"
    artifacts.write_text("not a directory")

    report = build_readiness_report(_config(tmp_path))

    assert report["ok"] is False
    assert "artifacts_dir" in report["blocking_failures"]
    assert report["checks"]["artifacts_dir"]["reason"]


def test_readyz_fails_when_registry_db_is_missing(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    (tmp_path / "runs" / "results.sqlite").unlink()

    response = client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert "voiceprint_registry" in body["blocking_failures"]
    assert "missing" in body["checks"]["voiceprint_registry"]["reason"]


def test_readyz_fails_when_registry_db_is_corrupt(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    registry = tmp_path / "runs" / "results.sqlite"
    registry.write_bytes(b"this is not a sqlite database")

    response = client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert "voiceprint_registry" in body["blocking_failures"]
    assert body["checks"]["voiceprint_registry"]["ok"] is False


def test_readyz_fails_when_registry_schema_is_incomplete(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)
    artifacts = tmp_path / "runs"
    artifacts.mkdir(parents=True)
    with sqlite3.connect(artifacts / "results.sqlite") as conn:
        conn.execute("CREATE TABLE events (id INTEGER PRIMARY KEY)")

    report = build_readiness_report(_config(tmp_path))

    registry = report["checks"]["voiceprint_registry"]
    assert report["ok"] is False
    assert "voiceprint_registry" in report["blocking_failures"]
    assert set(registry["missing_tables"]) == REQUIRED_REGISTRY_TABLES - {"events"}
    assert "voiceprints" in registry["reason"]


def test_readyz_does_not_mutate_the_registry_database(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch)
    registry = tmp_path / "runs" / "results.sqlite"
    before = _tables(registry)

    for _ in range(3):
        assert client.get("/readyz").status_code == 200

    assert _tables(registry) == before
    assert "readiness_probe" not in before


def test_readyz_fails_on_invalid_protocol(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, server=ServerConfig(protocol="carrier_pigeon"))

    response = client.get("/readyz")

    assert response.status_code == 503
    assert "protocol" in response.json()["blocking_failures"]


def test_readyz_fails_on_invalid_model_config(tmp_path, monkeypatch) -> None:
    client = _client(tmp_path, monkeypatch, stt=STTConfig(model_size="totally-made-up"))

    response = client.get("/readyz")

    assert response.status_code == 503
    body = response.json()
    assert "model_config" in body["blocking_failures"]
    assert "totally-made-up" in body["checks"]["model_config"]["reason"]


def test_readyz_fails_without_ffmpeg_while_conversion_enabled(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    client = TestClient(create_app(_config(tmp_path)))

    response = client.get("/readyz")

    assert response.status_code == 503
    ffmpeg = response.json()["checks"]["ffmpeg"]
    assert "ffmpeg" in response.json()["blocking_failures"]
    assert ffmpeg["required"] is True
    assert "ffmpeg" in ffmpeg["reason"]


def test_readyz_tolerates_missing_ffmpeg_when_conversion_disabled(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    config = _config(tmp_path, runtime=RuntimeConfig(audio_conversion_enabled=False))
    client = TestClient(create_app(config))

    response = client.get("/readyz")

    assert response.status_code == 200
    ffmpeg = response.json()["checks"]["ffmpeg"]
    assert ffmpeg["ok"] is True
    assert ffmpeg["blocking"] is False
    assert ffmpeg["required"] is False


def test_audio_conversion_env_override(monkeypatch) -> None:
    from voice_agent.config import load_config

    monkeypatch.setenv("SOPHIA_AUDIO_CONVERSION_ENABLED", "false")
    assert load_config(None).runtime.audio_conversion_enabled is False
    monkeypatch.setenv("SOPHIA_AUDIO_CONVERSION_ENABLED", "1")
    assert load_config(None).runtime.audio_conversion_enabled is True


def test_unknown_providers_degrade_without_failing_readiness(tmp_path, monkeypatch) -> None:
    from voice_agent.config import LLMConfig, TTSConfig

    monkeypatch.setattr(shutil, "which", _fake_which)
    client = TestClient(
        create_app(
            _config(
                tmp_path,
                llm=LLMConfig(provider="telepathy", intent_provider="telepathy"),
                tts=TTSConfig(backend="smoke-signals"),
            )
        )
    )

    response = client.get("/readyz")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert "providers" in body["degraded"]
    assert body["checks"]["providers"]["blocking"] is False
    assert len(body["checks"]["providers"]["problems"]) == 3


def test_graph_without_credentials_degrades_readiness(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)
    client = _client(tmp_path, monkeypatch)

    response = client.get("/readyz")
    graph = response.json()["checks"]["memory_graph"]

    assert response.status_code == 200
    assert graph["ok"] is False
    assert graph["blocking"] is False
    assert graph["password_configured"] is False
    assert "Neo4j password not configured" in graph["reason"]
    assert "memory_graph" in response.json()["degraded"]

    status_graph = client.get("/status").json()["memory_graph"]
    assert status_graph["write_ready"] is False
    assert status_graph["blocking"] is False


def test_graph_write_failure_is_reported_but_never_blocks(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(shutil, "which", _fake_which)
    probe = Neo4jWriteProbe(timeout_seconds=0.5)
    config = _prepared_config(
        tmp_path,
        neo4j=Neo4jConfig(uri="bolt://127.0.0.1:1", user="neo4j", password="s3cr3t-graph-password"),
    )

    result = probe.probe_once(config)

    assert result["ok"] is False
    assert result["reason"]
    assert result["latency_ms"] < 5000
    assert probe.last_result is not None

    report = build_readiness_report(config, graph_probe=probe)
    graph = report["checks"]["memory_graph"]
    assert report["ok"] is True
    assert graph["ok"] is False
    assert graph["blocking"] is False
    assert graph["probed"] is True
    assert graph["checked_at_ms"] == result["checked_at_ms"]
    assert "memory_graph" in report["degraded"]


def test_graph_probe_is_skipped_without_password(tmp_path) -> None:
    probe = Neo4jWriteProbe()
    config = _config(tmp_path)

    assert probe.request_refresh(config) is False
    assert probe.last_attempt_ms is None

    result = probe.probe_once(config)

    assert result["ok"] is False
    assert "password not configured" in result["reason"]


class _StubProbe:
    """Probe double with no background thread, so assertions cannot race a live probe.

    ``graph_write_status`` calls ``request_refresh`` (which starts a daemon thread)
    before reading the snapshot, so a real ``Neo4jWriteProbe`` here would race:
    on a fast connection refusal the thread lands ``ok=False`` before the snapshot
    is read and ``write_ready`` flips, making the assertions flaky.
    """

    def __init__(self, **snapshot: object) -> None:
        self.refreshed: list[AppConfig] = []
        self._snapshot = {
            "write_ready": False,
            "write_reason": None,
            "probed": False,
            "checked_at_ms": None,
            "latency_ms": None,
            "age_ms": None,
            **snapshot,
        }

    def request_refresh(self, config: AppConfig) -> bool:
        self.refreshed.append(config)
        return False

    def snapshot(self, config: AppConfig) -> dict:
        return dict(self._snapshot)


def test_graph_write_status_does_not_leak_secrets(tmp_path) -> None:
    config = _config(
        tmp_path,
        neo4j=Neo4jConfig(
            uri="bolt://127.0.0.1:1", user="neo4j", password="s3cr3t-graph-password"
        ),
    )
    probe = _StubProbe()

    status = graph_write_status(config, probe)

    assert probe.refreshed == [config]
    assert status["password_configured"] is True
    assert "s3cr3t-graph-password" not in repr(status)
    assert set(["uri", "user", "database", "write_ready", "write_reason", "blocking"]) <= set(
        status
    )


def test_graph_write_status_reports_probed_failure(tmp_path) -> None:
    """A completed probe drives ``write_ready``, independent of the background thread."""
    config = _config(
        tmp_path,
        neo4j=Neo4jConfig(uri="bolt://127.0.0.1:1", user="neo4j", password="pw"),
    )
    probe = _StubProbe(write_ready=False, write_reason="connection refused", probed=True)

    status = graph_write_status(config, probe)

    assert status["write_ready"] is False
    assert status["write_reason"] == "connection refused"
    assert status["blocking"] is False


def test_owner_override_misconfiguration_degrades_without_failing(tmp_path, monkeypatch) -> None:
    from voice_agent.config import AuthConfig

    monkeypatch.setattr(shutil, "which", _fake_which)
    client = TestClient(
        create_app(
            _config(
                tmp_path, auth=AuthConfig(owner_override_enabled=True, owner_override_token=None)
            )
        )
    )

    response = client.get("/readyz")
    override = response.json()["checks"]["owner_override"]

    assert response.status_code == 200
    assert override["ok"] is False
    assert override["blocking"] is False
    assert "SOPHIA_OWNER_OVERRIDE_TOKEN" in override["reason"]
    assert "owner_override" in response.json()["degraded"]


def test_compose_healthcheck_gates_on_readyz() -> None:
    repo = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load(
        (repo / "voice-agent" / "docker-compose.yml").read_text(encoding="utf-8")
    )

    healthcheck = compose["services"]["sophia-voice"]["healthcheck"]
    probe = " ".join(healthcheck["test"])
    assert "/readyz" in probe
    assert "/healthz" not in probe
    assert healthcheck["start_period"]

    for worker in ("graph-outbox-worker", "voiceprint-reconcile-worker"):
        assert compose["services"][worker]["healthcheck"] == {"disable": True}


def test_dockerfile_healthcheck_gates_on_readyz() -> None:
    repo = Path(__file__).resolve().parents[2]
    dockerfile = (repo / "voice-agent" / "Dockerfile").read_text(encoding="utf-8")

    healthcheck = next(line for line in dockerfile.splitlines() if line.startswith("HEALTHCHECK"))
    probe = next(line for line in dockerfile.splitlines() if "/readyz" in line)
    assert "--start-period" in healthcheck
    assert "/readyz" in probe

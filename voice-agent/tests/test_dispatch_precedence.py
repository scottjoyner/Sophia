"""Hermetic coverage for the dispatch probe's config-precedence helpers.

``dispatch_live_probe._resolve_base_url`` and ``_resolve_secret`` decide which
AssistX target and webhook secret the live probe uses: an explicit CLI value
first, then environment variables, with the container placeholder base URL
treated as "not configured". They consume only a string plus ``os.environ`` and
the import-time library bindings; they open no socket, read no credential file,
and load no model. Tests below load the script directly and inject dummy values,
so the suite needs only pytest (plus already-required httpx for the import).

No earlier hermetic-coverage burst touched these helpers: readiness, metrics,
config env normalization, outbox/replay, diarization, protocols, auth tokens,
templates, relay CLI, heartbeat, HTTP errors, state projection, trusted session
keys, identifier quoting, sign headers, relay rows and session status all live
elsewhere. The existing dispatch bridge test exercises the HTTP path, not the
precedence decisions made before any request is sent.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_LIBRARY = "voice_agent.server.assistx_dispatch"


@pytest.fixture(scope="module")
def probe():
    """Load the standalone script module without installing the package."""
    spec = importlib.util.spec_from_file_location(
        "dispatch_live_probe", _SCRIPTS / "dispatch_live_probe.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _isolated_dispatch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove host config and fix the library's import-time bindings."""
    for name in (
        "ASSISTX_VOICE_WEBHOOK_BASE_URL",
        "ASSISTX_VOICE_WEBHOOK_SECRET",
        "VOICE_WEBHOOK_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        f"{_LIBRARY}.ASSISTX_VOICE_WEBHOOK_BASE_URL",
        "http://host.docker.internal:8000",
    )
    monkeypatch.setattr(
        f"{_LIBRARY}.ASSISTX_VOICE_WEBHOOK_BASE_URL_CONFIGURED", False
    )


def _configure_env_base(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """Mirror what the library binds at import when the env var is set."""
    monkeypatch.setenv("ASSISTX_VOICE_WEBHOOK_BASE_URL", url)
    monkeypatch.setattr(f"{_LIBRARY}.ASSISTX_VOICE_WEBHOOK_BASE_URL", url)
    monkeypatch.setattr(f"{_LIBRARY}.ASSISTX_VOICE_WEBHOOK_BASE_URL_CONFIGURED", True)


def test_resolve_base_url_without_config_reports_missing(probe) -> None:
    url, reason = probe._resolve_base_url(None)
    assert url is None
    assert "ASSISTX_VOICE_WEBHOOK_BASE_URL is not set" in reason


def test_resolve_base_url_treats_placeholder_as_unconfigured(
    monkeypatch: pytest.MonkeyPatch, probe
) -> None:
    _configure_env_base(monkeypatch, "http://host.docker.internal:8000")
    url, reason = probe._resolve_base_url(None)
    assert url is None
    assert "placeholder" in reason


def test_resolve_base_url_normalizes_env_configured_url(
    monkeypatch: pytest.MonkeyPatch, probe
) -> None:
    _configure_env_base(
        monkeypatch, "http://assistant.local:8000/api/voice/events/"
    )
    assert probe._resolve_base_url(None) == ("http://assistant.local:8000", "")


def test_resolve_base_url_explicit_arg_wins_when_unconfigured(probe) -> None:
    """A CLI override is used when the library only holds the default."""
    assert probe._resolve_base_url("http://cli.local:9000/") == (
        "http://cli.local:9000",
        "",
    )


def test_resolve_secret_without_config_fails_closed(probe) -> None:
    secret, reason = probe._resolve_secret(None)
    assert secret == ""
    assert "neither ASSISTX_VOICE_WEBHOOK_SECRET nor VOICE_WEBHOOK_SECRET" in reason


def test_resolve_secret_env_fallback_and_primary_precedence(
    monkeypatch: pytest.MonkeyPatch, probe
) -> None:
    monkeypatch.setenv("VOICE_WEBHOOK_SECRET", "dummy-fallback")
    assert probe._resolve_secret(None) == ("dummy-fallback", "")

    monkeypatch.setenv("ASSISTX_VOICE_WEBHOOK_SECRET", "dummy-primary")
    assert probe._resolve_secret(None) == ("dummy-primary", "")


def test_resolve_secret_explicit_arg_wins_and_empty_falls_back(
    monkeypatch: pytest.MonkeyPatch, probe
) -> None:
    monkeypatch.setenv("ASSISTX_VOICE_WEBHOOK_SECRET", "dummy-primary")
    assert probe._resolve_secret("dummy-cli") == ("dummy-cli", "")
    assert probe._resolve_secret("") == ("dummy-primary", "")

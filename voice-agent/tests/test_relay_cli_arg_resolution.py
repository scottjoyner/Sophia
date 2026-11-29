"""Hermetic coverage for the pure relay-agent argument/config resolution helpers.

``_arg_or_config`` and the small helpers built on it only read an argparse
Namespace, an in-memory config dict and (optionally) environment variables.
They are the pure parsing layer behind every CLI command, including heartbeat
lease-token validation and payload construction; they never open a config file,
a socket, a database or a model. Tests below inject ``config_data`` directly
and stub ``_post``, so the suite needs only pytest.

No earlier hermetic-coverage burst touched these helpers (readiness, metrics,
config env normalization, outbox, replay, diarization, protocols, relay auth
tokens and templates all live elsewhere).
"""

from __future__ import annotations

import argparse
from typing import Any

import pytest

from voice_agent import relay_agent


def _args(**overrides: Any) -> argparse.Namespace:
    """Build a Namespace with a config dict already loaded (no disk I/O)."""
    args = argparse.Namespace(
        config=None,
        config_data={},
        relay=None,
        device_id=None,
        session_id=None,
        device_token=None,
        admin_token=None,
        lease_token=None,
        seq=None,
        count=1,
        interval=0,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


@pytest.fixture(autouse=True)
def _clear_relay_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep token resolution hermetic regardless of the host environment."""
    for name in (
        "TOMMY_RELAY_DEVICE_TOKEN",
        "SOPHIA_RELAY_DEVICE_TOKEN",
        "TOMMY_RELAY_ADMIN_TOKEN",
        "SOPHIA_RELAY_ADMIN_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


def test_arg_or_config_prefers_explicit_arg_over_config() -> None:
    args = _args(relay="http://cli:1234", config_data={"relay_url": "http://cfg:9000"})
    assert relay_agent._arg_or_config(args, "relay", "relay_url") == "http://cli:1234"


@pytest.mark.parametrize("empty", [None, "", []])
def test_arg_or_config_treats_empty_values_as_missing(empty: Any) -> None:
    args = _args(config_data={"device_id": "cfg-device"}, device_id=empty)
    assert relay_agent._arg_or_config(args, "device_id") == "cfg-device"


def test_arg_or_config_falls_back_to_default() -> None:
    args = _args(config_data={})
    assert relay_agent._arg_or_config(args, "missing", default="fallback") == "fallback"
    assert relay_agent._arg_or_config(args, "missing") is None


def test_relay_url_default_config_and_cli_override() -> None:
    assert relay_agent._relay_url(_args()) == "http://127.0.0.1:8765"
    assert relay_agent._relay_url(_args(config_data={"relay_url": "http://cfg:9000"})) == "http://cfg:9000"
    args = _args(relay="http://cli:1234", config_data={"relay_url": "http://cfg:9000"})
    assert relay_agent._relay_url(args) == "http://cli:1234"


def test_device_id_requires_value_and_stringifies() -> None:
    with pytest.raises(relay_agent.RelayAgentError, match="Missing device id"):
        relay_agent._device_id(_args())
    assert relay_agent._device_id(_args(config_data={"device_id": "scope-a"})) == "scope-a"
    assert relay_agent._device_id(_args(device_id=7)) == "7"


def test_session_id_defaults_to_tommy() -> None:
    assert relay_agent._session_id(_args()) == "tommy"
    assert relay_agent._session_id(_args(config_data={"session_id": "beta"})) == "beta"
    assert relay_agent._session_id(_args(session_id="cli-session")) == "cli-session"


def test_device_token_precedence_cli_env_config(monkeypatch: pytest.MonkeyPatch) -> None:
    args = _args(config_data={"device_token": "cfg-device-token"})
    assert relay_agent._device_token(args) == "cfg-device-token"

    monkeypatch.setenv("SOPHIA_RELAY_DEVICE_TOKEN", "sophia-device-token")
    assert relay_agent._device_token(args) == "sophia-device-token"

    monkeypatch.setenv("TOMMY_RELAY_DEVICE_TOKEN", "tommy-device-token")
    assert relay_agent._device_token(args) == "tommy-device-token"

    args.device_token = "cli-device-token"
    assert relay_agent._device_token(args) == "cli-device-token"


def test_lease_token_uses_cli_then_config() -> None:
    args = _args(config_data={"lease_token": "cfg-lease"})
    assert relay_agent._lease_token(args) == "cfg-lease"
    args.lease_token = "cli-lease"
    assert relay_agent._lease_token(args) == "cli-lease"
    assert relay_agent._lease_token(_args()) is None


def test_admin_headers_precedence_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    args = _args(config_data={"admin_token": "cfg-admin"})
    assert relay_agent._admin_headers(args) == {"x-relay-admin-token": "cfg-admin"}

    monkeypatch.setenv("SOPHIA_RELAY_ADMIN_TOKEN", "sophia-admin")
    assert relay_agent._admin_headers(args) == {"x-relay-admin-token": "sophia-admin"}

    monkeypatch.setenv("TOMMY_RELAY_ADMIN_TOKEN", "tommy-admin")
    assert relay_agent._admin_headers(args) == {"x-relay-admin-token": "tommy-admin"}

    args.admin_token = "cli-admin"
    assert relay_agent._admin_headers(args) == {"x-relay-admin-token": "cli-admin"}

    monkeypatch.delenv("TOMMY_RELAY_ADMIN_TOKEN")
    monkeypatch.delenv("SOPHIA_RELAY_ADMIN_TOKEN")
    with pytest.raises(relay_agent.RelayAgentError, match="Missing relay admin token"):
        relay_agent._admin_headers(_args())


def test_heartbeat_rejects_missing_lease_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        relay_agent,
        "_post",
        lambda *a, **k: sent.append(a) or {},
    )
    args = _args(device_id="scope-a", config_data={"relay_url": "http://relay"})

    with pytest.raises(relay_agent.RelayAgentError, match="Missing lease token"):
        relay_agent.heartbeat(args)
    assert sent == []


def test_heartbeat_builds_payload_from_pure_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, Any], dict[str, str] | None]] = []

    def fake_post(
        base_url: str,
        path: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        calls.append((base_url, path, payload, headers))
        return {"ok": True, "active": True}

    monkeypatch.setattr(relay_agent, "_post", fake_post)
    args = _args(
        relay="http://cli-relay",
        device_id="scope-a",
        session_id="tommy",
        device_token="dt-issued",
        lease_token="lt-current",
        seq=7,
        config_data={"relay_url": "http://cfg-relay"},
    )

    assert relay_agent.heartbeat(args) == {"ok": True, "active": True}
    assert calls == [
        (
            "http://cli-relay",
            "/relay/devices/heartbeat",
            {
                "device_id": "scope-a",
                "device_token": "dt-issued",
                "session_id": "tommy",
                "lease_token": "lt-current",
                "seq": 7,
            },
            None,
        )
    ]

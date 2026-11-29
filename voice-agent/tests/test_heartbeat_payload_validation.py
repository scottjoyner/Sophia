"""Hermetic coverage for the pure relay heartbeat payload validator.

``validate_heartbeat_payload`` only reads a decoded JSON mapping and builds a
pydantic request model. It never touches the clock, the network, the store, the
environment or credentials, so these tests need only pytest. The helper is the
validation layer for the relay websocket ``authenticate``/``heartbeat`` frames,
which is distinct from the earlier relay CLI argument/auth-token, protocol
parsing, config, readiness, metrics, outbox, replay, diarization and templates
bursts.
"""

from __future__ import annotations

from typing import Any

import pytest

from voice_agent.server.relay.heartbeat_payload import (
    HeartbeatPayloadError,
    validate_heartbeat_payload,
)


def test_valid_payload_is_normalized_into_request_model() -> None:
    payload = {
        "device_id": "  phone-1  ",
        "device_token": "dt_1",
        "session_id": "tommy",
        "lease_token": "lt_1",
        "seq": 7,
        "ts_ms": 1234,
    }
    result = validate_heartbeat_payload(payload)
    assert result.device_id == "phone-1"
    assert result.device_token == "dt_1"
    assert result.session_id == "tommy"
    assert result.lease_token == "lt_1"
    assert result.seq == 7
    assert result.ts_ms == 1234


def test_optional_fields_default_to_none_without_injecting_a_timestamp() -> None:
    result = validate_heartbeat_payload({"device_id": "d1"})
    assert result.device_id == "d1"
    assert result.device_token is None
    assert result.session_id is None
    assert result.lease_token is None
    assert result.seq is None
    assert result.ts_ms is None


def test_empty_optional_strings_normalize_to_none() -> None:
    result = validate_heartbeat_payload(
        {"device_id": "d1", "device_token": "", "session_id": "", "lease_token": ""}
    )
    assert result.device_token is None
    assert result.session_id is None
    assert result.lease_token is None


def test_unknown_keys_are_ignored_and_input_mapping_is_not_mutated() -> None:
    payload: dict[str, Any] = {
        "device_id": "d1",
        "type": "heartbeat",
        "unexpected": {"nested": True},
        "seq": 2,
    }
    snapshot = dict(payload)
    result = validate_heartbeat_payload(payload)
    assert payload == snapshot
    assert result.device_id == "d1"
    assert result.seq == 2
    assert not hasattr(result, "unexpected")


@pytest.mark.parametrize("device_id", [None, "", "   ", 123, True, ["d1"]])
def test_missing_blank_or_non_string_device_id_is_rejected(device_id: Any) -> None:
    with pytest.raises(HeartbeatPayloadError, match="device_id"):
        validate_heartbeat_payload({"device_id": device_id})


@pytest.mark.parametrize("name", ["device_token", "session_id", "lease_token"])
@pytest.mark.parametrize("value", [123, True, [], {}])
def test_non_string_optional_fields_are_rejected(name: str, value: Any) -> None:
    with pytest.raises(HeartbeatPayloadError, match=name):
        validate_heartbeat_payload({"device_id": "d1", name: value})


@pytest.mark.parametrize("name", ["seq", "ts_ms"])
@pytest.mark.parametrize("value", [True, False, 1.5, "3", [1], -1])
def test_bad_optional_int_fields_are_rejected(name: str, value: Any) -> None:
    with pytest.raises(HeartbeatPayloadError, match=name):
        validate_heartbeat_payload({"device_id": "d1", name: value})


@pytest.mark.parametrize("name", ["seq", "ts_ms"])
def test_zero_is_a_valid_optional_int(name: str) -> None:
    result = validate_heartbeat_payload({"device_id": "d1", name: 0})
    assert getattr(result, name) == 0


@pytest.mark.parametrize("payload", [None, [], "d1", 42])
def test_non_mapping_payload_is_rejected(payload: Any) -> None:
    with pytest.raises(HeartbeatPayloadError, match="mapping"):
        validate_heartbeat_payload(payload)


def test_error_is_a_value_error_for_generic_callers() -> None:
    assert issubclass(HeartbeatPayloadError, ValueError)
    with pytest.raises(ValueError):
        validate_heartbeat_payload({})

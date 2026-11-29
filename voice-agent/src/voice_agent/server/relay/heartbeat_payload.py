"""Pure validation of raw relay heartbeat frames.

The relay websocket receives JSON frames from untrusted devices. This module
turns a decoded frame into a canonical :class:`DeviceHeartbeatRequest` without
reading the clock, the network, the store, the environment or any credentials.
It is the validation layer shared by the websocket ``authenticate`` and
``heartbeat`` branches in :mod:`voice_agent.server.relay.api`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .models import DeviceHeartbeatRequest


class HeartbeatPayloadError(ValueError):
    """Raised when a raw heartbeat frame cannot be validated."""


def _optional_string(payload: Mapping[str, Any], name: str) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise HeartbeatPayloadError(f"{name} must be a string or null")
    return value or None


def _optional_int(payload: Mapping[str, Any], name: str) -> int | None:
    value = payload.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise HeartbeatPayloadError(f"{name} must be an integer or null")
    if value < 0:
        raise HeartbeatPayloadError(f"{name} must be non-negative")
    return value


def validate_heartbeat_payload(payload: Mapping[str, Any]) -> DeviceHeartbeatRequest:
    """Validate and normalize a raw heartbeat frame.

    ``device_id`` is required and must be a non-empty string (surrounding
    whitespace is stripped). Tokens and ``session_id`` must be strings or null,
    with empty strings normalized to ``None``. ``seq`` and ``ts_ms`` must be
    non-negative integers or null; booleans are rejected. Unknown keys are
    ignored and the input mapping is never mutated. No timestamp is injected,
    so a frame that omits ``ts_ms`` keeps it as ``None``.
    """
    if not isinstance(payload, Mapping):
        raise HeartbeatPayloadError("heartbeat payload must be a mapping")

    raw = dict(payload)
    device_id = raw.get("device_id")
    if not isinstance(device_id, str) or not device_id.strip():
        raise HeartbeatPayloadError("device_id must be a non-empty string")
    raw["device_id"] = device_id.strip()

    for name in ("device_token", "session_id", "lease_token"):
        value = _optional_string(raw, name)
        if value is None:
            raw.pop(name, None)
        else:
            raw[name] = value

    for name in ("seq", "ts_ms"):
        value = _optional_int(raw, name)
        if value is None:
            raw.pop(name, None)
        else:
            raw[name] = value

    return DeviceHeartbeatRequest(**raw)

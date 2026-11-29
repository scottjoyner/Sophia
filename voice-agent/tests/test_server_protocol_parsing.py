"""Hermetic coverage for the pure server-side protocol parsing helpers.

The helpers under test (``build_protocol_adapter``, ``encode_message`` and the
``decode``/``encode`` methods of the two adapters) only reshape in-memory
dictionaries. No server, network, model, audio, or credentials are involved, so
the suite runs with just pytest installed.

``templates_loader.is_mobile_user_agent`` is also a pure string-classification
helper and is covered here for the same reason.
"""

from __future__ import annotations

import pytest

from voice_agent.server.protocols import (
    HermesOverlayAdapter,
    NativeWsAdapter,
    NormalizedMessage,
    ProtocolAdapter,
    build_protocol_adapter,
    encode_message,
)
from voice_agent.server.templates_loader import is_mobile_user_agent


def test_normalized_message_dataclass_defaults_and_values() -> None:
    msg = NormalizedMessage(msg_type="audio_chunk", payload={"n": 1})
    assert msg.msg_type == "audio_chunk"
    assert msg.payload == {"n": 1}

    empty = NormalizedMessage(msg_type="", payload={})
    assert empty.msg_type == ""
    assert empty.payload == {}


def test_native_adapter_decode_reads_type_and_payload() -> None:
    adapter = NativeWsAdapter()
    msg = adapter.decode({"type": "transcript", "payload": {"text": "hi"}})
    assert isinstance(msg, NormalizedMessage)
    assert msg.msg_type == "transcript"
    assert msg.payload == {"text": "hi"}


def test_native_adapter_decode_tolerates_missing_fields() -> None:
    msg = NativeWsAdapter().decode({})
    assert msg.msg_type == ""
    assert msg.payload == {}

    partial = NativeWsAdapter().decode({"type": "ping"})
    assert partial.msg_type == "ping"
    assert partial.payload == {}


def test_base_adapter_encode_wraps_type_and_payload() -> None:
    # The base adapter's encode is shared by native frames; it must not mutate
    # the payload passed in by the caller.
    payload = {"value": 7}
    encoded = ProtocolAdapter().encode("evt", payload)
    assert encoded == {"type": "evt", "payload": {"value": 7}}
    assert encoded["payload"] is payload


@pytest.mark.parametrize("name", ["native", "unknown", "", "hermes_v2"])
def test_build_protocol_adapter_falls_back_to_native(name: str) -> None:
    assert isinstance(build_protocol_adapter(name), NativeWsAdapter)


def test_build_protocol_adapter_selects_hermes_overlay() -> None:
    assert isinstance(build_protocol_adapter("hermes_overlay_v1"), HermesOverlayAdapter)


def test_hermes_overlay_decode_unwraps_frame() -> None:
    adapter = HermesOverlayAdapter()
    msg = adapter.decode(
        {
            "protocol": "hermes_overlay_v1",
            "frame": {"type": "audio_chunk", "payload": {"seq": 3}},
            "meta": {"transport": "ws"},
        }
    )
    assert msg.msg_type == "audio_chunk"
    assert msg.payload == {"seq": 3}


def test_hermes_overlay_decode_falls_back_for_foreign_protocol() -> None:
    msg = HermesOverlayAdapter().decode(
        {"protocol": "something_else", "type": "native_evt", "payload": {"a": 1}}
    )
    assert msg.msg_type == "native_evt"
    assert msg.payload == {"a": 1}


def test_hermes_overlay_decode_handles_missing_frame() -> None:
    msg = HermesOverlayAdapter().decode({"protocol": "hermes_overlay_v1"})
    assert msg.msg_type == ""
    assert msg.payload == {}


def test_hermes_overlay_encode_wraps_envelope() -> None:
    payload = {"text": "hello"}
    encoded = HermesOverlayAdapter().encode("transcript", payload)
    assert encoded["protocol"] == "hermes_overlay_v1"
    assert encoded["frame"] == {"type": "transcript", "payload": {"text": "hello"}}
    assert encoded["meta"] == {}


def test_encode_message_dispatches_on_protocol() -> None:
    native = encode_message("native", "evt", {"v": 1})
    assert native == {"type": "evt", "payload": {"v": 1}}

    overlay = encode_message("hermes_overlay_v1", "evt", {"v": 2})
    assert overlay["protocol"] == "hermes_overlay_v1"
    assert overlay["frame"] == {"type": "evt", "payload": {"v": 2}}


def test_encode_decode_roundtrip_native() -> None:
    encoded = encode_message("native", "final", {"text": "done"})
    decoded = build_protocol_adapter("native").decode(encoded)
    assert decoded.msg_type == "final"
    assert decoded.payload == {"text": "done"}


def test_encode_decode_roundtrip_hermes_overlay() -> None:
    protocol = "hermes_overlay_v1"
    encoded = encode_message(protocol, "final", {"text": "done"})
    decoded = build_protocol_adapter(protocol).decode(encoded)
    assert decoded.msg_type == "final"
    assert decoded.payload == {"text": "done"}


@pytest.mark.parametrize(
    "ua",
    [
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)",
        "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)",
        "Mozilla/5.0 (Linux; Android 14) AppleWebKit",
        "some Mobile browser",
        "Tablet device",
        "Opera Mini/1.0",
    ],
)
def test_is_mobile_user_agent_detects_mobile(ua: str) -> None:
    assert is_mobile_user_agent(ua) is True


@pytest.mark.parametrize(
    "ua",
    [
        None,
        "",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Mozilla/5.0 (X11; Linux x86_64) Gecko",
        "curl/8.0",
    ],
)
def test_is_mobile_user_agent_rejects_desktop_and_empty(ua: str | None) -> None:
    assert is_mobile_user_agent(ua) is False

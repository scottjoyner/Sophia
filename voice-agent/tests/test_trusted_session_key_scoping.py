"""Hermetic coverage for the pure trusted-session key scoping helper.

``TrustedSessionStore.make_key`` is a deterministic, side-effect-free helper:
it scopes a session key to a (user, session, device, fingerprint) tuple by
SHA-256 hashing a pipe-joined string with defaults for missing components.
It touches no database, network, model, clock or credential store -- unlike the
store's ``upsert``/``get``/``clear`` methods that call it.

No earlier hermetic-coverage burst touched this helper (readiness, metrics,
config, outbox, replay, diarization, protocols, auth, templates, relay CLI,
heartbeat, HTTP error mapping and state projection all live elsewhere).
"""

from __future__ import annotations

import hashlib
from typing import Any, cast

import pytest

from voice_agent.server.trusted_sessions import TrustedSessionStore


def _digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def test_make_key_is_a_pure_deterministic_sha256_of_pipe_joined_fields() -> None:
    expected = _digest("scott|mobile|iphone|fp")
    # Callable on the class itself: no instance state, no I/O, no clock.
    assert TrustedSessionStore.make_key("scott", "mobile", "iphone", "fp") == expected
    assert TrustedSessionStore.make_key("scott", "mobile", "iphone", "fp") == expected


def test_make_key_applies_documented_defaults_for_missing_components() -> None:
    assert TrustedSessionStore.make_key("", "") == _digest("default|mobile||")
    assert TrustedSessionStore.make_key("", "", "", "") == _digest("default|mobile||")
    # None values take the same fallback path used by callers.
    assert TrustedSessionStore.make_key(cast(str, None), cast(str, None)) == _digest("default|mobile||")


def test_device_and_fingerprint_default_to_empty_strings() -> None:
    assert TrustedSessionStore.make_key("scott", "mobile") == TrustedSessionStore.make_key("scott", "mobile", "", "")
    assert TrustedSessionStore.make_key("scott", "mobile") == _digest("scott|mobile||")


@pytest.mark.parametrize(
    ("index", "replacement"),
    [
        (0, "other-user"),
        (1, "other-session"),
        (2, "other-device"),
        (3, "other-fingerprint"),
    ],
)
def test_each_component_scopes_the_key(index: int, replacement: str) -> None:
    base = ["scott", "mobile", "iphone", "fp"]
    scoped = list(base)
    scoped[index] = replacement
    assert TrustedSessionStore.make_key(*cast(Any, scoped)) != TrustedSessionStore.make_key(*cast(Any, base))


def test_component_order_is_significant() -> None:
    assert TrustedSessionStore.make_key("a", "b", "c", "d") != TrustedSessionStore.make_key("b", "a", "c", "d")


def test_key_is_fixed_width_hex_and_input_is_unchanged() -> None:
    parts = ["scott", "mobile", "iphone", "fp"]
    before = list(parts)
    key = TrustedSessionStore.make_key(*cast(Any, parts))
    assert len(key) == 64
    assert set(key) <= set("0123456789abcdef")
    assert parts == before

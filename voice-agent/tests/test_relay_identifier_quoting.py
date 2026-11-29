"""Hermetic coverage for the pure relay schema identifier quoting helper.

``RelayStore._quote_identifier`` validates an identifier against an explicit
allow-list and quotes it for safe interpolation into SQLite DDL. It is a pure
static method: importing ``voice_agent.server.relay.store`` only defines the
class, and the helper opens no database, file, socket or model.

No earlier hermetic-coverage burst touched this helper (readiness, metrics,
config env normalization, outbox, replay, diarization, protocols, relay CLI
arg resolution, heartbeat payloads, LLM HTTP errors, relay state projection
and trusted-session key scoping all live elsewhere).
"""

from __future__ import annotations

import pytest

from voice_agent.server.relay.store import RelayStore

_ALLOWED = ("relay_devices", "relay_sessions", "device_id", "owner_id")


def test_quote_identifier_wraps_allowed_name_in_double_quotes() -> None:
    assert RelayStore._quote_identifier("device_id", _ALLOWED) == '"device_id"'
    assert RelayStore._quote_identifier("relay_devices", _ALLOWED) == '"relay_devices"'


def test_quote_identifier_rejects_name_outside_allowlist() -> None:
    with pytest.raises(ValueError, match="Unsupported relay schema identifier"):
        RelayStore._quote_identifier("device_id_collision", _ALLOWED)

    with pytest.raises(ValueError, match="Unsupported relay schema identifier"):
        RelayStore._quote_identifier("devices; DROP TABLE relay_devices", _ALLOWED)


def test_quote_identifier_uses_membership_not_string_shape() -> None:
    # A syntactically harmless identifier is still refused when not allow-listed.
    with pytest.raises(ValueError):
        RelayStore._quote_identifier("harmless", _ALLOWED)


def test_quote_identifier_escapes_embedded_double_quotes() -> None:
    exotic = 'we"ird'
    assert RelayStore._quote_identifier(exotic, [exotic]) == '"we""ird"'

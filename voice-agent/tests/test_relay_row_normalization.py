"""Hermetic coverage for the pure relay-store row normalizers.

``RelayStore._device_from_row`` and ``RelayStore._transcript_from_row`` are
``staticmethod``s that decode one stored JSON column, coerce one integer flag
to ``bool``, and return a fresh dictionary. They never touch the store's
connection, the clock, the network, the environment or any credential. The
``sqlite3.Row`` inputs below come from an in-memory database created and closed
inside the helper, so the suite only needs pytest and the standard library.

No earlier hermetic-coverage burst touched these helpers: readiness, metrics,
config env, outbox/replay, diarization, protocol parsing, auth tokens,
templates, relay CLI args, heartbeat payloads, HTTP error mapping, state
projection, trusted session keys, identifier quoting and request signing all
live elsewhere.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from voice_agent.server.relay.store import RelayStore

_device_from_row = RelayStore._device_from_row
_transcript_from_row = RelayStore._transcript_from_row


def _row(**values: object) -> sqlite3.Row:
    """Build a detached sqlite3.Row from literals; no file or connection lives on."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    columns = ", ".join(f'? AS "{name.replace(chr(34), chr(34) * 2)}"' for name in values)
    try:
        row = conn.execute(f"SELECT {columns}", tuple(values.values())).fetchone()
    finally:
        conn.close()
    assert row is not None
    return row


def test_device_row_decodes_capabilities_and_coerces_trusted() -> None:
    result = _device_from_row(
        _row(
            device_id="dev-1",
            capabilities_json='["telemetry","audio"]',
            trusted=1,
            status="active",
        )
    )
    assert result == {
        "device_id": "dev-1",
        "trusted": True,
        "status": "active",
        "capabilities": ["telemetry", "audio"],
    }
    assert "capabilities_json" not in result


@pytest.mark.parametrize("raw", [None, ""])
def test_device_row_missing_capabilities_default_to_empty_list(raw: str | None) -> None:
    result = _device_from_row(_row(device_id="dev-2", capabilities_json=raw, trusted=0))
    assert result["capabilities"] == []
    assert result["trusted"] is False


def test_device_row_rejects_malformed_capabilities_json() -> None:
    with pytest.raises(json.JSONDecodeError):
        _device_from_row(_row(device_id="dev-3", capabilities_json="not-json", trusted=0))


def test_device_row_does_not_mutate_the_row_and_keeps_unrelated_columns() -> None:
    row = _row(
        device_id="dev-4",
        capabilities_json="[]",
        trusted=1,
        owner_id="scott",
        last_seen_ms=42,
    )
    before = dict(row)
    result = _device_from_row(row)
    assert dict(row) == before
    assert result["owner_id"] == "scott"
    assert result["last_seen_ms"] == 42
    assert result is not before


def test_transcript_row_decodes_metadata_and_coerces_partial() -> None:
    result = _transcript_from_row(
        _row(
            id=7,
            metadata_json='{"source":"stt","score":0.9}',
            partial=1,
            text="hello",
        )
    )
    assert result == {
        "id": 7,
        "partial": True,
        "text": "hello",
        "metadata": {"source": "stt", "score": 0.9},
    }
    assert "metadata_json" not in result


@pytest.mark.parametrize("raw", [None, ""])
def test_transcript_row_missing_metadata_defaults_to_empty_dict(raw: str | None) -> None:
    result = _transcript_from_row(_row(id=8, metadata_json=raw, partial=0))
    assert result["metadata"] == {}
    assert result["partial"] is False


def test_transcript_row_rejects_malformed_metadata_json() -> None:
    with pytest.raises(json.JSONDecodeError):
        _transcript_from_row(_row(id=9, metadata_json="{broken", partial=0))


def test_transcript_row_does_not_mutate_the_row_and_keeps_unrelated_columns() -> None:
    row = _row(id=10, metadata_json="{}", partial=1, session_id="sess-1", seq=3)
    before = dict(row)
    result = _transcript_from_row(row)
    assert dict(row) == before
    assert result["session_id"] == "sess-1"
    assert result["seq"] == 3
    assert result is not before

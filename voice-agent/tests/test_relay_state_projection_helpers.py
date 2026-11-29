"""Hermetic coverage for the pure relay-broker state helpers.

``RelayBroker._close_missing_seq`` maintains the list of missing audio/transcript
sequence ranges when a gap is filled, and ``_public_device`` / ``_public_session``
/ ``_public_lease`` project internal state into client-safe dictionaries by
stripping secret fields. Every helper is a ``staticmethod`` that only reads its
arguments and returns a new value: no store, clock, network, environment or
credential is involved, and calling them on the class avoids constructing a
broker at all. These need only pytest.

No earlier hermetic-coverage burst touched these helpers. Readiness, metrics,
config env normalization, outbox/replay, diarization, protocol parsing, auth
tokens, templates, relay CLI args, heartbeat payloads and HTTP error mapping all
live elsewhere.
"""

from __future__ import annotations

import pytest

from voice_agent.server.relay.broker import RelayBroker

_close_missing_seq = RelayBroker._close_missing_seq
_public_device = RelayBroker._public_device
_public_session = RelayBroker._public_session
_public_lease = RelayBroker._public_lease


def test_close_missing_seq_outside_ranges_is_a_noop() -> None:
    ranges = [[1, 5]]
    assert _close_missing_seq(ranges, 0) == [[1, 5]]  # below the range
    assert _close_missing_seq(ranges, 6) == [[1, 5]]  # above the range
    assert _close_missing_seq([[1, 3], [5, 7]], 4) == [[1, 3], [5, 7]]  # in a gap
    assert _close_missing_seq([], 3) == []


def test_close_missing_seq_splits_a_range_when_seq_is_in_the_middle() -> None:
    assert _close_missing_seq([[1, 5]], 3) == [[1, 2], [4, 5]]
    assert _close_missing_seq([[10, 20]], 15) == [[10, 14], [16, 20]]


def test_close_missing_seq_trims_a_range_when_seq_is_an_endpoint() -> None:
    assert _close_missing_seq([[1, 5]], 1) == [[2, 5]]
    assert _close_missing_seq([[1, 5]], 5) == [[1, 4]]


def test_close_missing_seq_drops_a_singleton_range_and_handles_multiple_ranges() -> None:
    assert _close_missing_seq([[3, 3]], 3) == []
    assert _close_missing_seq([[1, 3], [5, 7]], 6) == [[1, 3], [5, 5], [7, 7]]
    assert _close_missing_seq([[1, 3], [5, 7]], 2) == [[1, 1], [3, 3], [5, 7]]


def test_close_missing_seq_does_not_mutate_its_input() -> None:
    ranges = [[1, 5], [8, 9]]
    snapshot = [[start, end] for start, end in ranges]
    result = _close_missing_seq(ranges, 3)
    assert ranges == snapshot
    assert result is not ranges
    assert all(row is not original for row in result for original in ranges)


def test_public_device_strips_token_hash_and_keeps_other_fields() -> None:
    device = {
        "device_id": "phone-1",
        "name": "Phone",
        "token_hash": "secret-hash",
        "trusted": True,
        "capabilities": ["mic"],
    }
    public = _public_device(device)
    assert public == {
        "device_id": "phone-1",
        "name": "Phone",
        "trusted": True,
        "capabilities": ["mic"],
    }
    assert "token_hash" not in public
    assert device["token_hash"] == "secret-hash"  # input unchanged


def test_public_session_strips_resume_token_hash() -> None:
    session = {
        "session_id": "tommy",
        "active_device_id": "phone-1",
        "resume_token_hash": "secret-hash",
        "state": "active",
    }
    public = _public_session(session)
    assert public == {
        "session_id": "tommy",
        "active_device_id": "phone-1",
        "state": "active",
    }
    assert "resume_token_hash" not in public
    assert session["resume_token_hash"] == "secret-hash"


def test_public_lease_returns_none_for_missing_lease() -> None:
    assert _public_lease(None) is None


def test_public_lease_strips_all_lease_tokens() -> None:
    lease = {
        "session_id": "tommy",
        "device_id": "phone-1",
        "lease_token": "lt_plain",
        "lease_token_hash": "lt_hashed",
        "lease_expires_at_ms": 1234,
    }
    public = _public_lease(lease)
    assert public == {
        "session_id": "tommy",
        "device_id": "phone-1",
        "lease_expires_at_ms": 1234,
    }
    assert "lease_token" not in public
    assert "lease_token_hash" not in public
    assert lease["lease_token"] == "lt_plain"  # input unchanged


@pytest.mark.parametrize(
    ("helper", "secret_key"),
    [
        (_public_device, "token_hash"),
        (_public_session, "resume_token_hash"),
    ],
)
def test_public_projections_are_total_for_empty_state(helper, secret_key: str) -> None:
    assert helper({}) == {}
    assert helper({secret_key: "x"}) == {}

"""Hermetic coverage for the pure relay session status mapping helper.

``map_session_status`` turns a lease mapping plus a caller-supplied ``now_ms``
into expiry / revocation / remaining-TTL facts. It reads no clock, store,
socket, environment or credential, so these tests need only pytest and plain
dicts. No earlier hermetic-coverage burst touched session status mapping:
readiness, metrics, config, outbox/replay, diarization, protocols, auth tokens,
templates, relay CLI args, heartbeat payloads, HTTP errors, state projection,
trusted session keys, identifier quoting, sign headers and row normalizers all
live elsewhere.
"""

from __future__ import annotations

import pytest

from voice_agent.server.relay.session_status import map_session_status


def test_active_lease_reports_remaining_ttl() -> None:
    lease = {"lease_expires_at_ms": 15_100, "revoked_at_ms": None}
    assert map_session_status(lease, 15_000) == {
        "revoked": False,
        "expired": False,
        "ttl_ms_remaining": 100,
    }


def test_deadline_at_now_counts_as_expired() -> None:
    lease = {"lease_expires_at_ms": 15_000, "revoked_at_ms": None}
    assert map_session_status(lease, 15_000) == {
        "revoked": False,
        "expired": True,
        "ttl_ms_remaining": 0,
    }


def test_expired_lease_ttl_is_clamped_to_zero() -> None:
    lease = {"lease_expires_at_ms": 10_000, "revoked_at_ms": None}
    assert map_session_status(lease, 25_000)["ttl_ms_remaining"] == 0
    assert map_session_status(lease, 25_000)["expired"] is True


def test_revoked_lease_never_reports_ttl_or_deadline_expiry() -> None:
    lease = {"lease_expires_at_ms": 1_000, "revoked_at_ms": 900}
    assert map_session_status(lease, 2_000) == {
        "revoked": True,
        "expired": False,
        "ttl_ms_remaining": None,
    }


def test_missing_or_empty_lease_is_inactive() -> None:
    expected = {"revoked": False, "expired": False, "ttl_ms_remaining": None}
    assert map_session_status(None, 1_000) == expected
    assert map_session_status({}, 1_000) == expected


def test_lease_without_deadline_is_not_active() -> None:
    assert map_session_status({"revoked_at_ms": None}, 1_000) == {
        "revoked": False,
        "expired": False,
        "ttl_ms_remaining": None,
    }


def test_string_deadline_is_coerced_and_input_is_not_mutated() -> None:
    lease = {"lease_expires_at_ms": "1234", "revoked_at_ms": None}
    result = map_session_status(lease, 1_000)
    assert result["ttl_ms_remaining"] == 234
    assert lease == {"lease_expires_at_ms": "1234", "revoked_at_ms": None}
    result["ttl_ms_remaining"] = -1
    assert lease["lease_expires_at_ms"] == "1234"


@pytest.mark.parametrize("now_ms", [0, -1, 999_999])
def test_explicit_clock_is_the_only_time_source(now_ms: int) -> None:
    lease = {"lease_expires_at_ms": 1_000, "revoked_at_ms": None}
    status = map_session_status(lease, now_ms)
    assert status["ttl_ms_remaining"] == max(0, 1_000 - now_ms)
    assert status["expired"] is (now_ms >= 1_000)

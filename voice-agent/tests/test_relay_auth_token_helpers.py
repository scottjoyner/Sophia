"""Hermetic coverage for the pure relay auth-token helpers.

``RelayBroker._hash_secret``, ``RelayBroker._secret_matches`` and
``RelayBroker._lease_matches`` only hash and compare strings with the standard
library. They are the token checks behind device registration, attach/resume
and heartbeat lease renewal, but they never touch the store, the clock, the
network or credentials. The broker used below is deliberately constructed
without a store and with an explicit enrollment token, so construction reads no
environment variables either: the suite runs with just pytest installed.

No earlier hermetic-coverage burst touched these helpers (readiness, metrics,
config env, outbox, replay CLI, diarization and protocols are all elsewhere).
"""

from __future__ import annotations

import hashlib

import pytest

from voice_agent.server.relay.broker import RelayBroker


@pytest.fixture
def broker() -> RelayBroker:
    # Passing a token short-circuits the env lookup; no store/clock/I/O is used
    # by the helpers under test.
    return RelayBroker(store=None, device_enrollment_token="test-enrollment-token")  # type: ignore[arg-type]


def test_hash_secret_is_sha256_hex_and_none_for_missing_values() -> None:
    assert RelayBroker._hash_secret("dt_secret") == hashlib.sha256(b"dt_secret").hexdigest()
    assert RelayBroker._hash_secret("") is None
    assert RelayBroker._hash_secret(None) is None


def test_hash_secret_is_deterministic_and_distinguishes_values() -> None:
    first = RelayBroker._hash_secret("dt_alpha")
    assert RelayBroker._hash_secret("dt_alpha") == first
    assert RelayBroker._hash_secret("dt_beta") != first
    assert len(first or "") == 64  # raw sha256 hex digest


def test_secret_matches_accepts_only_the_exact_value() -> None:
    digest = RelayBroker._hash_secret("correct-horse")
    assert RelayBroker._secret_matches("correct-horse", digest) is True
    assert RelayBroker._secret_matches("correct-horse!", digest) is False
    assert RelayBroker._secret_matches("wrong", digest) is False
    assert RelayBroker._secret_matches("correct", digest) is False


@pytest.mark.parametrize(
    ("value", "expected_hash"),
    [
        (None, "some-hash"),
        ("", "some-hash"),
        ("value", None),
        ("value", ""),
        (None, None),
        ("value", "deadbeef"),  # wrong-length digest must not raise
        ("value", "z" * 64),  # non-hex digest must not raise
    ],
)
def test_secret_matches_rejects_missing_and_malformed_inputs(
    value: str | None, expected_hash: str | None
) -> None:
    assert RelayBroker._secret_matches(value, expected_hash) is False


def test_lease_matches_supports_hashed_and_legacy_leases(broker: RelayBroker) -> None:
    hashed = {"lease_token_hash": RelayBroker._hash_secret("lt_abc")}
    assert broker._lease_matches(hashed, "lt_abc") is True
    assert broker._lease_matches(hashed, "lt_wrong") is False
    assert broker._lease_matches(hashed, "") is False

    legacy = {"lease_token": "lt_plain"}
    assert broker._lease_matches(legacy, "lt_plain") is True
    assert broker._lease_matches(legacy, "lt_other") is False


def test_lease_matches_prefers_hash_over_plaintext_when_both_present(
    broker: RelayBroker,
) -> None:
    lease = {
        "lease_token": "legacy-plaintext",
        "lease_token_hash": RelayBroker._hash_secret("hashed-secret"),
    }
    # A legacy plaintext field left on an upgraded lease must not grant access.
    assert broker._lease_matches(lease, "hashed-secret") is True
    assert broker._lease_matches(lease, "legacy-plaintext") is False


def test_lease_matches_does_not_mutate_the_lease(broker: RelayBroker) -> None:
    lease = {"lease_token_hash": RelayBroker._hash_secret("lt_1"), "device_id": "d1"}
    snapshot = dict(lease)
    broker._lease_matches(lease, "lt_1")
    broker._lease_matches(lease, "wrong")
    assert lease == snapshot

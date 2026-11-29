"""Hermetic coverage for the pure AssistX request-signing helper.

``sign_headers(token, body_bytes)`` only computes an HMAC-SHA256 over the
supplied body with the supplied token (or reads two basic-auth env vars). It
never opens a socket, reads a config file, or touches credentials. This burst
covers it directly; earlier hermetic-coverage bursts covered readiness, bench
metrics, config env, outbox/replay, diarization, protocol parsing, templates,
relay CLI, heartbeat, HTTP error mapping, state projection, trusted session
keys and identifier quoting -- but never the signature header itself.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from voice_agent.server.assistx_dispatch import sign_headers


@pytest.fixture(autouse=True)
def _no_basic_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the HMAC branch; no real credentials are ever involved."""
    monkeypatch.delenv("ASSISTX_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("ASSISTX_BASIC_AUTH_PASS", raising=False)


def test_sign_headers_emits_hmac_sha256_of_body() -> None:
    token = "local-test-token"
    body = b'{"event_type":"task_created"}'
    headers = sign_headers(token, body)

    expected = hmac.new(token.encode("utf-8"), body, hashlib.sha256).hexdigest()
    assert headers["Content-Type"] == "application/json"
    assert headers["X-Voice-Signature"] == f"sha256={expected}"
    assert "Authorization" not in headers


def test_sign_headers_is_deterministic_and_body_sensitive() -> None:
    first = sign_headers("tok", b"body-a")
    assert sign_headers("tok", b"body-a") == first
    assert sign_headers("tok", b"body-b")["X-Voice-Signature"] != first["X-Voice-Signature"]
    assert sign_headers("other", b"body-a")["X-Voice-Signature"] != first["X-Voice-Signature"]


def test_sign_headers_empty_body_and_token_do_not_raise() -> None:
    headers = sign_headers("", b"")
    expected = hmac.new(b"", b"", hashlib.sha256).hexdigest()
    assert headers["X-Voice-Signature"] == f"sha256={expected}"


def test_sign_headers_basic_auth_takes_precedence_over_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ASSISTX_BASIC_AUTH_USER", "local-user")
    monkeypatch.setenv("ASSISTX_BASIC_AUTH_PASS", "local-pass")
    headers = sign_headers("tok", b"body")

    expected = base64.b64encode(b"local-user:local-pass").decode()
    assert headers["Authorization"] == f"Basic {expected}"
    assert "X-Voice-Signature" not in headers
    assert headers["Content-Type"] == "application/json"


def test_sign_headers_partial_basic_auth_falls_back_to_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only one half of the basic-auth pair is set: must not emit a Basic header.
    monkeypatch.setenv("ASSISTX_BASIC_AUTH_USER", "local-user")
    monkeypatch.delenv("ASSISTX_BASIC_AUTH_PASS", raising=False)
    headers = sign_headers("tok", b"body")
    assert "Authorization" not in headers
    assert headers["X-Voice-Signature"].startswith("sha256=")

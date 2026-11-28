"""Server-side trusted voice sessions (reliability plan P0.1).

``TrustedSessionStore`` existed but nothing used it: no write from
``/auth/verify``, no ``/session/status``, no ``/session/clear``. So the browser
cache was the only record of "this device is trusted", and a stale cache could
not be corrected by the server. These tests pin the server as the source of
truth: verify writes, status answers, expiry rejects *and* deletes, a manual
re-verify refreshes, and forgetting clears both sides.

The second half of the file covers the readiness/behaviour disagreement found
in the same audit: ``/readyz`` reported ffmpeg as a non-blocking signal when
``runtime.audio_conversion_enabled`` is false, while ``/meeting/process`` shelled
out to ffmpeg anyway and failed with a bare "ffmpeg is not installed".
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_agent.config import AppConfig, AuthConfig, PathsConfig, RuntimeConfig
from voice_agent.server import app as app_module
from voice_agent.server.app import AUDIO_CONVERSION_DISABLED_DETAIL, create_app
from voice_agent.server.trusted_sessions import (
    DEFAULT_TTL_MS,
    STATUS_ACTIVE,
    STATUS_EXPIRED,
    STATUS_NOT_FOUND,
    TrustedSessionStore,
)
from voice_agent.util.audio import write_wav

DEVICE_ID = "iphone-15"
FINGERPRINT = "fp-abc123"


def _config(tmp_path: Path, **kwargs) -> AppConfig:
    return AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
            capture_dir=str(tmp_path / "captures"),
        ),
        **kwargs,
    )


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs) -> TestClient:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    return TestClient(create_app(_config(tmp_path, **kwargs)))


def _wav_bytes(path: Path, seconds: float = 2.0, sr: int = 16000) -> bytes:
    n = int(seconds * sr)
    samples = (0.4 * np.sin(2 * np.pi * 220.0 * np.arange(n) / sr)).astype(np.float32)
    write_wav(path, samples, sr)
    return path.read_bytes()


def _verify(client: TestClient, clip: bytes, **form):
    payload = {"user_id": "scott", "session_id": "mobile", **form}
    return client.post("/auth/verify", files={"audio": ("clip.wav", clip, "audio/wav")}, data=payload)


def _accepted(score: float = 0.93, **extra) -> dict:
    return {
        "user_id": "scott",
        "score": score,
        "accepted": True,
        "match_source": "active_head",
        "voiceprint_version_id": "vp-1",
        "challenge": None,
        **extra,
    }


def _rejected(**extra) -> dict:
    return {
        "user_id": "scott",
        "score": 0.11,
        "accepted": False,
        "match_source": "active_head",
        "fallback_reason": "voice_mismatch",
        "challenge": None,
        **extra,
    }


def _stub_verify(monkeypatch: pytest.MonkeyPatch, payload: dict) -> None:
    """Accept/reject at the seam so no embedding model is needed."""
    monkeypatch.setattr(app_module, "verify_audio_segment", lambda *a, **k: dict(payload))


def _session_store(client: TestClient) -> TrustedSessionStore:
    return client.app.state.trusted_sessions


def _staged_files(tmp_path: Path) -> list[str]:
    staging = tmp_path / "runs" / "tmp"
    return [str(p.relative_to(tmp_path)) for p in staging.rglob("*") if p.is_file()] if staging.exists() else []


def _wait_for_terminal(client: TestClient, task_id: str, *, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/meeting/status/{task_id}").json()
        if body["status"] in {"completed", "error", "interrupted"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} never reached a terminal state")


# --------------------------------------------------------------------------
# /auth/verify writes the trusted session
# --------------------------------------------------------------------------


def test_accepted_verify_writes_a_trusted_session(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        r = _verify(client, clip, device_id=DEVICE_ID, device_fingerprint=FINGERPRINT)
        assert r.status_code == 200, r.text
        session = r.json()["trusted_session"]
        assert session["trusted"] is True
        assert session["action"] == "created"
        assert session["device_id"] == DEVICE_ID
        assert session["ttl_ms"] == DEFAULT_TTL_MS
        assert session["expires_at_ms"] > session["expires_in_ms"] > 0

        status = client.get(
            "/session/status",
            params={"user_id": "scott", "session_id": "mobile", "device_id": DEVICE_ID, "device_fingerprint": FINGERPRINT},
        ).json()
        assert status["ok"] is True and status["trusted"] is True
        assert status["reason"] == STATUS_ACTIVE
        assert status["session"]["score"] == 0.93
        assert status["session"]["match_source"] == "active_head"
        assert status["session"]["voiceprint_version_id"] == "vp-1"
        assert status["session"]["last_seen_ms"] >= status["session"]["created_at_ms"]
        assert status["expires_in_ms"] > 0


def test_verify_row_lands_in_the_artifacts_database(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)

    db_path = tmp_path / "runs" / "trusted_sessions.sqlite"
    assert db_path.exists()
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT user_id, session_id, device_id, score, accepted, match_source,"
            " voiceprint_version_id, created_at_ms, expires_at_ms, last_seen_ms"
            " FROM trusted_voice_sessions"
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert (row["user_id"], row["session_id"], row["device_id"]) == ("scott", "mobile", DEVICE_ID)
    assert row["score"] == 0.93 and row["accepted"] == 1
    assert row["match_source"] == "active_head" and row["voiceprint_version_id"] == "vp-1"
    assert row["expires_at_ms"] > row["created_at_ms"] > 0
    assert row["last_seen_ms"] >= row["created_at_ms"]


def test_rejected_verify_trusts_nothing_and_clears_a_prior_session(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        assert _verify(client, clip, device_id=DEVICE_ID).json()["trusted_session"]["trusted"] is True

        _stub_verify(monkeypatch, _rejected())
        body = _verify(client, clip, device_id=DEVICE_ID).json()
        assert body["accepted"] is False
        assert body["trusted_session"] == {
            "trusted": False,
            "action": "cleared",
            "expires_at_ms": 0,
            "expires_in_ms": 0,
            "ttl_ms": DEFAULT_TTL_MS,
            "device_id": DEVICE_ID,
            "user_id": "scott",
            "session_id": "mobile",
        }
        assert _session_store(client).count() == 0
        assert client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()["trusted"] is False


def test_a_verify_failure_still_answers_normally(tmp_path, monkeypatch) -> None:
    """Trusted sessions are never a precondition for the verify result."""
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        def broken(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(_session_store(client), "upsert_with_status", broken)
        r = _verify(client, clip, device_id=DEVICE_ID)
    assert r.status_code == 200
    assert r.json()["accepted"] is True
    assert r.json()["trusted_session"]["action"] == "error"
    assert "database is locked" in r.json()["trusted_session"]["error"]


def test_verify_without_a_client_device_id_still_keys_a_queryable_session(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted(device_id="pixel-8"))
    with _client(tmp_path, monkeypatch) as client:
        r = _verify(client, clip)
        assert r.json()["trusted_session"]["device_id"] == "pixel-8"
        status = client.get("/session/status", params={"user_id": "scott", "session_id": "mobile"}).json()
    assert status["trusted"] is True
    assert status["session"]["device_id"] == "pixel-8"


# --------------------------------------------------------------------------
# /session/status is the source of truth
# --------------------------------------------------------------------------


def test_status_is_untrusted_for_an_unknown_identity(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        body = client.get("/session/status").json()
    assert body["ok"] is True
    assert body["trusted"] is False
    assert body["reason"] == STATUS_NOT_FOUND
    assert body["session"] is None
    assert body["expires_in_ms"] == 0
    assert body["source"] == "server"
    assert body["ttl_ms"] == DEFAULT_TTL_MS


def test_status_is_never_cached(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        r = client.get("/session/status")
    assert r.headers["cache-control"] == "no-store"


def test_expired_session_is_rejected_and_removed(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)
        store = _session_store(client)
        assert store.count() == 1
        # A session that expired while the server was away.
        store.upsert(user_id="scott", session_id="mobile", device_id=DEVICE_ID, score=0.9, accepted=True, ttl_ms=-1)

        body = client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()
        assert body["trusted"] is False
        assert body["reason"] == STATUS_EXPIRED
        assert body["pruned"] == 1
        assert store.count() == 0

        # The stale browser cache can now be corrected: a second ask agrees.
        again = client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()
        assert again["reason"] == STATUS_NOT_FOUND


def test_status_is_scoped_to_the_device_that_verified(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID, device_fingerprint=FINGERPRINT)
        other_device = client.get(
            "/session/status",
            params={"user_id": "scott", "device_id": "somebody-elses-phone"},
        ).json()
        exact = client.get(
            "/session/status",
            params={"user_id": "scott", "device_id": DEVICE_ID, "device_fingerprint": FINGERPRINT},
        ).json()
    assert other_device["trusted"] is False
    assert exact["trusted"] is True


def test_status_touches_last_seen_without_extending_the_session(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)
        first = client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()["session"]
        time.sleep(0.01)
        second = client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()["session"]

    assert second["last_seen_ms"] > first["last_seen_ms"]
    # Reading trust must not be a way to keep it alive.
    assert second["expires_at_ms"] == first["expires_at_ms"]
    assert second["created_at_ms"] == first["created_at_ms"]


def test_status_survives_a_restart(tmp_path, monkeypatch) -> None:
    """Server-side state is durable: a new process still trusts the device."""
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)

    with _client(tmp_path, monkeypatch) as restarted:
        body = restarted.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()
    assert body["trusted"] is True


def test_startup_prunes_sessions_that_expired_while_the_process_was_down(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)
        _session_store(client).upsert(
            user_id="scott", session_id="mobile", device_id="gone", score=0.9, accepted=True, ttl_ms=-1
        )
        assert _session_store(client).count() == 2

    with _client(tmp_path, monkeypatch) as restarted:
        assert _session_store(restarted).count() == 1
        assert restarted.app.state.trusted_sessions_pruned == 1
        assert restarted.get("/session/status", params={"user_id": "scott", "device_id": "gone"}).json()["trusted"] is False


def test_disabled_trusted_sessions_are_never_written_or_trusted(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch, auth=AuthConfig(trusted_session_enabled=False)) as client:
        body = _verify(client, clip, device_id=DEVICE_ID).json()
        assert body["trusted_session"]["trusted"] is False
        assert _session_store(client).count() == 0
        status = client.get("/session/status", params={"user_id": "scott"}).json()
        assert status["trusted"] is False and status["reason"] == "disabled"
        cleared = client.post("/session/clear", json={"user_id": "scott", "device_id": DEVICE_ID}).json()
        assert cleared["cleared"] is False and cleared["scope"] == "disabled"


def test_configured_ttl_bounds_the_session(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch, auth=AuthConfig(trusted_session_ttl_minutes=0.0)) as client:
        body = _verify(client, clip, device_id=DEVICE_ID).json()["trusted_session"]
        assert body["ttl_ms"] == 0
        assert body["expires_in_ms"] == 0
        # A zero-TTL session is not trusted for one millisecond.
        assert client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()["trusted"] is False


def test_status_is_reported_in_the_service_status_payload(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)
        data = client.get("/status").json()
    assert data["trusted_session_db"].endswith("trusted_sessions.sqlite")
    assert data["trusted_sessions"]["enabled"] is True
    assert data["trusted_sessions"]["active"] == 1
    assert data["trusted_sessions"]["total"] == 1
    assert data["trusted_sessions"]["ttl_ms"] == DEFAULT_TTL_MS


# --------------------------------------------------------------------------
# Expiry and refresh semantics (store level)
# --------------------------------------------------------------------------


def test_manual_reverify_refreshes_the_same_row(tmp_path, monkeypatch) -> None:
    """A second accepted verify pushes the expiry out; it does not add a row."""
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted(score=0.80))
    with _client(tmp_path, monkeypatch) as client:
        first = _verify(client, clip, device_id=DEVICE_ID).json()["trusted_session"]
        time.sleep(0.02)
        _stub_verify(monkeypatch, _accepted(score=0.99))
        second = _verify(client, clip, device_id=DEVICE_ID).json()["trusted_session"]

        assert second["action"] == "refreshed"
        assert second["expires_at_ms"] > first["expires_at_ms"]
        store = _session_store(client)
        assert store.count() == 1
        row = store.status(user_id="scott", session_id="mobile", device_id=DEVICE_ID).session
        assert row.score == 0.99
        assert row.created_at_ms < row.last_seen_ms


def test_refresh_keeps_the_original_creation_time(tmp_path, monkeypatch) -> None:
    store = TrustedSessionStore(tmp_path / "sessions.sqlite", ttl_ms=60_000)
    clock = {"now": 1_000_000}
    monkeypatch.setattr(TrustedSessionStore, "now_ms", staticmethod(lambda: clock["now"]))

    first = store.upsert(user_id="scott", session_id="mobile", score=0.9, accepted=True)
    clock["now"] += 5_000
    second = store.upsert(user_id="scott", session_id="mobile", score=0.95, accepted=True)

    assert second.created_at_ms == first.created_at_ms
    assert second.expires_at_ms == first.expires_at_ms + 5_000
    assert second.score == 0.95
    assert store.count() == 1


def test_status_reports_why_a_session_is_not_trusted(tmp_path) -> None:
    store = TrustedSessionStore(tmp_path / "sessions.sqlite", ttl_ms=60_000)
    assert store.status(user_id="scott", session_id="mobile").reason == STATUS_NOT_FOUND

    store.upsert(user_id="scott", session_id="mobile", score=0.9, accepted=False)
    rejected = store.status(user_id="scott", session_id="mobile")
    assert rejected.reason == "rejected" and rejected.trusted is False
    # A row that was never trusted is dropped on sight, not left to rot.
    assert store.count() == 0


def test_any_device_lookup_finds_the_newest_valid_session(tmp_path) -> None:
    store = TrustedSessionStore(tmp_path / "sessions.sqlite", ttl_ms=60_000)
    store.upsert(user_id="scott", session_id="mobile", device_id="old-phone", score=0.8, accepted=True, ttl_ms=30_000)
    store.upsert(user_id="scott", session_id="mobile", device_id="new-phone", score=0.9, accepted=True, ttl_ms=90_000)

    newest = store.status(user_id="scott", session_id="mobile", any_device=True)
    assert newest.trusted is True and newest.session.device_id == "new-phone"
    # Exact lookups stay exact: the other phone is not the one being asked about.
    assert store.status(user_id="scott", session_id="mobile", device_id="old-phone").session.device_id == "old-phone"
    assert store.status(user_id="alice", session_id="mobile", any_device=True).reason == STATUS_NOT_FOUND


def test_clear_session_and_clear_user_are_scoped(tmp_path) -> None:
    store = TrustedSessionStore(tmp_path / "sessions.sqlite", ttl_ms=60_000)
    store.upsert(user_id="scott", session_id="mobile", device_id="a", score=0.9, accepted=True)
    store.upsert(user_id="scott", session_id="mobile", device_id="b", score=0.9, accepted=True)
    store.upsert(user_id="scott", session_id="desktop", device_id="c", score=0.9, accepted=True)
    store.upsert(user_id="alice", session_id="mobile", device_id="d", score=0.9, accepted=True)

    assert store.clear_session(user_id="scott", session_id="mobile") == 2
    assert store.count() == 2
    assert store.clear_user(user_id="scott") == 1
    assert store.count() == 1
    assert store.get(user_id="alice", session_id="mobile", device_id="d") is not None


def test_store_normalises_and_bounds_identity_fields(tmp_path) -> None:
    store = TrustedSessionStore(tmp_path / "sessions.sqlite", ttl_ms=60_000)
    store.upsert(user_id="  scott ", session_id=" mobile", device_id=" phone ", score=0.9, accepted=True)
    row = store.get(user_id="scott", session_id="mobile", device_id="phone")
    assert row is not None and row.device_id == "phone"

    # An unbounded identity field cannot produce an unbounded row.
    store.upsert(user_id="s" * 5_000, session_id="m", device_id="d", score=0.1, accepted=True)
    row = store.get(user_id="s" * 5_000, session_id="m", device_id="d")
    assert row is not None and len(row.user_id) <= 256


def test_store_summary_counts_only_live_sessions(tmp_path) -> None:
    store = TrustedSessionStore(tmp_path / "sessions.sqlite", ttl_ms=60_000)
    store.upsert(user_id="scott", session_id="mobile", score=0.9, accepted=True)
    store.upsert(user_id="scott", session_id="desktop", score=0.9, accepted=True, ttl_ms=-1)
    summary = store.summary()
    assert summary["total"] == 2
    assert summary["active"] == 1
    assert summary["latest_expiry_ms"] > summary["server_time_ms"]
    assert summary["db_path"].endswith("sessions.sqlite")


# --------------------------------------------------------------------------
# /session/clear — "Forget trusted session"
# --------------------------------------------------------------------------


def test_clear_removes_the_server_session_for_that_device(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID, device_fingerprint=FINGERPRINT)
        assert client.get(
            "/session/status", params={"user_id": "scott", "device_id": DEVICE_ID, "device_fingerprint": FINGERPRINT}
        ).json()["trusted"] is True

        r = client.post(
            "/session/clear",
            json={
                "user_id": "scott",
                "session_id": "mobile",
                "device_id": DEVICE_ID,
                "device_fingerprint": FINGERPRINT,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["cleared"] is True and body["cleared_count"] == 1
        assert body["scope"] == "device"
        assert client.get(
            "/session/status", params={"user_id": "scott", "device_id": DEVICE_ID, "device_fingerprint": FINGERPRINT}
        ).json()["trusted"] is False
        # Idempotent: forgetting twice is not an error.
        again = client.post("/session/clear", json={"user_id": "scott", "device_id": DEVICE_ID}).json()
        assert again["cleared"] is False and again["cleared_count"] == 0


def test_clear_without_a_device_clears_every_device_of_the_session(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        for device in ("phone-a", "phone-b"):
            _verify(client, clip, device_id=device)
        body = client.post("/session/clear", json={"user_id": "scott", "session_id": "mobile"}).json()
        assert body["cleared_count"] == 2 and body["scope"] == "session"
        assert _session_store(client).count() == 0


def test_clear_all_wipes_the_user_but_not_others(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, user_id="scott", device_id="phone-a")
        _verify(client, clip, user_id="alice", device_id="phone-b")
        body = client.post("/session/clear", json={"user_id": "scott", "all": "true"}).json()
        assert body["cleared_count"] == 1 and body["scope"] == "user"
        assert client.get("/session/status", params={"user_id": "alice", "device_id": "phone-b"}).json()["trusted"] is True


def test_clear_accepts_form_and_query_callers(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)
        form = client.post("/session/clear", data={"user_id": "scott", "device_id": DEVICE_ID})
        assert form.status_code == 200 and form.json()["cleared"] is True

        _verify(client, clip, device_id=DEVICE_ID)
        query = client.post(f"/session/clear?user_id=scott&device_id={DEVICE_ID}")
        assert query.status_code == 200 and query.json()["cleared"] is True
        assert _session_store(client).count() == 0


def test_forget_then_verify_restores_trust(tmp_path, monkeypatch) -> None:
    """Forget is not a one-way door: the next accepted verify re-trusts."""
    clip = _wav_bytes(tmp_path / "clip.wav")
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch) as client:
        _verify(client, clip, device_id=DEVICE_ID)
        client.post("/session/clear", json={"user_id": "scott", "device_id": DEVICE_ID})
        body = _verify(client, clip, device_id=DEVICE_ID).json()["trusted_session"]
        assert body["trusted"] is True and body["action"] == "created"
        assert client.get("/session/status", params={"user_id": "scott", "device_id": DEVICE_ID}).json()["trusted"] is True


def test_clear_is_rate_limited(tmp_path, monkeypatch) -> None:
    """The endpoint already had a limiter rule; it must actually apply."""
    from voice_agent.server.rate_limits import (
        InMemoryRateLimiter,
        RateLimitRule,
        install_rate_limiter,
    )

    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    app = create_app(_config(tmp_path))
    install_rate_limiter(app, InMemoryRateLimiter([RateLimitRule("/session/clear", 2, 60)]))
    with TestClient(app) as client:
        assert client.post("/session/clear", json={}).status_code == 200
        assert client.post("/session/clear", json={}).status_code == 200
        refused = client.post("/session/clear", json={})
    assert refused.status_code == 429
    assert refused.json()["detail"] == "Too many requests for /session/clear; retry later."


# --------------------------------------------------------------------------
# ffmpeg: readiness and behaviour must agree
# --------------------------------------------------------------------------


def test_meeting_upload_refuses_conversion_when_it_is_disabled(tmp_path, monkeypatch) -> None:
    """The reported defect: a 200-then-failed task, or a raw tool error.

    With conversion disabled the route must refuse a container upload outright,
    before staging anything or creating a task row.
    """
    with _client(tmp_path, monkeypatch, runtime=RuntimeConfig(audio_conversion_enabled=False)) as client:
        r = client.post(
            "/meeting/process",
            files={"audio": ("standup.webm", b"RIFF" + b"\x00" * 512, "audio/webm")},
        )
        assert r.status_code == 503, r.text
        detail = r.json()["detail"]
        assert detail == AUDIO_CONVERSION_DISABLED_DETAIL
        assert "SOPHIA_AUDIO_CONVERSION_ENABLED" in detail
        assert client.get("/meeting/tasks").json()["counts"]["total"] == 0
        assert _staged_files(tmp_path) == []


def test_meeting_upload_keeps_policy_rejections_ahead_of_the_config_gate(tmp_path, monkeypatch) -> None:
    """A 415/413/400 is about the file; the conversion gate is about the server."""
    from voice_agent.server.upload_limits import MEETING_AUDIO_POLICY

    with _client(tmp_path, monkeypatch, runtime=RuntimeConfig(audio_conversion_enabled=False)) as client:
        unsupported = client.post(
            "/meeting/process",
            files={"audio": ("standup.exe", b"not audio", "application/octet-stream")},
        )
        assert unsupported.status_code == 415, unsupported.text
        assert "Unsupported" in unsupported.json()["detail"]

        empty = client.post("/meeting/process", files={"audio": ("standup.webm", b"", "audio/webm")})
        assert empty.status_code == 400, empty.text

        monkeypatch.setattr(app_module, "MEETING_AUDIO_POLICY", MEETING_AUDIO_POLICY.with_max_bytes(8))
        oversized = client.post(
            "/meeting/process",
            files={"audio": ("standup.webm", b"RIFF" + b"\x00" * 64, "audio/webm")},
        )
        assert oversized.status_code == 413, oversized.text
    assert _staged_files(tmp_path) == []


def test_meeting_upload_accepts_wav_when_conversion_is_disabled(tmp_path, monkeypatch) -> None:
    clip = _wav_bytes(tmp_path / "meeting.wav", seconds=3.0)
    with _client(tmp_path, monkeypatch, runtime=RuntimeConfig(audio_conversion_enabled=False)) as client:
        r = client.post(
            "/meeting/process",
            files={"audio": ("meeting.wav", clip, "audio/wav")},
            data={"summarize": "false"},
        )
        assert r.status_code == 200, r.text
        task_id = r.json()["task_id"]

        def no_ffmpeg(*args, **kwargs):  # pragma: no cover - must never run
            raise AssertionError("conversion is disabled; ffmpeg must not be shelled out to")

        monkeypatch.setattr(app_module, "_convert_audio_to_wav", no_ffmpeg)
        monkeypatch.setattr(app_module, "diarize", lambda *a, **k: [])
        status = _wait_for_terminal(client, task_id)

    assert status["status"] == "completed", status
    assert _staged_files(tmp_path) == []


def test_meeting_worker_refuses_a_container_it_was_queued_for_before_the_config_changed(
    tmp_path, monkeypatch
) -> None:
    clip = _wav_bytes(tmp_path / "clip.wav")
    with _client(tmp_path, monkeypatch) as client:
        task_id = "queued-while-enabled"
        staged = tmp_path / "runs" / "tmp" / "late.webm"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(clip)
        client.app.state.meeting_tasks.create(task_id, input_path=str(staged))
        config = client.app.state.config
        config.runtime.audio_conversion_enabled = False

        import asyncio as _asyncio

        _asyncio.run(
            app_module._process_meeting_background(
                config,
                app_module.EventBus(),
                client.app.state.meeting_tasks,
                client.app.state.manager,
                None,
                task_id,
                staged,
                False,
                None,
            )
        )
        status = client.get(f"/meeting/status/{task_id}").json()

    assert status["status"] == "error"
    assert AUDIO_CONVERSION_DISABLED_DETAIL in status["error"]
    assert not staged.exists()


def test_readiness_and_routes_agree_about_conversion(tmp_path, monkeypatch) -> None:
    """The signal readiness gives must match what the routes do."""
    import shutil as _shutil

    monkeypatch.setattr(_shutil, "which", lambda name: None)  # no ffmpeg on this host

    with _client(tmp_path, monkeypatch, runtime=RuntimeConfig(audio_conversion_enabled=False)) as client:
        report = client.get("/readyz").json()
        assert report["ok"] is True
        ffmpeg_check = report["checks"]["ffmpeg"]
        assert ffmpeg_check["blocking"] is False and ffmpeg_check["ok"] is True
        assert ffmpeg_check["required"] is False

        refused = client.post(
            "/meeting/process",
            files={"audio": ("standup.m4a", b"RIFF" + b"\x00" * 64, "audio/mp4")},
        )
        assert refused.status_code == 503

        # ...and when conversion is enabled, missing ffmpeg IS blocking.
    with _client(tmp_path, monkeypatch) as client:
        report = client.get("/readyz").json()
        assert report["checks"]["ffmpeg"]["blocking"] is True
        assert report["checks"]["ffmpeg"]["ok"] is False
        assert report["ok"] is False and "ffmpeg" in report["blocking_failures"]


def test_verify_upload_refuses_conversion_when_it_is_disabled(tmp_path, monkeypatch) -> None:
    _stub_verify(monkeypatch, _accepted())
    with _client(tmp_path, monkeypatch, runtime=RuntimeConfig(audio_conversion_enabled=False)) as client:
        refused = client.post(
            "/auth/verify",
            files={"audio": ("clip.webm", b"RIFF" + b"\x00" * 512, "audio/webm")},
            data={"user_id": "scott"},
        )
        assert refused.status_code == 503, refused.text
        assert refused.json()["detail"] == AUDIO_CONVERSION_DISABLED_DETAIL
        # Nothing was written, and nothing is trusted.
        assert client.get("/session/status", params={"user_id": "scott"}).json()["trusted"] is False


def test_capture_still_stores_a_container_upload_when_conversion_is_disabled(tmp_path, monkeypatch) -> None:
    """Capture is best-effort: the clip is kept, only transcription is skipped."""
    with _client(tmp_path, monkeypatch, runtime=RuntimeConfig(audio_conversion_enabled=False)) as client:
        r = client.post(
            "/capture",
            files={"audio": ("note.webm", b"RIFF" + b"\x00" * 512, "audio/webm")},
            data={"user_id": "scott", "transcript": ""},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body.get("transcript") in (None, "")
        assert (tmp_path / "captures").exists()
        assert any((tmp_path / "captures").iterdir())

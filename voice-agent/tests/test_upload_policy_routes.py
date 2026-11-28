"""Upload policy coverage for every route that accepts a file (§5 / P0.3).

`upload_limits.UploadPolicy` existed but nothing in `server/app.py` imported it,
so all six file routes were reading their payload straight into memory with no
size cap, no extension check and no content-type check. These tests walk the
full list of file-accepting routes and pin the shared policy to each one.
"""

from __future__ import annotations

import base64
import inspect
import json
import subprocess
import typing
from pathlib import Path

import numpy as np
import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.websockets import WebSocketDisconnect

from voice_agent.config import AppConfig, PathsConfig
from voice_agent.server import app as app_module
from voice_agent.server.app import create_app
from voice_agent.server.upload_limits import (
    CAPTURE_AUDIO_POLICY,
    LIVE_DIARIZE_MAX_BYTES,
    MEETING_AUDIO_POLICY,
    UPLOAD_ENVELOPE_SLACK_BYTES,
    UPLOAD_ROUTE_POLICIES,
    VERIFY_AUDIO_POLICY,
    VOICEPRINT_AUDIO_POLICY,
    AudioConversionError,
    UploadPolicy,
    audio_duration_seconds,
    check_upload_content_type,
    convert_audio_to_wav,
    enforce_audio_duration,
    sanitize_ffmpeg_stderr,
)
from voice_agent.util.audio import write_wav

# Every multipart route in the app, with the policy it must be guarded by.
# A route missing from this table is an audit gap, not a pass.
FILE_ROUTES: list[tuple[str, str, str]] = [
    ("/auth/verify", "audio", "VERIFY_AUDIO_POLICY"),
    ("/auth/voice-login", "audio", "VERIFY_AUDIO_POLICY"),
    ("/capture", "audio", "CAPTURE_AUDIO_POLICY"),
    ("/voiceprints/enroll", "audio", "VOICEPRINT_AUDIO_POLICY"),
    ("/voiceprints/owner-override-enroll", "audio", "VOICEPRINT_AUDIO_POLICY"),
    ("/meeting/process", "audio", "MEETING_AUDIO_POLICY"),
]

ADMIN_KEY = "test-admin-key"

TINY = UploadPolicy.build("tiny audio", 64, [".wav", ".webm"], min_seconds=0.0, max_seconds=0.0)


def _app_file_routes(app) -> set[str]:
    """Every route in the app whose handler declares an ``UploadFile`` parameter.

    Derived from the app itself rather than a hand-written list, so a new file
    route shows up here instead of quietly reading its payload into memory.
    """

    def declares_upload_file(annotation) -> bool:
        # Covers both `UploadFile` and `UploadFile | None`.
        return annotation is UploadFile or any(arg is UploadFile for arg in typing.get_args(annotation))

    found = set()
    for route in app.routes:
        handler = getattr(route, "endpoint", None)
        if handler is None:
            continue
        # ``eval_str`` resolves this module's string annotations.
        params = inspect.signature(handler, eval_str=True).parameters
        if any(declares_upload_file(p.annotation) for p in params.values()):
            found.add(route.path)
    return found


def test_no_file_route_bypasses_the_shared_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit, enforced: the policy map covers every file-accepting route."""
    with _client(tmp_path, monkeypatch) as client:
        app_file_routes = _app_file_routes(client.app)
    assert app_file_routes == set(UPLOAD_ROUTE_POLICIES) == {path for path, _, _ in FILE_ROUTES}


def test_every_guarded_policy_has_duration_bounds_and_a_byte_cap() -> None:
    for path, policy in UPLOAD_ROUTE_POLICIES.items():
        assert policy.max_bytes > 0, path
        assert policy.allowed_suffixes, path
        assert policy.min_seconds >= 0.0 and policy.max_seconds >= 0.0, path
        if path not in {"/capture"}:
            # /capture transcribes best-effort, so it bounds duration without
            # rejecting; every other route rejects out-of-bounds audio.
            assert policy.min_seconds > 0.0, path
            assert policy.max_seconds > 0.0, path


def test_oversized_body_is_refused_before_it_is_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Content-Length is checked before multipart parsing spools the body."""
    body = b"\x00" * (VERIFY_AUDIO_POLICY.max_bytes + UPLOAD_ENVELOPE_SLACK_BYTES + 1)
    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/auth/verify",
            files={"audio": ("clip.wav", b"\x00" * 4, "audio/wav")},
            content=body,
            headers={"content-type": "multipart/form-data; boundary=xyz"},
        )
    assert r.status_code == 413, r.text
    assert "too large" in r.json()["detail"]
    # The rejection is still a normal hardened response.
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers.get("X-Request-ID")
    # Nothing reached the artifacts tree: the guard ran before any parsing.
    assert _leftovers(tmp_path) == []


def test_a_file_within_the_cap_is_not_refused_by_the_pre_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pre-check carries envelope slack, so a legal upload survives it."""
    roomy = VERIFY_AUDIO_POLICY.with_max_bytes(1_000_000)
    monkeypatch.setattr(app_module, "VERIFY_AUDIO_POLICY", roomy)
    clip = _wav_bytes(tmp_path / "clip.wav", seconds=0.05)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/auth/verify", clip, filename="clip.wav")
    # Rejected later, by the duration floor — the size guard let it through.
    assert r.status_code == 422, r.text
    assert "too large" not in r.json()["detail"]


def test_chunked_request_without_content_length_falls_through_to_the_streaming_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No declared length means nothing to pre-check; the file cap still applies."""
    monkeypatch.setattr(app_module, "VERIFY_AUDIO_POLICY", TINY)

    def stream_body():
        yield b"--xyz\r\nContent-Disposition: form-data; name=\"audio\"; filename=\"clip.wav\"\r\n"
        yield b"Content-Type: audio/wav\r\n\r\n"
        yield b"\x00" * (TINY.max_bytes + 1)
        yield b"\r\n--xyz--\r\n"

    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/auth/verify",
            content=stream_body(),
            headers={"content-type": "multipart/form-data; boundary=xyz"},
        )
    assert r.status_code == 413, r.text
    assert "too large" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


def _config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
            capture_dir=str(tmp_path / "captures"),
        )
    )


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, owner_override: bool = False) -> TestClient:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("SOPHIA_OWNER_OVERRIDE_TOKEN", "test-admin-key")
    config = _config(tmp_path)
    config.auth.owner_override_enabled = owner_override
    # A real key, not a skipped assertion: the route 503s before touching the
    # upload when no admin key is configured, which would mask the policy checks.
    config.auth.owner_override_token = ADMIN_KEY
    return TestClient(create_app(config))


def _wav_bytes(path: Path, seconds: float = 3.0, sr: int = 16000) -> bytes:
    n = int(seconds * sr)
    samples = (0.4 * np.sin(2 * np.pi * 220.0 * np.arange(n) / sr)).astype(np.float32)
    write_wav(path, samples, sr)
    return path.read_bytes()


def _post(client: TestClient, path: str, payload: bytes, *, filename: str = "clip.wav", content_type: str = "audio/wav", **data):
    form = {key: str(value) for key, value in data.items()}
    if path == "/voiceprints/owner-override-enroll":
        form.setdefault("user_id", "scott")
        form.setdefault("admin_key", ADMIN_KEY)
    if path == "/capture":
        form.setdefault("user_id", "alice")
        form.setdefault("transcript", "already transcribed")
    return client.post(path, files={"audio": (filename, payload, content_type)}, data=form)


def _policy_for(name: str) -> UploadPolicy:
    return {
        "VERIFY_AUDIO_POLICY": VERIFY_AUDIO_POLICY,
        "CAPTURE_AUDIO_POLICY": CAPTURE_AUDIO_POLICY,
        "VOICEPRINT_AUDIO_POLICY": VOICEPRINT_AUDIO_POLICY,
        "MEETING_AUDIO_POLICY": MEETING_AUDIO_POLICY,
    }[name]


def _staging_dirs(tmp_path: Path) -> list[Path]:
    return [tmp_path / "runs" / "tmp", tmp_path / "captures"]


def _leftovers(tmp_path: Path) -> list[str]:
    found: list[str] = []
    for root in _staging_dirs(tmp_path):
        if root.exists():
            found += [str(p.relative_to(tmp_path)) for p in root.rglob("*") if p.is_file()]
    return found


# --------------------------------------------------------------------------
# Every file route rejects every category of bad input
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path,field,policy_name", FILE_ROUTES)
def test_route_rejects_unsupported_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path, field, policy_name
) -> None:
    with _client(tmp_path, monkeypatch, owner_override=True) as client:
        r = _post(client, path, b"not audio", filename="payload.exe", content_type="application/octet-stream")
    assert r.status_code == 415, r.text
    assert "Unsupported" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


@pytest.mark.parametrize("path,field,policy_name", FILE_ROUTES)
def test_route_rejects_oversized_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path, field, policy_name
) -> None:
    monkeypatch.setattr(app_module, policy_name, TINY)
    with _client(tmp_path, monkeypatch, owner_override=True) as client:
        r = _post(client, path, b"\x00" * (TINY.max_bytes + 1), filename="clip.wav")
    assert r.status_code == 413, r.text
    assert "too large" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


@pytest.mark.parametrize("path,field,policy_name", FILE_ROUTES)
def test_route_rejects_empty_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path, field, policy_name
) -> None:
    with _client(tmp_path, monkeypatch, owner_override=True) as client:
        r = _post(client, path, b"", filename="clip.wav")
    assert r.status_code == 400, r.text
    assert "Empty" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


@pytest.mark.parametrize("path,field,policy_name", FILE_ROUTES)
def test_route_rejects_non_audio_content_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path, field, policy_name
) -> None:
    with _client(tmp_path, monkeypatch, owner_override=True) as client:
        r = _post(client, path, b"RIFF" + b"\x00" * 128, filename="clip.wav", content_type="text/html")
    assert r.status_code == 415, r.text
    assert "content type" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


@pytest.mark.parametrize("path,field,policy_name", FILE_ROUTES)
def test_route_enforces_its_declared_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path, field, policy_name
) -> None:
    """The route reads the shared policy object, not a private copy.

    The cap is shrunk on the real policy so the assertion is fast; the rejection
    message still has to name that policy, which only holds if the route passes
    the policy through instead of hard-coding its own limit.
    """
    real = _policy_for(policy_name)
    monkeypatch.setattr(app_module, policy_name, real.with_max_bytes(64))
    with _client(tmp_path, monkeypatch, owner_override=True) as client:
        r = _post(client, path, b"\x00" * 65, filename="clip.wav")
    assert r.status_code == 413, r.text
    assert real.name.capitalize() in r.json()["detail"]


# --------------------------------------------------------------------------
# Per-route specifics
# --------------------------------------------------------------------------


def test_verify_rejects_clip_shorter_than_minimum(tmp_path, monkeypatch) -> None:
    tiny_clip = _wav_bytes(tmp_path / "tiny.wav", seconds=0.05)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/auth/verify", tiny_clip, filename="tiny.wav")
    assert r.status_code == 422, r.text
    assert "too short" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


def test_verify_rejects_clip_longer_than_maximum(tmp_path, monkeypatch) -> None:
    long_clip = _wav_bytes(tmp_path / "long.wav", seconds=VERIFY_AUDIO_POLICY.max_seconds + 1.0)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/auth/verify", long_clip, filename="long.wav")
    assert r.status_code == 422, r.text
    assert "too long" in r.json()["detail"]


def test_voice_login_rejects_clip_shorter_than_minimum(tmp_path, monkeypatch) -> None:
    tiny_clip = _wav_bytes(tmp_path / "tiny.wav", seconds=0.05)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/auth/voice-login", tiny_clip, filename="tiny.wav", user_id="alice")
    assert r.status_code == 422, r.text
    assert "too short" in r.json()["detail"]


def test_enroll_rejects_clip_outside_duration_bounds(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        too_short = _post(client, "/voiceprints/enroll", _wav_bytes(tmp_path / "s.wav", seconds=0.5), user_id="alice")
    assert too_short.status_code == 422, too_short.text
    assert "too short" in too_short.json()["detail"]
    assert _leftovers(tmp_path) == []

    with _client(tmp_path, monkeypatch) as client:
        too_long = _post(
            client,
            "/voiceprints/enroll",
            _wav_bytes(tmp_path / "l.wav", seconds=VOICEPRINT_AUDIO_POLICY.max_seconds + 1.0),
            user_id="alice",
        )
    assert too_long.status_code == 422, too_long.text
    assert "too long" in too_long.json()["detail"]


def test_enroll_failure_leaves_no_orphaned_audio(tmp_path, monkeypatch) -> None:
    """A rejected enrollment must not leave a sample in the capture tree."""
    silent = tmp_path / "silent.wav"
    write_wav(silent, np.zeros(16000 * 3, dtype=np.float32), 16000)
    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/voiceprints/enroll",
            files={"audio": ("silent.wav", silent.read_bytes(), "audio/wav")},
            data={"user_id": "alice"},
        )
    assert r.status_code == 422
    enroll_dir = tmp_path / "captures" / "voiceprint_enroll"
    leftovers = list(enroll_dir.iterdir()) if enroll_dir.exists() else []
    assert leftovers == []


def test_owner_override_rejects_clip_outside_duration_bounds(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, owner_override=True) as client:
        r = client.post(
            "/voiceprints/owner-override-enroll",
            files={"audio": ("tiny.wav", _wav_bytes(tmp_path / "tiny.wav", seconds=0.05), "audio/wav")},
            data={"user_id": "scott", "admin_key": "test-admin-key"},
        )
    assert r.status_code == 422, r.text
    assert "too short" in r.json()["detail"]
    override_dir = tmp_path / "captures" / "voiceprint_override"
    leftovers = list(override_dir.iterdir()) if override_dir.exists() else []
    assert leftovers == []


def test_capture_accepts_text_transcript_upload(tmp_path, monkeypatch) -> None:
    """`.txt` stays legal on /capture — the policy allows it deliberately."""
    with _client(tmp_path, monkeypatch) as client:
        r = _post(
            client,
            "/capture",
            b"remember to water the plants",
            filename="note.txt",
            content_type="text/plain",
            transcript="",
        )
    assert r.status_code == 200, r.text
    assert r.json()["bytes"] == len(b"remember to water the plants")


def test_capture_skips_transcription_of_over_long_audio(tmp_path, monkeypatch) -> None:
    """Over-long audio is stored but not transcribed, and the request still wins."""
    monkeypatch.setattr(app_module, "CAPTURE_AUDIO_POLICY", CAPTURE_AUDIO_POLICY.with_duration(max_seconds=1.0))
    long_clip = _wav_bytes(tmp_path / "long.wav", seconds=3.0)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/capture", long_clip, filename="long.wav", transcript="")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["transcribed_via"] is None


@pytest.mark.parametrize("failure", ["decode", "transcribe"])
def test_capture_removes_the_ffmpeg_intermediate_on_failure(tmp_path, monkeypatch, failure) -> None:
    """The `_16k.wav` intermediate is a temp file: gone on every exit path.

    `/capture` treats transcription as best-effort and swallows the error, so a
    leaked intermediate would never surface as a failed request — it would just
    accumulate in the capture directory for the life of the deployment.
    """
    clip = tmp_path / "clip.wav"
    write_wav(clip, np.zeros(16000 * 2, dtype=np.float32), 16000)

    def fake_convert(in_path: Path, wav_path: Path) -> Path:
        if failure == "decode":
            raise AudioConversionError("ffmpeg could not decode the uploaded audio (exit 1)", returncode=1, stderr="bad")
        write_wav(Path(wav_path), np.zeros(16000 * 2, dtype=np.float32), 16000)
        return Path(wav_path)

    def boom(*args, **kwargs):
        raise RuntimeError("stt exploded")

    monkeypatch.setattr(app_module, "convert_audio_to_wav", fake_convert)
    monkeypatch.setattr(app_module, "refine_transcript", boom)
    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/capture",
            files={"audio": ("clip.ogg", clip.read_bytes(), "audio/ogg")},
            data={"transcript": ""},
        )
    assert r.status_code == 200, r.text
    stored = list((tmp_path / "captures").iterdir())
    assert [p.name for p in stored] == [f"{r.json()['capture_id']}.ogg"]


def test_meeting_process_rejects_video_extension_it_allows_but_not_a_script(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        allowed = _post(client, "/meeting/process", b"\x00" * 32, filename="standup.mkv", content_type="video/x-matroska")
        denied = _post(client, "/meeting/process", b"\x00" * 32, filename="standup.sh", content_type="application/x-sh")
    assert denied.status_code == 415, denied.text
    # The .mkv upload is accepted and queued; its processing outcome is not
    # this test's concern.
    assert allowed.status_code == 200, allowed.text


def test_meeting_process_creates_no_task_for_rejected_upload(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        assert _post(client, "/meeting/process", b"nope", filename="notes.exe").status_code == 415
        assert client.get("/meeting/tasks").json()["counts"]["total"] == 0


# --------------------------------------------------------------------------
# ffmpeg failures: sanitized, bounded, and never a bare 500
# --------------------------------------------------------------------------


def test_sanitize_ffmpeg_stderr_strips_paths_and_bounds_length() -> None:
    raw = (
        b"ffmpeg version 6.0\n"
        b"Input #0, mov,mp4,m4a, from '/data/runs/tmp/secret-customer-name.webm':\n"
        b"  Duration: 00:00:01.00\n"
        b"[mov,mp4,m4a] moov atom not found\n"
    )
    cleaned = sanitize_ffmpeg_stderr(raw)
    assert "moov atom not found" in cleaned
    assert "/data/runs/tmp" not in cleaned
    assert "secret-customer-name" not in cleaned
    assert "<path>" in cleaned
    assert "\n" not in cleaned
    assert len(cleaned) <= 400


def test_sanitize_ffmpeg_stderr_handles_empty_input() -> None:
    assert sanitize_ffmpeg_stderr(b"") == ""
    assert sanitize_ffmpeg_stderr(None) == ""


def test_convert_audio_to_wav_raises_with_sanitized_stderr(tmp_path, monkeypatch) -> None:
    in_path = tmp_path / "clip.webm"
    in_path.write_bytes(b"garbage")
    wav_path = tmp_path / "clip_16k.wav"

    class Result:
        returncode = 1
        stderr = b"Input #0 from '/data/runs/tmp/clip.webm': moov atom not found"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(AudioConversionError) as exc:
        convert_audio_to_wav(in_path, wav_path)

    assert exc.value.returncode == 1
    assert "moov atom not found" in exc.value.stderr
    assert "/data/runs/tmp" not in exc.value.stderr
    assert not wav_path.exists()


def test_convert_audio_to_wav_reports_missing_binary(tmp_path, monkeypatch) -> None:
    in_path = tmp_path / "clip.webm"
    in_path.write_bytes(b"garbage")

    def missing(*args, **kwargs):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(AudioConversionError) as exc:
        convert_audio_to_wav(in_path, tmp_path / "out.wav")
    assert "not installed" in str(exc.value)


def test_convert_audio_to_wav_reports_timeout(tmp_path, monkeypatch) -> None:
    in_path = tmp_path / "clip.webm"
    in_path.write_bytes(b"garbage")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="ffmpeg", timeout=60)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(AudioConversionError) as exc:
        convert_audio_to_wav(in_path, tmp_path / "out.wav")
    assert "timed out" in str(exc.value)


def test_verify_reports_undecodable_upload_as_422(tmp_path, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise AudioConversionError(
            "ffmpeg could not decode the uploaded audio (exit 1)",
            returncode=1,
            stderr="Input #0 from '/data/runs/tmp/verify_x.webm': moov atom not found",
        )

    monkeypatch.setattr(app_module, "convert_audio_to_wav", boom)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/auth/verify", b"garbage", filename="clip.webm", content_type="audio/webm")
    assert r.status_code == 422, r.text
    assert "Unreadable audio" in r.json()["detail"]
    assert "/data/runs/tmp" not in r.json()["detail"]
    assert _leftovers(tmp_path) == []


def test_voice_login_reports_undecodable_upload_as_422(tmp_path, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise AudioConversionError("ffmpeg could not decode the uploaded audio (exit 1)", returncode=1, stderr="bad")

    monkeypatch.setattr(app_module, "convert_audio_to_wav", boom)
    with _client(tmp_path, monkeypatch) as client:
        r = _post(client, "/auth/voice-login", b"garbage", filename="clip.webm", content_type="audio/webm", user_id="alice")
    assert r.status_code == 422, r.text
    assert "Unreadable audio" in r.json()["detail"]


def test_enroll_reports_undecodable_upload_as_422(tmp_path, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise AudioConversionError("ffmpeg could not decode the uploaded audio (exit 1)", returncode=1, stderr="bad")

    monkeypatch.setattr(app_module, "convert_audio_to_wav", boom)
    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/voiceprints/enroll",
            files={"audio": ("clip.webm", b"garbage", "audio/webm")},
            data={"user_id": "alice"},
        )
    assert r.status_code == 422, r.text
    assert "Unreadable audio" in r.json()["detail"]
    assert _leftovers(tmp_path) == []


# --------------------------------------------------------------------------
# Policy primitives
# --------------------------------------------------------------------------


def _upload(filename: str = "a.wav", content_type: str | None = "audio/wav") -> UploadFile:
    """Build an UploadFile that reports ``content_type``.

    ``UploadFile.content_type`` is a read-only property over the part headers,
    so the content type has to be declared at construction time — assigning it
    raises AttributeError.
    """
    headers = Headers({"content-type": content_type} if content_type else {})
    return UploadFile(filename=filename, file=None, headers=headers)


def test_content_type_check_accepts_containers_and_rejects_documents() -> None:
    for ctype in ("audio/wav", "audio/webm;codecs=opus", "video/mp4", "application/octet-stream"):
        upload = _upload(content_type=ctype)
        assert check_upload_content_type(upload, VERIFY_AUDIO_POLICY) == ctype.split(";")[0]
    with pytest.raises(HTTPException) as exc:
        check_upload_content_type(_upload(content_type="text/html"), VERIFY_AUDIO_POLICY)
    assert exc.value.status_code == 415


def test_content_type_check_allows_missing_content_type() -> None:
    assert check_upload_content_type(_upload(content_type=None), VERIFY_AUDIO_POLICY) is None


def test_capture_policy_allows_text_plain_but_verify_does_not() -> None:
    assert check_upload_content_type(_upload("a.txt", "text/plain"), CAPTURE_AUDIO_POLICY) == "text/plain"
    with pytest.raises(HTTPException):
        check_upload_content_type(_upload("a.txt", "text/plain"), VERIFY_AUDIO_POLICY)


def test_enforce_audio_duration_bounds() -> None:
    policy = UploadPolicy.build("x", 1024, [".wav"], min_seconds=1.0, max_seconds=5.0)
    samples = np.zeros(16000, dtype=np.float32)  # 1.0s
    assert enforce_audio_duration(policy, samples, 16000) == 1.0
    assert enforce_audio_duration(policy, 16000, 16000) == 1.0
    with pytest.raises(HTTPException) as exc:
        enforce_audio_duration(policy, np.zeros(8000, dtype=np.float32), 16000)
    assert exc.value.status_code == 422 and "too short" in exc.value.detail
    with pytest.raises(HTTPException) as exc:
        enforce_audio_duration(policy, np.zeros(16000 * 6, dtype=np.float32), 16000)
    assert exc.value.status_code == 422 and "too long" in exc.value.detail
    # A zero sample rate cannot divide by zero.
    assert audio_duration_seconds(np.zeros(10, dtype=np.float32), 0) == 0.0


def test_policy_with_duration_returns_a_copy() -> None:
    base = UploadPolicy.build("x", 10, [".wav"])
    tighter = base.with_duration(min_seconds=2.0)
    assert base.min_seconds == 0.0
    assert tighter.min_seconds == 2.0
    assert tighter.max_bytes == 10


# --------------------------------------------------------------------------
# Websocket audio ingest is bounded too
# --------------------------------------------------------------------------


class _CountingDiarizer:
    def __init__(self) -> None:
        self.bytes_seen = 0

    def accept(self, pcm):
        self.bytes_seen += len(pcm)
        return []

    def finish(self):
        return []


def test_live_diarize_closes_connection_over_the_byte_budget(tmp_path, monkeypatch) -> None:
    """The 9th byte must never reach the diarizer; the socket is dropped instead.

    The budget counts *received* bytes, so the frames that fit are forwarded and
    only the over-budget frame is refused.
    """
    monkeypatch.setattr(app_module, "LIVE_DIARIZE_MAX_BYTES", 16)
    diarizer = _CountingDiarizer()
    with _client(tmp_path, monkeypatch) as client:
        client.app.state.live_diarizer_factory = lambda config: diarizer
        with client.websocket_connect("/meeting/live-diarize") as ws:
            ws.send_bytes(b"\x00" * 8)
            ws.send_bytes(b"\x00" * 8)
            ws.send_bytes(b"\x00" * 8)
            with pytest.raises(WebSocketDisconnect):
                ws.receive_text()
    assert diarizer.bytes_seen == 16


def test_live_diarize_still_accepts_a_stream_within_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "LIVE_DIARIZE_MAX_BYTES", 1024)
    with _client(tmp_path, monkeypatch) as client:
        client.app.state.live_diarizer_factory = lambda config: _CountingDiarizer()
        with client.websocket_connect("/meeting/live-diarize") as ws:
            ws.send_bytes(b"\x00" * 8)
            ws.send_bytes(b"\x00" * 8)
            ws.send_text(json.dumps({"type": "finish"}))
            done = ws.receive_json()
    assert done["type"] == "done"
    assert LIVE_DIARIZE_MAX_BYTES > 0


def _ws_start_frame(session_id: str = "budget") -> dict:
    return {
        "type": "start_session",
        "payload": {
            "session_id": session_id,
            "sample_rate": 16000,
            "channels": 1,
            "encoding": "pcm_s16le",
            "user_id": "default",
        },
    }


def _ws_chunk_frame(pcm: bytes, session_id: str = "budget") -> dict:
    return {
        "type": "audio_chunk",
        "payload": {
            "session_id": session_id,
            "pcm_bytes": base64.b64encode(pcm).decode("ascii"),
            "chunk_ms": 20,
            "t_client_ms": 0,
        },
    }


def _spy_on_audio_chunks(client: TestClient) -> list[int]:
    """Record the PCM sizes the /ws route hands to the session manager."""
    handled: list[int] = []

    def record(session_id, pcm, chunk_ms, t_client_ms):  # noqa: ARG001
        handled.append(len(pcm))

    client.app.state.manager.handle_audio_chunk = record
    return handled


def _recv_ack(ws) -> str:
    """Read frames until the ack for our message, skipping streamed events."""
    for _ in range(8):
        frame = ws.receive_json()
        if frame.get("type") == "ack":
            return frame["payload"]["received"]
    raise AssertionError("no ack received")


def _drain_until_close(ws) -> None:
    """Consume whatever the server already queued, then require a close."""
    for _ in range(16):
        try:
            ws.receive_json()
        except WebSocketDisconnect:
            return
    raise AssertionError("server never closed the connection")


def test_ws_closes_connection_over_the_audio_budget(tmp_path, monkeypatch) -> None:
    """`/ws` streams base64 PCM, so the multipart policy cannot cap it.

    Without a per-connection budget one client can grow a session buffer
    forever; over budget the socket is closed with 1009 and the frame is never
    handed to the session manager.
    """
    monkeypatch.setattr(app_module, "WS_AUDIO_MAX_BYTES", 16)
    with _client(tmp_path, monkeypatch) as client:
        handled = _spy_on_audio_chunks(client)
        with client.websocket_connect("/ws") as ws:
            ws.send_json(_ws_start_frame())
            assert _recv_ack(ws) == "start_session"
            ws.send_json(_ws_chunk_frame(b"\x00" * 8))
            assert _recv_ack(ws) == "audio_chunk"
            ws.send_json(_ws_chunk_frame(b"\x00" * 8))
            ws.send_json(_ws_chunk_frame(b"\x00" * 8))
            _drain_until_close(ws)
    # Only the frames inside the budget reached the session manager.
    assert handled == [8, 8]


def test_ws_accepts_audio_within_the_budget(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(app_module, "WS_AUDIO_MAX_BYTES", 1024)
    with _client(tmp_path, monkeypatch) as client:
        handled = _spy_on_audio_chunks(client)
        with client.websocket_connect("/ws") as ws:
            ws.send_json(_ws_start_frame())
            _recv_ack(ws)
            ws.send_json(_ws_chunk_frame(b"\x00" * 8))
            assert _recv_ack(ws) == "audio_chunk"
    assert handled == [8]

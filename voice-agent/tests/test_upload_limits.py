from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np
import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from voice_agent.server.upload_limits import (
    CHUNK_BYTES,
    FFMPEG_STDERR_MAX_CHARS,
    VERIFY_AUDIO_POLICY,
    AudioConversionError,
    UploadPolicy,
    audio_duration_seconds,
    check_upload_content_type,
    convert_audio_to_wav,
    enforce_audio_duration,
    read_upload_with_limits,
    safe_upload_suffix,
    sanitize_ffmpeg_stderr,
    stream_upload_to_path,
    upload_dest_path,
)


class MemoryUpload(UploadFile):
    """Minimal UploadFile double backed by an in-memory buffer.

    ``read`` honours the ``size`` contract of ``UploadFile.read`` (returns at
    most ``size`` bytes, empty string at EOF) because the limit checks read
    uploads in chunks rather than in one unbounded call.
    """

    def __init__(self, filename: str, data: bytes, *, content_type: str | None = "audio/wav"):
        headers = Headers({"content-type": content_type} if content_type else {})
        super().__init__(file=None, filename=filename, headers=headers)
        self._data = data
        self._offset = 0

    async def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._data[self._offset:]
            self._offset = len(self._data)
            return chunk
        chunk = self._data[self._offset:self._offset + size]
        self._offset += len(chunk)
        return chunk


class ExplodingUpload(MemoryUpload):
    """Fails part way through the stream, like a dropped connection."""

    def __init__(self, filename: str, data: bytes, *, fail_after: int):
        super().__init__(filename, data)
        self._fail_after = fail_after

    async def read(self, size: int = -1) -> bytes:
        if self._offset >= self._fail_after:
            raise ConnectionResetError("client went away")
        return await super().read(size)


def _policy(**kwargs) -> UploadPolicy:
    defaults = {"name": "test", "max_bytes": 64, "allowed_suffixes": [".wav", ".webm"]}
    return UploadPolicy.build(defaults["name"], kwargs.pop("max_bytes", defaults["max_bytes"]),
                              kwargs.pop("allowed_suffixes", defaults["allowed_suffixes"]), **kwargs)


@pytest.mark.asyncio
async def test_read_upload_with_limits_accepts_valid_file():
    policy = UploadPolicy.build("test", 10, [".wav"])
    upload = MemoryUpload("clip.wav", b"12345")

    assert safe_upload_suffix(upload, policy=policy) == ".wav"
    assert await read_upload_with_limits(upload, policy) == b"12345"


@pytest.mark.asyncio
async def test_read_upload_with_limits_rejects_empty_file():
    policy = UploadPolicy.build("test", 10, [".wav"])
    upload = MemoryUpload("clip.wav", b"")

    with pytest.raises(HTTPException) as exc:
        await read_upload_with_limits(upload, policy)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_read_upload_with_limits_rejects_large_file():
    policy = UploadPolicy.build("test", 3, [".wav"])
    upload = MemoryUpload("clip.wav", b"1234")

    with pytest.raises(HTTPException) as exc:
        await read_upload_with_limits(upload, policy)
    assert exc.value.status_code == 413


@pytest.mark.asyncio
async def test_read_upload_with_limits_rejects_non_audio_content_type():
    policy = UploadPolicy.build("test", 10, [".wav"])
    upload = MemoryUpload("clip.wav", b"12345", content_type="text/html")

    with pytest.raises(HTTPException) as exc:
        await read_upload_with_limits(upload, policy)
    assert exc.value.status_code == 415


def test_safe_upload_suffix_rejects_unsupported_extension():
    policy = UploadPolicy.build("test", 10, [".wav"])
    upload = MemoryUpload("clip.exe", b"123")

    with pytest.raises(HTTPException) as exc:
        safe_upload_suffix(upload, policy=policy)
    assert exc.value.status_code == 415


def test_safe_upload_suffix_falls_back_to_default_for_odd_names():
    policy = UploadPolicy.build("test", 10, [".wav", ".webm"])
    assert safe_upload_suffix(MemoryUpload("noextension", b""), default=".webm", policy=policy) == ".webm"
    # A dotfile and an absurdly long extension are not usable suffixes.
    assert safe_upload_suffix(MemoryUpload(".wav", b""), policy=policy) == ".wav"
    assert safe_upload_suffix(MemoryUpload("clip.averylongextension", b""), policy=policy) == ".wav"
    # A default the policy does not allow is a rejection, not a bypass.
    with pytest.raises(HTTPException) as exc:
        safe_upload_suffix(MemoryUpload("noextension", b""), default=".exe", policy=policy)
    assert exc.value.status_code == 415


def test_upload_dest_path_keeps_caller_naming():
    upload = MemoryUpload("whatever.bin", b"", content_type=None)
    # Without a policy the client's own suffix wins; it is only the length that
    # is bounded, so the caller still controls the name.
    assert upload_dest_path(Path("/tmp/x"), "abc", upload).name == "abc.bin"
    assert upload_dest_path(Path("/tmp/x"), "abc", MemoryUpload("clip.webm", b"")).name == "abc.webm"
    assert upload_dest_path(Path("/tmp/x"), "abc", upload, default_suffix=".wav").name == "abc.bin"
    # No usable suffix at all falls back to the default.
    assert upload_dest_path(Path("/tmp/x"), "abc", MemoryUpload("noext", b"")).name == "abc.webm"


# --------------------------------------------------------------------------
# Streaming to disk: the cap must trip before the file is fully written, and
# every failure path must leave no bytes behind
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_upload_writes_the_whole_payload(tmp_path: Path):
    policy = _policy(max_bytes=4 * CHUNK_BYTES)
    dest = tmp_path / "nested" / "clip.wav"
    payload = b"x" * (CHUNK_BYTES + 5)  # spans more than one chunk

    written = await stream_upload_to_path(MemoryUpload("clip.wav", payload), dest, policy)

    assert written == len(payload)
    assert dest.read_bytes() == payload


@pytest.mark.asyncio
async def test_stream_upload_removes_the_partial_file_when_the_cap_trips(tmp_path: Path):
    policy = _policy(max_bytes=8)
    dest = tmp_path / "clip.wav"

    with pytest.raises(HTTPException) as exc:
        await stream_upload_to_path(MemoryUpload("clip.wav", b"y" * 100), dest, policy)

    assert exc.value.status_code == 413
    assert not dest.exists()


@pytest.mark.asyncio
async def test_stream_upload_removes_the_file_for_an_empty_payload(tmp_path: Path):
    dest = tmp_path / "clip.wav"

    with pytest.raises(HTTPException) as exc:
        await stream_upload_to_path(MemoryUpload("clip.wav", b""), dest, _policy())

    assert exc.value.status_code == 400
    assert not dest.exists()


@pytest.mark.asyncio
async def test_stream_upload_removes_the_file_when_the_stream_breaks(tmp_path: Path):
    dest = tmp_path / "clip.wav"
    upload = ExplodingUpload("clip.wav", b"z" * (2 * CHUNK_BYTES), fail_after=CHUNK_BYTES + 1)

    with pytest.raises(ConnectionResetError):
        await stream_upload_to_path(upload, dest, _policy(max_bytes=10 * CHUNK_BYTES))

    assert not dest.exists()


@pytest.mark.asyncio
async def test_stream_upload_rejects_before_touching_disk(tmp_path: Path):
    dest = tmp_path / "clip.wav"

    with pytest.raises(HTTPException) as exc:
        await stream_upload_to_path(MemoryUpload("clip.exe", b"data"), dest, _policy())
    assert exc.value.status_code == 415

    with pytest.raises(HTTPException) as exc:
        await stream_upload_to_path(MemoryUpload("clip.wav", b"data", content_type="text/html"), dest, _policy())
    assert exc.value.status_code == 415

    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------
# Duration bounds after decode
# --------------------------------------------------------------------------


def test_duration_bounds_are_inclusive_at_the_edges():
    policy = UploadPolicy.build("x", 1024, [".wav"], min_seconds=1.0, max_seconds=2.0)
    assert enforce_audio_duration(policy, np.zeros(16000, dtype=np.float32), 16000) == 1.0
    assert enforce_audio_duration(policy, np.zeros(32000, dtype=np.float32), 16000) == 2.0


def test_zero_bounds_mean_unbounded():
    policy = UploadPolicy.build("x", 1024, [".wav"])
    assert enforce_audio_duration(policy, np.zeros(16_000_000, dtype=np.float32), 16000) == 1000.0


def test_duration_status_code_is_configurable():
    policy = UploadPolicy.build("x", 1024, [".wav"], min_seconds=5.0)
    with pytest.raises(HTTPException) as exc:
        enforce_audio_duration(policy, 1, 16000, status_code=400)
    assert exc.value.status_code == 400


def test_audio_duration_accepts_a_sample_count_or_an_array():
    assert audio_duration_seconds(8000, 16000) == 0.5
    assert audio_duration_seconds(np.zeros(8000, dtype=np.float32), 16000) == 0.5
    assert audio_duration_seconds(np.zeros((2, 4000), dtype=np.float32), 16000) == 0.5
    assert audio_duration_seconds(np.zeros(10, dtype=np.float32), 0) == 0.0


# --------------------------------------------------------------------------
# Content types
# --------------------------------------------------------------------------


def test_content_type_is_stripped_of_parameters():
    upload = MemoryUpload("clip.webm", b"", content_type="audio/webm;codecs=opus")
    assert check_upload_content_type(upload, VERIFY_AUDIO_POLICY) == "audio/webm"


def test_verify_policy_rejects_a_text_body():
    with pytest.raises(HTTPException) as exc:
        check_upload_content_type(MemoryUpload("clip.wav", b"", content_type="text/plain"), VERIFY_AUDIO_POLICY)
    assert exc.value.status_code == 415


# --------------------------------------------------------------------------
# ffmpeg stderr: bounded, single-line, path-free
# --------------------------------------------------------------------------


def test_sanitize_ffmpeg_stderr_keeps_only_the_tail_and_bounds_it():
    raw = "\n".join(f"line {i}" for i in range(50)).encode()
    cleaned = sanitize_ffmpeg_stderr(raw)
    assert len(cleaned) <= FFMPEG_STDERR_MAX_CHARS
    assert "\n" not in cleaned
    # The tail is what carries the actual cause.
    assert "line 49" in cleaned
    assert "line 0" not in cleaned


def test_sanitize_ffmpeg_stderr_handles_text_and_empty():
    assert sanitize_ffmpeg_stderr("Invalid data found when processing input") == "Invalid data found when processing input"
    assert sanitize_ffmpeg_stderr(None) == ""
    assert sanitize_ffmpeg_stderr(b"   \n\n  ") == ""


# --------------------------------------------------------------------------
# ffmpeg invocation
# --------------------------------------------------------------------------


def _fake_run(returncode: int, stderr: bytes):
    class Result:
        pass

    result = Result()
    result.returncode = returncode
    result.stderr = stderr
    return lambda *args, **kwargs: result


def test_convert_audio_to_wav_removes_a_stale_intermediate(tmp_path: Path, monkeypatch):
    """A failed retry must not leave the previous attempt's wav behind.

    The intermediate name is derived from the upload stem, so a second attempt
    decodes into the same path. If ffmpeg fails after writing a partial header
    and the error path skipped the unlink, the caller would read stale audio.
    """
    in_path = tmp_path / "clip.webm"
    in_path.write_bytes(b"garbage")
    wav_path = tmp_path / "clip_16k.wav"
    wav_path.write_bytes(b"stale audio from a previous attempt")

    monkeypatch.setattr(subprocess, "run", _fake_run(1, b"Invalid data found when processing input"))
    with pytest.raises(AudioConversionError):
        convert_audio_to_wav(in_path, wav_path)

    assert not wav_path.exists()
    assert in_path.exists(), "the submitted upload is not a temp file and must survive"


def test_convert_audio_to_wav_keeps_the_output_on_success(tmp_path: Path, monkeypatch):
    in_path = tmp_path / "clip.webm"
    in_path.write_bytes(b"garbage")
    wav_path = tmp_path / "clip_16k.wav"
    real_run = subprocess.run

    def run(cmd, **kwargs):  # noqa: ARG001
        Path(cmd[-1]).write_bytes(b"RIFF0000WAVE")
        return real_run(["true"], capture_output=True)

    monkeypatch.setattr(subprocess, "run", run)
    assert convert_audio_to_wav(in_path, wav_path) == wav_path
    assert wav_path.read_bytes() == b"RIFF0000WAVE"

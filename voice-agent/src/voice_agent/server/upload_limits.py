"""Shared upload guardrails for every endpoint that accepts a file.

Reliability plan §5 / P0.3. One policy per endpoint family answers four
questions before a byte is processed:

* how large may the request be (``max_bytes``),
* which extension / content type may it claim (``allowed_suffixes``,
  ``allowed_content_type_prefixes``),
* how long may the decoded audio be (``min_seconds`` / ``max_seconds``),
* and how are conversion failures reported (``AudioConversionError``).

Uploads are streamed to disk in chunks, so an oversized request is rejected as
soon as the limit is crossed instead of being materialised in memory first.
Every rejection is a 4xx with an actionable message.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse

# Streaming granularity: large enough to keep syscall overhead low, small
# enough that the memory held by an in-flight upload stays flat.
CHUNK_BYTES = 1 << 20

# Content types a browser or CLI may legitimately label an audio/video
# container with. Anything else (text/html, application/x-msdownload, ...) is a
# user mistake worth a clear 415 instead of an ffmpeg error later.
AUDIO_CONTENT_TYPE_PREFIXES: tuple[str, ...] = (
    "audio/",
    "video/",
    "application/octet-stream",
    "binary/octet-stream",
)

TEXT_CONTENT_TYPE_PREFIXES: tuple[str, ...] = AUDIO_CONTENT_TYPE_PREFIXES + ("text/plain",)

# ffmpeg stderr is attacker-influenced (it echoes the submitted path), so only a
# short, path-free tail is kept, and only for logs and task error payloads.
FFMPEG_STDERR_MAX_CHARS = 400
FFMPEG_STDERR_TAIL_LINES = 6


@dataclass(frozen=True)
class UploadPolicy:
    name: str
    max_bytes: int
    allowed_suffixes: frozenset[str]
    allowed_content_type_prefixes: tuple[str, ...] = AUDIO_CONTENT_TYPE_PREFIXES
    min_seconds: float = 0.0
    max_seconds: float = 0.0

    @classmethod
    def build(
        cls,
        name: str,
        max_bytes: int,
        allowed_suffixes: Iterable[str],
        *,
        allowed_content_type_prefixes: Sequence[str] = AUDIO_CONTENT_TYPE_PREFIXES,
        min_seconds: float = 0.0,
        max_seconds: float = 0.0,
    ) -> UploadPolicy:
        return cls(
            name=name,
            max_bytes=max_bytes,
            allowed_suffixes=frozenset(s.lower() if s.startswith(".") else f".{s.lower()}" for s in allowed_suffixes),
            allowed_content_type_prefixes=tuple(allowed_content_type_prefixes),
            min_seconds=min_seconds,
            max_seconds=max_seconds,
        )

    def with_duration(self, *, min_seconds: float | None = None, max_seconds: float | None = None) -> UploadPolicy:
        """Return a copy with tighter duration bounds (0.0 disables a bound)."""
        return replace(
            self,
            min_seconds=self.min_seconds if min_seconds is None else min_seconds,
            max_seconds=self.max_seconds if max_seconds is None else max_seconds,
        )

    def with_max_bytes(self, max_bytes: int) -> UploadPolicy:
        """Return a copy with a different byte cap (same name and type rules)."""
        return replace(self, max_bytes=int(max_bytes))


VERIFY_AUDIO_POLICY = UploadPolicy.build(
    "verify audio",
    15 * 1024 * 1024,
    [".wav", ".webm", ".m4a", ".mp3", ".ogg", ".opus"],
    min_seconds=0.25,
    max_seconds=60.0,
)

CAPTURE_AUDIO_POLICY = UploadPolicy.build(
    "capture audio",
    50 * 1024 * 1024,
    [".wav", ".webm", ".m4a", ".mp3", ".ogg", ".opus", ".txt"],
    allowed_content_type_prefixes=TEXT_CONTENT_TYPE_PREFIXES,
    max_seconds=1800.0,
)

VOICEPRINT_AUDIO_POLICY = UploadPolicy.build(
    "voiceprint audio",
    50 * 1024 * 1024,
    [".wav", ".webm", ".m4a", ".mp3", ".ogg", ".opus"],
    min_seconds=2.0,
    max_seconds=30.0,
)

MEETING_AUDIO_POLICY = UploadPolicy.build(
    "meeting audio",
    500 * 1024 * 1024,
    [".wav", ".webm", ".m4a", ".mp3", ".ogg", ".opus", ".mp4", ".mov", ".mkv", ".avi"],
    min_seconds=1.0,
    max_seconds=4 * 60 * 60.0,
)

# Live diarization streams raw PCM16 chunks over a websocket instead of a
# multipart upload, so it reuses the byte budget but skips the type checks.
LIVE_DIARIZE_MAX_BYTES = 50 * 1024 * 1024

# The native/hermes `/ws` audio path is the same shape: base64 PCM frames over a
# websocket, with no multipart envelope to cap. Both websocket ingest paths get
# the same per-connection budget so one client cannot stream unbounded audio
# into a session buffer. At 16 kHz mono PCM16 (32 kB/s) this is ~26 minutes,
# which is well past any single live session.
WS_AUDIO_MAX_BYTES = 50 * 1024 * 1024

# Websocket close code for "message too big" (RFC 6455 §7.4.1).
WS_CLOSE_TOO_BIG = 1009

# Single source of truth for "which policy guards which route". The per-route
# handlers pass their own policy object through to the shared guardrails; this
# map is what the request-level pre-check and the route audit test read, so a
# newly added file route cannot quietly arrive unguarded.
UPLOAD_ROUTE_POLICIES: dict[str, UploadPolicy] = {
    "/auth/verify": VERIFY_AUDIO_POLICY,
    "/auth/voice-login": VERIFY_AUDIO_POLICY,
    "/capture": CAPTURE_AUDIO_POLICY,
    "/voiceprints/enroll": VOICEPRINT_AUDIO_POLICY,
    "/voiceprints/owner-override-enroll": VOICEPRINT_AUDIO_POLICY,
    "/meeting/process": MEETING_AUDIO_POLICY,
}

# The multipart envelope (boundary lines, part headers, CRLF) is not part of the
# file, so the request-level pre-check gets slack on top of the file cap. A file
# exactly at ``max_bytes`` must still be accepted; the streaming cap in
# :func:`stream_upload_to_path` stays the authority for the file itself.
UPLOAD_ENVELOPE_SLACK_BYTES = 64 * 1024


def _reject_too_large(policy: UploadPolicy, size: int) -> None:
    raise HTTPException(
        status_code=413,
        detail=(
            f"{policy.name.capitalize()} upload is too large: "
            f"{size} bytes exceeds the {policy.max_bytes} byte limit"
        ),
    )


def safe_upload_suffix(upload: UploadFile, *, default: str = ".wav", policy: UploadPolicy | None = None) -> str:
    suffix = default
    if upload.filename and "." in upload.filename:
        candidate = "." + upload.filename.rsplit(".", 1)[-1].lower()
        if 1 < len(candidate) <= 12:
            suffix = candidate
    if policy and suffix.lower() not in policy.allowed_suffixes:
        allowed = ", ".join(sorted(policy.allowed_suffixes))
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported {policy.name} file type '{suffix}'. Allowed: {allowed}",
        )
    return suffix


def check_upload_content_type(upload: UploadFile, policy: UploadPolicy) -> str | None:
    """Reject an upload whose declared content type cannot be audio/video.

    A missing content type is accepted: multipart clients (curl, scripts) often
    omit it and the extension check already ran.
    """
    raw = getattr(upload, "content_type", None) or ""
    content_type = raw.split(";")[0].strip().lower()
    if not content_type:
        return None
    prefixes = policy.allowed_content_type_prefixes
    if prefixes and not any(content_type.startswith(prefix) for prefix in prefixes):
        raise HTTPException(
            status_code=415,
            detail=(
                f"Unsupported {policy.name} content type '{content_type}'. "
                "Allowed: audio or video containers."
            ),
        )
    return content_type


def audio_duration_seconds(samples: np.ndarray | int, sample_rate: int) -> float:
    if isinstance(samples, np.ndarray):
        count = int(samples.size)
    else:
        count = int(samples)
    if sample_rate <= 0:
        return 0.0
    return count / float(sample_rate)


def enforce_audio_duration(
    policy: UploadPolicy,
    samples: np.ndarray | int,
    sample_rate: int,
    *,
    status_code: int = 422,
) -> float:
    """Validate post-decode duration, raising a 4xx with a clear message.

    Returns the duration in seconds so callers can reuse it.
    """
    duration_s = audio_duration_seconds(samples, sample_rate)
    if policy.min_seconds and duration_s < policy.min_seconds:
        raise HTTPException(
            status_code=status_code,
            detail=(
                f"{policy.name.capitalize()} is too short: {duration_s:.2f}s "
                f"(minimum {policy.min_seconds:.2f}s)"
            ),
        )
    if policy.max_seconds and duration_s > policy.max_seconds:
        raise HTTPException(
            status_code=status_code,
            detail=(
                f"{policy.name.capitalize()} is too long: {duration_s:.2f}s "
                f"(maximum {policy.max_seconds:.0f}s)"
            ),
        )
    return duration_s


async def read_upload_with_limits(upload: UploadFile, policy: UploadPolicy) -> bytes:
    """Read an upload into memory, stopping as soon as it exceeds the limit.

    Callers that persist the payload should prefer
    :func:`stream_upload_to_path` so nothing large is ever fully buffered.
    """
    safe_upload_suffix(upload, default=".webm", policy=policy)
    check_upload_content_type(upload, policy)
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > policy.max_bytes:
            _reject_too_large(policy, total)
        chunks.append(chunk)
    if total == 0:
        raise HTTPException(status_code=400, detail=f"Empty {policy.name} upload")
    return b"".join(chunks)


async def stream_upload_to_path(
    upload: UploadFile,
    dest: Path,
    policy: UploadPolicy,
    *,
    default_suffix: str = ".webm",
) -> int:
    """Stream an upload to ``dest`` under ``policy``; return the byte count.

    The partial file is removed on every failure path, including the 413 that
    fires mid-stream, so an aborted request never leaves bytes behind.
    """
    safe_upload_suffix(upload, default=default_suffix, policy=policy)
    check_upload_content_type(upload, policy)
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with dest.open("wb") as handle:
            while True:
                chunk = await upload.read(CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > policy.max_bytes:
                    _reject_too_large(policy, total)
                handle.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    if total == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"Empty {policy.name} upload")
    return total


def upload_dest_path(dest_dir: Path, name: str, upload: UploadFile, *, default_suffix: str = ".webm") -> Path:
    """Build the on-disk destination for a caller-named upload.

    Lets routes keep their own naming (``{capture_id}.webm``,
    ``{task_id}_upload.wav``) while still going through the shared policy.
    """
    suffix = safe_upload_suffix(upload, default=default_suffix)
    return dest_dir / f"{name}{suffix}"


class AudioConversionError(RuntimeError):
    """ffmpeg could not decode a submitted container.

    ``stderr`` is already sanitized: bounded, single-line, and stripped of the
    submitted filesystem paths, so it is safe to log or return in a task
    payload.
    """

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


_PATH_NOISE = re.compile(r"(/(?:[\w.@+-]+/)+[\w.@+-]+)")


def sanitize_ffmpeg_stderr(raw: bytes | str | None) -> str:
    """Reduce ffmpeg stderr to a bounded, path-free single line for logs."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = raw
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    tail = lines[-FFMPEG_STDERR_TAIL_LINES:]
    # ffmpeg's "Input #0, wav, from '...'" / "Output #0, wav, to '...'" lines
    # echo server paths back to the client; drop the path, keep the container.
    cleaned = _PATH_NOISE.sub("<path>", "\n".join(tail))
    cleaned = " | ".join(part for part in (seg.strip() for seg in cleaned.splitlines()) if part)
    return cleaned[:FFMPEG_STDERR_MAX_CHARS]


def convert_audio_to_wav(
    in_path: Path,
    wav_path: Path,
    *,
    timeout_s: int = 60,
    sample_rate: int = 16000,
) -> Path:
    """Decode any container into 16 kHz mono PCM16 WAV.

    Raises :class:`AudioConversionError` carrying sanitized stderr so the cause
    (unknown format, truncated header, codec missing) survives into debug logs
    instead of collapsing into a bare "conversion failed".
    """
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(in_path),
                "-f", "wav", "-acodec", "pcm_s16le",
                "-ac", "1", "-ar", str(sample_rate), str(wav_path),
            ],
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except FileNotFoundError as exc:
        raise AudioConversionError(
            "ffmpeg is not installed; cannot convert uploaded audio to wav",
            stderr=str(exc),
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioConversionError(
            f"ffmpeg conversion timed out after {timeout_s}s", stderr=sanitize_ffmpeg_stderr(exc.stderr)
        ) from exc
    stderr = sanitize_ffmpeg_stderr(result.stderr)
    if result.returncode != 0 or not wav_path.exists():
        wav_path.unlink(missing_ok=True)
        raise AudioConversionError(
            f"ffmpeg could not decode the uploaded audio (exit {result.returncode})",
            returncode=result.returncode,
            stderr=stderr,
        )
    return wav_path


def install_upload_size_guard(
    app: FastAPI,
    limits: Mapping[str, UploadPolicy] | None = None,
    *,
    slack_bytes: int = UPLOAD_ENVELOPE_SLACK_BYTES,
) -> None:
    """Refuse an oversized upload from its ``Content-Length``, before parsing.

    The per-route policy stays the authority — it caps the file while streaming
    and unlinks the partial write — but multipart parsing spools the whole body
    to a temp file first, so without this an oversized request is already on
    disk (and has already been read off the socket) by the time the policy runs.

    Only a declared ``Content-Length`` is checked: a chunked request has no
    honest length to trust and is left to the streaming cap. ``Content-Length``
    is also only a hint, so this is a fast path, never the sole defence.
    """
    route_limits = dict(limits if limits is not None else UPLOAD_ROUTE_POLICIES)

    @app.middleware("http")
    async def upload_size_guard_middleware(request: Request, call_next: Callable):
        policy = route_limits.get(request.url.path)
        declared = request.headers.get("content-length")
        if policy is not None and declared:
            try:
                declared_bytes = int(declared)
            except ValueError:
                declared_bytes = None
            if declared_bytes is not None and declared_bytes > policy.max_bytes + slack_bytes:
                return JSONResponse(
                    status_code=413,
                    content={
                        "detail": (
                            f"{policy.name.capitalize()} upload is too large: "
                            f"{declared_bytes} bytes exceeds the {policy.max_bytes} byte limit"
                        )
                    },
                )
        return await call_next(request)

from __future__ import annotations

import json
import queue
import threading
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_agent.auth.live_diarization import LiveDiarizer
from voice_agent.config import AppConfig, PathsConfig
from voice_agent.server import app as app_module
from voice_agent.server.app import create_app
from voice_agent.util.audio import write_wav

_RECV_TIMEOUT_S = 15.0


def _make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
            capture_dir=str(tmp_path / "captures"),
        )
    )


def _recv_json(ws, timeout: float = _RECV_TIMEOUT_S) -> dict:
    """Receive one JSON frame with a deadline so a regression fails, not hangs.

    Starlette's WebSocketTestSession.receive() blocks forever, which would turn
    a broken push path into a hung test run.
    """
    try:
        message = ws._send_queue.get(timeout=timeout)
    except queue.Empty:  # pragma: no cover - only on a regression
        pytest.fail(f"no websocket frame within {timeout}s")
    if isinstance(message, BaseException):
        raise message
    ws._raise_on_close(message)
    return json.loads(message["text"])


def _recv_until(ws, predicate, *, max_frames: int = 200, timeout: float = _RECV_TIMEOUT_S) -> list[dict]:
    frames: list[dict] = []
    for _ in range(max_frames):
        frame = _recv_json(ws, timeout)
        frames.append(frame)
        if predicate(frame):
            return frames
    raise AssertionError(f"predicate never matched; frames={frames}")


# --------------------------------------------------------------------------
# Per-task websocket: /meeting/ws/{task_id}
# --------------------------------------------------------------------------


def test_meeting_ws_pushes_live_progress_and_segment_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(_make_config(tmp_path))
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    with TestClient(app) as client:
        bus = app.state.events
        with client.websocket_connect("/meeting/ws/task-live") as ws:
            # Published while the subscriber is connected -> live push.
            client.portal.call(
                bus.publish,
                "meeting_progress",
                {"task_id": "task-live", "step": "transcribing", "pct": 55, "segment": 1, "total": 2},
            )
            client.portal.call(
                bus.publish,
                "meeting_segment",
                {
                    "task_id": "task-live",
                    "index": 0,
                    "total": 2,
                    "start": 0.0,
                    "end": 1.5,
                    "speaker": 1,
                    "speaker_label": "alice",
                    "transcript": "hello there",
                    "status": "done",
                    "pct": 55,
                },
            )
            client.portal.call(bus.publish, "meeting_progress", {"task_id": "task-live", "step": "done", "pct": 100})

            progress = _recv_until(ws, lambda f: f["type"] == "meeting_progress" and f["payload"]["step"] == "done")

    types = [f["type"] for f in progress]
    assert types == ["meeting_progress", "meeting_segment", "meeting_progress"]
    assert [f["payload"]["step"] for f in progress if f["type"] == "meeting_progress"] == ["transcribing", "done"]
    assert progress[0]["payload"]["pct"] == 55
    segment = progress[1]["payload"]
    assert segment["speaker_label"] == "alice"
    assert segment["transcript"] == "hello there"
    assert progress[-1]["payload"]["pct"] == 100


def test_meeting_ws_replays_history_for_late_subscriber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(_make_config(tmp_path))
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    with TestClient(app) as client:
        bus = app.state.events
        client.portal.call(bus.publish, "meeting_progress", {"task_id": "late", "step": "converting", "pct": 5})
        client.portal.call(bus.publish, "meeting_progress", {"task_id": "late", "step": "diarizing", "pct": 20})
        client.portal.call(bus.publish, "meeting_progress", {"task_id": "late", "step": "done", "pct": 100})
        with client.websocket_connect("/meeting/ws/late") as ws:
            frames = _recv_until(ws, lambda f: f["payload"].get("step") == "done")

    assert [f["payload"]["step"] for f in frames] == ["converting", "diarizing", "done"]
    assert frames[-1]["payload"]["pct"] == 100


def test_meeting_ws_filters_other_task_ids_and_other_event_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(_make_config(tmp_path))
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    with TestClient(app) as client:
        bus = app.state.events
        with client.websocket_connect("/meeting/ws/mine") as ws:
            client.portal.call(bus.publish, "meeting_progress", {"task_id": "other", "step": "diarizing", "pct": 20})
            client.portal.call(bus.publish, "stt_partial", {"session_id": "s1", "text": "unrelated"})
            client.portal.call(bus.publish, "meeting_progress", {"task_id": "mine", "step": "saving", "pct": 95})
            client.portal.call(bus.publish, "meeting_progress", {"task_id": "mine", "step": "done", "pct": 100})
            frames = _recv_until(ws, lambda f: f["payload"].get("step") == "done")

    assert [f["type"] for f in frames] == ["meeting_progress", "meeting_progress"]
    assert [f["payload"]["step"] for f in frames] == ["saving", "done"]


def test_meeting_ws_streams_error_step_then_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(_make_config(tmp_path))
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    with TestClient(app) as client:
        bus = app.state.events
        with client.websocket_connect("/meeting/ws/boom") as ws:
            client.portal.call(
                bus.publish,
                "meeting_progress",
                {"task_id": "boom", "step": "error", "error": "RuntimeError: ffmpeg conversion failed"},
            )
            frame = _recv_json(ws)
            assert frame["payload"]["error"] == "RuntimeError: ffmpeg conversion failed"
            # Server closes the stream after a terminal step.
            message = ws._send_queue.get(timeout=_RECV_TIMEOUT_S)
            assert message["type"] == "websocket.close"


# --------------------------------------------------------------------------
# End-to-end: /meeting/process publishes progress + segment events live
# --------------------------------------------------------------------------


def _stub_meeting_pipeline(monkeypatch: pytest.MonkeyPatch, *, slow_transcribe: threading.Event | None = None) -> None:
    """Replace the heavy meeting stages with deterministic fakes."""
    sr = 16000
    n = sr * 3
    samples = (0.4 * np.sin(2 * np.pi * 220.0 * np.arange(n) / sr)).astype(np.float32)

    def fake_convert(in_path: Path, wav_path: Path) -> None:
        write_wav(wav_path, samples, sr)

    segments = [
        {"start": 0.0, "end": 1.4, "speaker": 0, "cluster_confidence": 0.91},
        {"start": 1.4, "end": 2.8, "speaker": 1, "cluster_confidence": 0.87},
    ]

    def fake_diarize(audio, sample_rate, max_speakers=None):
        return [dict(s) for s in segments]

    def fake_refine(chunk, sample_rate, stt_config):
        if slow_transcribe is not None:
            # Blocks the worker thread: if the event loop were blocked too, the
            # progress frame below could never be delivered. Must outlast the
            # receive deadline so a blocked loop fails instead of passing.
            slow_transcribe.wait(30)
        return f"words-{int(len(chunk)) % 97}"

    monkeypatch.setattr(app_module, "_convert_audio_to_wav", fake_convert)
    monkeypatch.setattr(app_module, "diarize", fake_diarize)
    monkeypatch.setattr(app_module, "refine_transcript", fake_refine)


def test_meeting_process_streams_progress_over_websocket(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    release = threading.Event()
    _stub_meeting_pipeline(monkeypatch, slow_transcribe=release)

    app = create_app(_make_config(tmp_path))
    with TestClient(app) as client:
        with client.websocket_connect("/events") as ws:
            r = client.post(
                "/meeting/process",
                files={"audio": ("meeting.wav", b"RIFFfake", "audio/wav")},
                data={"summarize": "false"},
            )
            assert r.status_code == 200
            task_id = r.json()["task_id"]

            frames: list[dict] = []
            # Progress must arrive while the pipeline is still working, not all
            # at once after it finishes.
            frames += _recv_until(ws, lambda f: f["type"] == "meeting_progress" and f["payload"].get("step") == "transcribing")
            assert not release.is_set()
            release.set()

            frames += _recv_until(
                ws,
                lambda f: f["type"] == "meeting_progress"
                and f["payload"].get("task_id") == task_id
                and f["payload"].get("step") == "done",
                max_frames=400,
            )

        task_frames = [
            f for f in frames
            if f["payload"].get("task_id") == task_id and f["type"] in ("meeting_progress", "meeting_speakers", "meeting_segment")
        ]
        steps = [f["payload"]["step"] for f in task_frames if f["type"] == "meeting_progress"]
        assert steps == ["converting", "diarizing", "identifying", "transcribing", "transcribing", "done"]
        assert [f["payload"]["pct"] for f in task_frames if f["type"] == "meeting_progress"] == [5, 20, 35, 40, 65, 100]

        speakers = [f for f in task_frames if f["type"] == "meeting_speakers"]
        assert speakers and speakers[0]["payload"]["num_speakers"] == 2
        assert [s["speaker_label"] for s in speakers[0]["payload"]["segments"]] == ["Speaker 1", "Speaker 2"]

        segment_frames = [f for f in task_frames if f["type"] == "meeting_segment"]
        assert [s["payload"]["speaker_label"] for s in segment_frames] == ["Speaker 1", "Speaker 2"]
        assert [s["payload"]["index"] for s in segment_frames] == [0, 1]
        assert all(s["payload"]["transcript"] for s in segment_frames)

        # The polling contract is untouched.
        status = client.get(f"/meeting/status/{task_id}").json()
        assert status["status"] == "completed"
        assert status["progress_pct"] == 100
        assert status["step"] == "done"
        assert status["result"]["num_speakers"] == 2
        assert len(status["result"]["segments"]) == 2


def test_meeting_process_error_publishes_terminal_error_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    _stub_meeting_pipeline(monkeypatch)

    def boom(audio, sample_rate, max_speakers=None):
        raise RuntimeError("diarize exploded")

    monkeypatch.setattr(app_module, "diarize", boom)

    app = create_app(_make_config(tmp_path))
    with TestClient(app) as client:
        with client.websocket_connect("/events") as ws:
            r = client.post(
                "/meeting/process",
                files={"audio": ("meeting.wav", b"RIFFfake", "audio/wav")},
                data={"summarize": "false"},
            )
            task_id = r.json()["task_id"]
            _recv_until(
                ws,
                lambda f: f["type"] == "meeting_progress"
                and f["payload"].get("task_id") == task_id
                and f["payload"].get("step") == "error",
            )
        status = client.get(f"/meeting/status/{task_id}").json()
        assert status["status"] == "error"
        assert "diarize exploded" in status["error"]


# --------------------------------------------------------------------------
# Live diarization over websocket: /meeting/live-diarize
# --------------------------------------------------------------------------


class _StubDiarizer:
    def __init__(self) -> None:
        self.finished = False

    def accept(self, pcm: bytes | np.ndarray) -> list[dict]:
        n = len(pcm) // 2 if isinstance(pcm, (bytes, bytearray, memoryview)) else len(pcm)
        if n < 1000:
            return []
        return [{"start": 0.0, "end": 1.0, "speaker": 0, "speaker_label": "Speaker 1", "confidence": 0.8}]

    def finish(self) -> list[dict]:
        self.finished = True
        return [{"start": 1.0, "end": 2.0, "speaker": 1, "speaker_label": "Speaker 2", "confidence": None}]


def test_live_diarize_ws_streams_segments_then_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    app = create_app(_make_config(tmp_path))
    stub = _StubDiarizer()
    app.state.live_diarizer_factory = lambda config: stub

    with TestClient(app) as client:
        with client.websocket_connect("/meeting/live-diarize") as ws:
            ws.send_bytes(np.zeros(2000, dtype=np.int16).tobytes())
            first = _recv_json(ws)
            assert first["type"] == "segment"
            assert first["payload"]["speaker_label"] == "Speaker 1"
            ws.send_text(json.dumps({"type": "finish"}))
            second = _recv_json(ws)
            done = _recv_json(ws)

    assert second["payload"]["speaker_label"] == "Speaker 2"
    assert done["type"] == "done"
    assert [s["speaker_label"] for s in done["payload"]["segments"]] == ["Speaker 1", "Speaker 2"]
    assert stub.finished is True


def test_live_diarizer_assigns_stable_speaker_labels() -> None:
    """Two well-separated voices -> two clusters, labelled in first-seen order."""
    sr = 16000
    vector_a = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    vector_b = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)

    def embedder(chunk: np.ndarray, sample_rate: int) -> np.ndarray:
        return vector_a if float(np.mean(chunk)) >= 0 else vector_b

    diarizer = LiveDiarizer(
        sample_rate=sr,
        window_s=1.0,
        hop_s=1.0,
        embedder=embedder,
        vad=lambda chunk, sample_rate: True,
        new_speaker_threshold=0.7,
    )

    def pcm(value: float, seconds: float) -> bytes:
        n = int(seconds * sr)
        return (np.full(n, value, dtype=np.float32) * 32767).astype(np.int16).tobytes()

    events: list[dict] = []
    events += diarizer.accept(pcm(0.4, 3.0))
    events += diarizer.accept(pcm(-0.4, 3.0))
    events += diarizer.finish()

    assert [e["speaker"] for e in events] == [0, 1]
    assert [e["speaker_label"] for e in events] == ["Speaker 1", "Speaker 2"]
    assert events[0]["end"] == events[1]["start"]
    assert events[-1]["end"] > events[-1]["start"]
    assert diarizer.num_speakers == 2
    assert len(diarizer.segments()) == 2


def test_live_diarizer_uses_registry_labels() -> None:
    sr = 16000
    vector = np.array([1.0, 0.0], dtype=np.float32)
    diarizer = LiveDiarizer(
        sample_rate=sr,
        window_s=1.0,
        hop_s=1.0,
        embedder=lambda chunk, sample_rate: vector,
        vad=lambda chunk, sample_rate: True,
        speaker_labels={0: "scott"},
    )
    n = int(1.0 * sr)
    events = diarizer.accept((np.full(n, 0.4) * 32767).astype(np.int16).tobytes())
    events += diarizer.accept((np.full(n, 0.4) * 32767).astype(np.int16).tobytes())
    events += diarizer.finish()
    assert [e["speaker_label"] for e in events] == ["scott"]


def test_console_pages_wire_meeting_websocket(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    with TestClient(app) as client:
        spa = client.get("/").text
        legacy = client.get("/legacy").text
    for html in (spa, legacy):
        assert "/meeting/ws/" in html
        assert "watchMeetingTask" in html
        assert "meeting_segment" in html

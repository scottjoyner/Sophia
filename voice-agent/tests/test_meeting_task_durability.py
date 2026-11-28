"""Durability of meeting task state (reliability plan §2 / P1.1).

The SQLite store already carried task progress across restarts; what it did not
carry was a bound on how many records survive, or what happens to a task whose
worker died with the process. These tests pin both, plus the fact that the
staged upload is on disk *before* the task is queued.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_agent.config import AppConfig, PathsConfig
from voice_agent.server import app as app_module
from voice_agent.server import meeting_task_store as store_module
from voice_agent.server.app import create_app
from voice_agent.server.meeting_task_store import (
    ACTIVE_STATUSES,
    INTERRUPTED_ERROR,
    MeetingTaskStore,
)
from voice_agent.util.audio import write_wav
from voice_agent.util.db import Database

# --------------------------------------------------------------------------
# Store level: TTL, max retained count, pruning
# --------------------------------------------------------------------------


def _store(tmp_path: Path, name: str = "tasks.sqlite", **kwargs) -> MeetingTaskStore:
    return MeetingTaskStore(Database(tmp_path / name), staged_root=tmp_path / "tmp", **kwargs)


class _Clock:
    """Controllable ``_now_ms`` so TTL behaviour is tested without sleeping.

    Real sleeps make these tests load-sensitive: with a 50 ms TTL a 20 ms sleep
    overshoots on a busy machine, the record expires mid-test, and the assertion
    fails intermittently rather than deterministically.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, start_ms: int = 1_700_000_000_000) -> None:
        self.now_ms = start_ms
        monkeypatch.setattr(store_module, "_now_ms", lambda: self.now_ms)

    def advance(self, ms: int) -> None:
        self.now_ms += ms


def test_record_carries_created_updated_and_expiry(tmp_path: Path) -> None:
    store = _store(tmp_path, ttl_ms=60_000)
    before = int(time.time() * 1000)
    store.create("t1")
    rec = store.get("t1")
    assert rec["status"] == "queued"
    assert rec["created_at_ms"] is not None and rec["created_at_ms"] >= before
    assert rec["expires_at_ms"] == rec["created_at_ms"] + 60_000
    assert rec["updated_at_ms"] >= rec["created_at_ms"]


def test_ttl_expires_record_and_removes_row(tmp_path: Path, monkeypatch) -> None:
    clock = _Clock(monkeypatch)
    store = _store(tmp_path, ttl_ms=50)
    store.create("gone")
    clock.advance(60)
    assert store.get("gone") is None
    # The read also reclaims the row, so the table cannot grow unbounded.
    counts = store.counts()
    assert counts["total"] == 0
    assert counts["expired"] == 0


def test_record_is_visible_before_ttl(tmp_path: Path, monkeypatch) -> None:
    clock = _Clock(monkeypatch)
    store = _store(tmp_path, ttl_ms=50)
    store.create("live")
    clock.advance(49)
    assert store.get("live") is not None


def test_update_slides_expiry_forward(tmp_path: Path, monkeypatch) -> None:
    clock = _Clock(monkeypatch)
    store = _store(tmp_path, ttl_ms=50)
    store.create("t1")
    first = store.get("t1")["expires_at_ms"]
    clock.advance(20)
    store.update("t1", "processing", "diarizing", 20)
    assert store.get("t1")["expires_at_ms"] > first


def test_prune_drops_expired_rows(tmp_path: Path) -> None:
    store = _store(tmp_path, ttl_ms=60_000)
    store.create("a")
    store.create("b")
    _force_expire(tmp_path / "tasks.sqlite", "a")

    pruned = store.prune()

    assert pruned["expired"] == 1
    assert store.get("a") is None
    assert store.get("b")["status"] == "queued"


def _force_expire(path: Path, task_id: str) -> None:
    """Age one record past its TTL through a second connection."""
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE meeting_tasks SET expires_at_ms = ? WHERE task_id = ?",
        (int(time.time() * 1000) - 1, task_id),
    )
    conn.commit()
    conn.close()


def test_prune_enforces_max_retained_oldest_first(tmp_path: Path) -> None:
    store = _store(tmp_path, max_retained=3)
    for i in range(6):
        store.create(f"t{i}")
        store.update(f"t{i}", "completed", "done", 100, result={"i": i})
        time.sleep(0.002)
    assert store.prune()["overflow"] == 3
    live = {rec["task_id"] for rec in store.list_recent(limit=50)}
    assert live == {"t3", "t4", "t5"}
    assert store.get("t0") is None


def test_prune_never_evicts_in_flight_tasks(tmp_path: Path) -> None:
    store = _store(tmp_path, max_retained=2)
    store.create("live")
    store.update("live", "processing", "transcribing segment 1/9", 45)
    for i in range(5):
        store.create(f"done{i}")
        store.update(f"done{i}", "completed", "done", 100, result={})
        time.sleep(0.002)
    store.prune()
    assert store.get("live")["status"] == "processing"
    assert store.counts()["active"] == 1


def test_summary_reports_retention_and_health(tmp_path: Path) -> None:
    store = _store(tmp_path, max_retained=1)
    store.create("a")
    store.update("a", "completed", "done", 100, result={})
    store.create("b")
    store.update("b", "processing", "transcribing", 45)
    summary = store.summary()
    assert summary["max_retained"] == 1
    assert summary["ttl_ms"] == store.ttl_ms
    assert summary["counts"]["active"] == 1
    assert summary["healthy"] is False


# --------------------------------------------------------------------------
# Store level: restart recovery
# --------------------------------------------------------------------------


def test_recover_marks_in_flight_tasks_interrupted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create("live")
    store.update("live", "processing", "diarizing speakers", 20)
    store.create("finished")
    store.update("finished", "completed", "done", 100, result={"meeting_id": "m1"})

    report = store.recover()

    assert report["interrupted"] == 1
    rec = store.get("live")
    assert rec["status"] == "interrupted"
    assert rec["step"] == "interrupted"
    assert rec["error"] == INTERRUPTED_ERROR
    # A terminal task from the previous process is untouched.
    assert store.get("finished")["status"] == "completed"


def test_recover_deletes_orphaned_staged_upload(tmp_path: Path) -> None:
    staged_root = tmp_path / "tmp"
    staged_root.mkdir(parents=True)
    orphan = staged_root / "meeting_dead_upload.webm"
    orphan.write_bytes(b"partial audio")
    store = _store(tmp_path)
    store.create("dead", input_path=orphan)
    store.update("dead", "processing", "converting audio", 5)

    report = store.recover()

    assert report["staged_uploads_removed"] == 1
    assert not orphan.exists()


def test_recover_refuses_to_delete_outside_staging_root(tmp_path: Path) -> None:
    precious = tmp_path / "results.sqlite"
    precious.write_bytes(b"do not delete")
    store = _store(tmp_path)
    store.create("evil", input_path=precious)
    store.update("evil", "processing", "diarizing", 20)

    report = store.recover()

    assert report["staged_uploads_removed"] == 0
    assert precious.read_bytes() == b"do not delete"


def test_recover_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.create("live")
    store.update("live", "processing", "diarizing", 20)
    store.recover()
    assert store.recover()["interrupted"] == 0
    assert store.get("live")["status"] == "interrupted"


# --------------------------------------------------------------------------
# Store level: schema migration from the pre-TTL table
# --------------------------------------------------------------------------


def test_migrates_legacy_table_without_losing_rows(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite"
    recent_ms = int(time.time() * 1000)
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE meeting_tasks (
            task_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            step TEXT NOT NULL,
            progress_pct INTEGER NOT NULL,
            result_json TEXT,
            error TEXT,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO meeting_tasks VALUES ('old', 'completed', 'done', 100, '{\"meeting_id\": \"m1\"}', NULL, ?)",
        (recent_ms,),
    )
    conn.commit()
    conn.close()

    store = MeetingTaskStore(Database(path), ttl_ms=60_000)

    rec = store.get("old")
    assert rec["status"] == "completed"
    assert rec["result"] == {"meeting_id": "m1"}
    # A pre-TTL row inherits a full TTL from its last update instead of being
    # deleted or kept forever.
    assert rec["created_at_ms"] == recent_ms
    assert rec["expires_at_ms"] == recent_ms + 60_000
    # New columns exist and are writable on the migrated table.
    store.create("fresh")
    store.update("fresh", "processing", "diarizing", 20)
    assert store.get("fresh")["status"] == "processing"


# --------------------------------------------------------------------------
# App level: durability, recovery, retention config
# --------------------------------------------------------------------------


def _config(tmp_path: Path, **runtime) -> AppConfig:
    config = AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
            capture_dir=str(tmp_path / "captures"),
        )
    )
    if runtime:
        config.runtime = config.runtime.model_copy(update=runtime)
    return config


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **runtime) -> TestClient:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    return TestClient(create_app(_config(tmp_path, **runtime)))


def test_task_status_survives_restart(tmp_path, monkeypatch) -> None:
    """A completed task is still fetchable by id from a brand new process."""
    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("survivor")
        tasks.update("survivor", "completed", "done", 100, result={"meeting_id": "m9"})

    with _client(tmp_path, monkeypatch) as restarted:
        rec = restarted.get("/meeting/status/survivor")
        assert rec.status_code == 200
        body = rec.json()
        assert body["status"] == "completed"
        assert body["progress_pct"] == 100
        assert body["result"]["meeting_id"] == "m9"


def test_restart_reconciles_in_flight_task(tmp_path, monkeypatch) -> None:
    staged_root = tmp_path / "runs" / "tmp"
    staged_root.mkdir(parents=True)
    orphan = staged_root / "meeting_zombie_upload.webm"
    orphan.write_bytes(b"half a meeting")

    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("zombie", input_path=orphan)
        tasks.update("zombie", "processing", "diarizing speakers", 20)

    with _client(tmp_path, monkeypatch) as restarted:
        report = restarted.app.state.meeting_task_recovery
        assert report["interrupted"] == 1
        assert report["staged_uploads_removed"] == 1
        body = restarted.get("/meeting/status/zombie").json()
        assert body["status"] == "interrupted"
        assert "restarted" in body["error"]

    assert not orphan.exists()


def test_ttl_config_expires_tasks_across_restart(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        client.app.state.meeting_tasks.create("ephemeral")
    with _client(tmp_path, monkeypatch, meeting_task_ttl_hours=0.0) as restarted:
        assert restarted.app.state.meeting_tasks.summary()["counts"]["total"] == 0
        assert restarted.get("/meeting/status/ephemeral").status_code == 404


def test_max_retained_config_bounds_the_table(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, meeting_task_max_retained=2) as client:
        tasks = client.app.state.meeting_tasks
        for i in range(5):
            tasks.create(f"t{i}")
            tasks.update(f"t{i}", "completed", "done", 100, result={"i": i})
            time.sleep(0.002)
        tasks.prune()
        body = client.get("/meeting/tasks").json()
        assert body["max_retained"] == 2
        assert body["counts"]["total"] == 2

    with _client(tmp_path, monkeypatch, meeting_task_max_retained=2) as restarted:
        assert restarted.app.state.meeting_task_recovery["pruned"]["overflow"] == 0
        assert restarted.app.state.meeting_tasks.summary()["counts"]["total"] == 2


def test_meeting_process_streams_upload_to_disk_before_queueing(tmp_path, monkeypatch) -> None:
    """The staged file exists, complete, at the moment the worker starts."""
    observed: dict = {}

    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        observed["task_id"] = task_id
        observed["exists"] = Path(input_path).exists()
        observed["bytes"] = Path(input_path).read_bytes()
        observed["suffix"] = Path(input_path).suffix
        meeting_tasks.update(task_id, "completed", "done", 100, result={"ok": True})

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    payload = b"RIFF" + b"\x00" * 2048
    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/meeting/process",
            files={"audio": ("standup.m4a", payload, "audio/mp4")},
            data={"summarize": "false"},
        )
        assert r.status_code == 200
        task_id = r.json()["task_id"]

    assert observed["task_id"] == task_id
    assert observed["exists"] is True
    assert observed["bytes"] == payload
    assert observed["suffix"] == ".m4a"


def test_meeting_process_removes_staged_upload_after_completion(tmp_path, monkeypatch) -> None:
    tmp_root = tmp_path / "runs" / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)

    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        assert Path(input_path).exists()
        meeting_tasks.update(task_id, "completed", "done", 100, result={"ok": True})
        Path(input_path).unlink(missing_ok=True)

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/meeting/process",
            files={"audio": ("standup.wav", b"RIFF" + b"\x00" * 512, "audio/wav")},
        )
        assert r.status_code == 200
        assert list(tmp_root.iterdir()) == []


def test_meeting_process_cleans_staged_upload_when_conversion_fails(tmp_path, monkeypatch) -> None:
    tmp_root = tmp_path / "runs" / "tmp"

    def boom(in_path: Path, wav_path: Path) -> None:
        raise app_module.AudioConversionError("ffmpeg could not decode the uploaded audio", returncode=1, stderr="Invalid data")

    monkeypatch.setattr(app_module, "_convert_audio_to_wav", boom)

    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/meeting/process",
            files={"audio": ("standup.webm", b"not really webm", "audio/webm")},
            data={"summarize": "false"},
        )
        task_id = r.json()["task_id"]
        _wait_for_terminal(client, task_id)

        status = client.get(f"/meeting/status/{task_id}").json()
        assert status["status"] == "error"
        assert "ffmpeg could not decode" in status["error"]
        assert "Invalid data" in status["error"]
        assert list(tmp_root.iterdir()) == []


def test_meeting_process_reports_short_audio_as_user_error(tmp_path, monkeypatch) -> None:
    tmp_root = tmp_path / "runs" / "tmp"
    short = tmp_path / "short.wav"
    write_wav(short, np.zeros(1600, dtype=np.float32), 16000)  # 0.1s

    monkeypatch.setattr(
        app_module,
        "_convert_audio_to_wav",
        lambda in_path, wav_path: write_wav(Path(wav_path), np.zeros(1600, dtype=np.float32), 16000),
    )

    with _client(tmp_path, monkeypatch) as client:
        r = client.post(
            "/meeting/process",
            files={"audio": ("short.wav", short.read_bytes(), "audio/wav")},
            data={"summarize": "false"},
        )
        task_id = r.json()["task_id"]
        _wait_for_terminal(client, task_id)
        status = client.get(f"/meeting/status/{task_id}").json()

    assert status["status"] == "error"
    assert "too short" in status["error"]
    assert "HTTPException" not in status["error"]
    assert list(tmp_root.iterdir()) == []


def _wait_for_terminal(client: TestClient, task_id: str, *, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(f"/meeting/status/{task_id}").json()
        if body["status"] in {"completed", "error", "interrupted"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} never reached a terminal state")


def test_active_statuses_match_non_terminal_tasks() -> None:
    assert set(ACTIVE_STATUSES) == {"queued", "processing"}


# --------------------------------------------------------------------------
# Recovery for a client that comes back after the fact (browser refresh)
# --------------------------------------------------------------------------


def test_meeting_ws_settles_immediately_for_an_interrupted_task(tmp_path, monkeypatch) -> None:
    """A tab that refreshes mid-meeting must not watch a task that is over.

    Recovery marks the task ``interrupted`` but the event bus died with the
    process, so there is no terminal event to replay. The websocket answers from
    the durable record instead of holding the socket open on keepalives.
    """
    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("abandoned")
        tasks.update("abandoned", "processing", "transcribing segment 2/9", 45)
        # Stand in for startup recovery, which is what a real restart does.
        tasks._store.recover()

        with client.websocket_connect("/meeting/ws/abandoned") as ws:
            frame = json.loads(ws.receive_text())

    assert frame["type"] == "meeting_progress"
    assert frame["payload"]["status"] == "interrupted"
    assert frame["payload"]["step"] == "error"
    assert INTERRUPTED_ERROR in frame["payload"]["error"]


def test_meeting_ws_settles_immediately_for_a_completed_task(tmp_path, monkeypatch) -> None:
    """A refresh *after* success still renders the result rather than hanging."""
    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("done-already")
        tasks.update("done-already", "completed", "done", 100, result={"meeting_id": "m3"})

        with client.websocket_connect("/meeting/ws/done-already") as ws:
            frame = json.loads(ws.receive_text())
        # The socket is closed after the terminal frame, not left hanging.
        assert client.get("/meeting/status/done-already").json()["result"]["meeting_id"] == "m3"

    assert frame["type"] == "meeting_progress"
    assert frame["payload"]["status"] == "completed"
    assert frame["payload"]["step"] == "done"


def test_meeting_ws_still_streams_events_for_an_unknown_task(tmp_path, monkeypatch) -> None:
    """An unknown id is not assumed finished: the bus stays authoritative."""
    app = create_app(_config(tmp_path))
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    with TestClient(app) as client:
        bus = app.state.events
        with client.websocket_connect("/meeting/ws/never-queued") as ws:
            client.portal.call(
                bus.publish,
                "meeting_progress",
                {"task_id": "never-queued", "step": "diarizing speakers", "pct": 20},
            )
            assert json.loads(ws.receive_text())["payload"]["pct"] == 20


def test_console_pages_remember_the_task_id_for_recovery(tmp_path, monkeypatch) -> None:
    """Both UIs persist the task id and re-attach, so a refresh is recoverable."""
    with _client(tmp_path, monkeypatch) as client:
        spa = client.get("/").text
        legacy = client.get("/legacy").text
    for html in (spa, legacy):
        assert "sophia_meeting_task_id" in html          # the durable handle
        assert "rememberMeetingTask" in html
        assert "resumeMeetingTask" in html
        # A settled status ends the watch instead of polling forever.
        assert "meetingTaskActive" in html

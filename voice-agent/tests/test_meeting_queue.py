"""Bounded meeting worker queue (reliability plan §2 / P1.2).

``/meeting/process`` used to spawn an ``asyncio.create_task`` per request with no
cap, so a burst of uploads meant N concurrent diarization + whisper jobs on a
CPU-only box. These tests pin admission control instead: a cap on running jobs, a
cap on the waiting room, an honest 429 with ``Retry-After`` when both are full, no
staged bytes left behind by a rejected request, and no slot that outlives the job
it was taken for.

Everything here is deterministic. No test sleeps in order to "be busy": busy is
simulated by admitting real jobs that park on an ``asyncio.Event`` (see
:class:`_ParkedMeetings`), threads race admissions against a ``threading.Barrier``,
and a request rejected *after* its upload is produced by filling the queue from
inside the upload itself.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from voice_agent.config import AppConfig, PathsConfig
from voice_agent.server import app as app_module
from voice_agent.server.app import (
    DEFAULT_MEETING_MAX_CONCURRENCY,
    DEFAULT_MEETING_MAX_QUEUE,
    MEETING_QUEUE_FULL_DETAIL,
    MEETING_QUEUE_FULL_ERROR,
    MeetingJobQueue,
    MeetingQueueFull,
    create_app,
)

TERMINAL_STATUSES = {"completed", "error", "interrupted"}
WAV_BYTES = b"RIFF" + b"\x00" * 512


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


def _post(client: TestClient, name: str = "standup.wav", payload: bytes = WAV_BYTES):
    return client.post(
        "/meeting/process",
        files={"audio": (name, payload, "audio/wav")},
        data={"summarize": "false"},
    )


def _staged(tmp_path: Path) -> list[Path]:
    root = tmp_path / "runs" / "tmp"
    return sorted(root.iterdir()) if root.exists() else []


def _wait_for(predicate, *, timeout: float = 10.0) -> None:
    """Bounded wait for a state change; never used to fake a busy pipeline."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition never became true")


async def _wait_for_async(predicate, *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.005)


def _wait_for_terminal(client: TestClient, task_id: str) -> dict:
    deadline = time.time() + 10.0
    while time.time() < deadline:
        body = client.get(f"/meeting/status/{task_id}").json()
        if body["status"] in TERMINAL_STATUSES:
            return body
        time.sleep(0.005)
    raise AssertionError(f"task {task_id} never reached a terminal state")


class _ParkedMeetings:
    """Holds admission slots with real queue jobs parked on asyncio events.

    Admission goes through the same ``submit`` the route uses, on the app's own
    loop (``client.portal``), so the counters are exercised exactly as in
    production. Nothing here sleeps: the jobs wait on events, and the test learns
    they are running from the queue's own depth snapshot.
    """

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.queue: MeetingJobQueue = client.app.state.meeting_queue
        self._gates: list[asyncio.Event] = []
        self._released = False

    async def _park(self) -> None:
        gate = asyncio.Event()
        if self._released:
            gate.set()
        self._gates.append(gate)
        await gate.wait()

    def fill(self, *, running: int | None = None, waiting: int | None = None) -> _ParkedMeetings:
        """Submit parked jobs until the queue holds ``running`` + ``waiting``."""
        running = self.queue.max_concurrency if running is None else running
        waiting = self.queue.max_queue if waiting is None else waiting
        task_ids = [f"parked-{i}" for i in range(running + waiting)]

        async def _submit_all() -> None:
            for task_id in task_ids:
                self.queue.submit(task_id, self._park)

        self.client.portal.call(_submit_all)
        # Barrier: every job that could start has started and is parked.
        _wait_for(lambda: len(self._gates) >= running)
        return self

    def release(self) -> None:
        """Let every parked job finish, including ones promoted from the queue."""
        self._released = True

        async def _open_all() -> None:
            for gate in self._gates:
                gate.set()

        self.client.portal.call(_open_all)
        _wait_for(lambda: self.queue.snapshot()["in_flight"] == 0 and self.queue.snapshot()["queued"] == 0)


# --------------------------------------------------------------------------
# Queue accounting
# --------------------------------------------------------------------------


def test_defaults_are_serial_with_a_small_waiting_room() -> None:
    queue = MeetingJobQueue()

    assert queue.max_concurrency == DEFAULT_MEETING_MAX_CONCURRENCY == 1
    assert queue.max_queue == DEFAULT_MEETING_MAX_QUEUE == 2
    assert queue.capacity == 3
    assert queue.saturated() is False


def test_limits_are_clamped_rather_than_crashing_the_process() -> None:
    """A typo'd env var must not stop the voice agent from booting."""

    queue = MeetingJobQueue(max_concurrency=0, max_queue=-5, retry_after_seconds=0)

    assert queue.max_concurrency == 1
    assert queue.max_queue == 0
    assert queue.retry_after_seconds == 1
    assert queue.capacity == 1


async def test_admission_stops_at_concurrency_plus_queue() -> None:
    queue = MeetingJobQueue(max_concurrency=2, max_queue=1)
    gate = asyncio.Event()

    async def job():
        await gate.wait()

    assert queue.submit("a", job) == "running"
    assert queue.submit("b", job) == "running"
    assert queue.submit("c", job) == "queued"
    # A queued job holds no worker slot: that is the whole point of the split.
    snapshot = queue.snapshot()
    assert (snapshot["in_flight"], snapshot["queued"]) == (2, 1)
    assert queue.saturated() is True

    with pytest.raises(MeetingQueueFull) as excinfo:
        queue.submit("d", job)

    assert excinfo.value.retry_after_seconds == queue.retry_after_seconds
    assert MEETING_QUEUE_FULL_DETAIL.format(**excinfo.value.snapshot) in str(excinfo.value)
    assert queue.snapshot()["rejected"] == 1

    gate.set()


async def test_queued_job_starts_when_a_slot_frees() -> None:
    queue = MeetingJobQueue(max_concurrency=1, max_queue=1)
    started: list[str] = []
    first_gate = asyncio.Event()

    def factory_for(name: str, gate: asyncio.Event | None = None):
        async def job():
            started.append(name)
            if gate is not None:
                await gate.wait()

        return job

    assert queue.submit("first", factory_for("first", first_gate)) == "running"
    assert queue.submit("second", factory_for("second")) == "queued"
    await _wait_for_async(lambda: started == ["first"])
    assert queue.snapshot()["in_flight"] == 1

    first_gate.set()

    await _wait_for_async(lambda: started == ["first", "second"])
    await _wait_for_async(lambda: queue.snapshot()["in_flight"] == 0)
    assert queue.snapshot()["queued"] == 0


async def test_duplicate_submit_is_refused_instead_of_double_booking() -> None:
    queue = MeetingJobQueue(max_concurrency=2, max_queue=2)
    gate = asyncio.Event()

    async def job():
        await gate.wait()

    assert queue.submit("same", job) == "running"
    with pytest.raises(MeetingQueueFull):
        queue.submit("same", job)

    gate.set()


async def test_release_is_idempotent() -> None:
    """A cancelled job whose ``finally`` runs after an explicit release must not
    free somebody else's slot."""

    queue = MeetingJobQueue(max_concurrency=1, max_queue=1)
    gate = asyncio.Event()

    async def job():
        await gate.wait()

    queue.submit("a", job)
    assert queue.submit("b", job) == "queued"

    queue.release("a")  # promotes "b" into the freed slot
    queue.release("a")  # a late release from "a" must not evict "b"

    assert queue.snapshot()["in_flight"] == 1
    gate.set()
    await _wait_for_async(lambda: queue.snapshot()["in_flight"] == 0)


async def test_slot_is_released_after_a_failed_job() -> None:
    failures: list[tuple[str, str]] = []
    queue = MeetingJobQueue(
        max_concurrency=1,
        max_queue=0,
        on_job_failure=lambda task_id, exc: failures.append((task_id, type(exc).__name__)),
    )

    async def boom():
        raise RuntimeError("diarize exploded")

    assert queue.submit("t1", boom) == "running"
    await _wait_for_async(lambda: bool(failures))

    assert failures == [("t1", "RuntimeError")]
    assert queue.snapshot()["in_flight"] == 0
    assert queue.saturated() is False


async def test_slot_is_released_after_a_cancelled_job() -> None:
    """Shutdown (or a client-side abort) must not burn a slot forever."""

    started = asyncio.Event()
    queue = MeetingJobQueue(max_concurrency=1, max_queue=1)

    async def forever():
        started.set()
        await asyncio.Event().wait()

    queue.submit("t1", forever)
    await started.wait()
    assert queue.snapshot()["in_flight"] == 1

    report = await queue.aclose()

    assert report == {"cancelled": 1, "dropped": 0}
    assert queue.snapshot()["in_flight"] == 0
    assert queue.saturated() is False


async def test_aclose_drops_jobs_that_never_started() -> None:
    queue = MeetingJobQueue(max_concurrency=1, max_queue=1)
    running = asyncio.Event()

    async def forever():
        running.set()
        await asyncio.Event().wait()

    async def never_started():  # pragma: no cover - must not run
        pytest.fail("a dropped job must not be started")

    queue.submit("t1", forever)
    await running.wait()
    assert queue.submit("t2", never_started) == "queued"

    report = await queue.aclose()

    assert report == {"cancelled": 1, "dropped": 1}
    assert queue.snapshot()["in_flight"] == 0
    assert queue.snapshot()["queued"] == 0
    assert queue.saturated() is False


def test_spawn_on_a_closed_loop_releases_the_slot() -> None:
    """A loop that stopped before its job could start must not wedge the queue."""

    queue = MeetingJobQueue(max_concurrency=1, max_queue=0)
    dead_loop = asyncio.new_event_loop()
    entry = app_module._QueuedMeeting("t1", _noop_job, dead_loop, threading.get_ident())
    dead_loop.close()

    async def admit_then_spawn() -> None:
        queue._inflight.add("t1")
        queue._spawn(entry)

    asyncio.run(admit_then_spawn())

    assert queue.snapshot()["in_flight"] == 0
    assert queue.saturated() is False


async def _noop_job() -> None:
    return None


async def _park_forever() -> None:
    """A job that never finishes, so its slot can never be recycled."""
    await asyncio.Event().wait()


def test_admission_bound_holds_when_threads_race() -> None:
    """The counters are shared state, so the bound must hold across event loops."""

    queue = MeetingJobQueue(max_concurrency=2, max_queue=1)
    threads = 8
    admitted: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(threads)
    loops: list[asyncio.AbstractEventLoop] = []

    async def try_submit(task_id: str) -> bool:
        try:
            queue.submit(task_id, _park_forever)
        except MeetingQueueFull:
            return False
        return True

    def contend(index: int) -> None:
        # Each contender runs on its own loop, which is the multi-worker shape.
        # The loop is left open so no contender's job finishes early and hands
        # its slot to somebody else: this measures admission, not throughput.
        loop = asyncio.new_event_loop()
        with lock:
            loops.append(loop)
        barrier.wait()
        accepted = loop.run_until_complete(try_submit(f"racer-{index}"))
        if accepted:
            with lock:
                admitted.append(f"racer-{index}")

    workers = [threading.Thread(target=contend, args=(i,)) for i in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert len(admitted) == queue.capacity
    snapshot = queue.snapshot()
    assert snapshot["in_flight"] + snapshot["queued"] == queue.capacity
    assert snapshot["saturated"] is True

    for loop in loops:
        for pending in asyncio.all_tasks(loop):
            pending.cancel()
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()


def test_durable_active_count_bounds_a_second_worker_process() -> None:
    """Sibling processes share the task table, so the shared view also caps."""

    queue = MeetingJobQueue(max_concurrency=1, max_queue=1, durable_active=lambda: 0)

    async def job():  # pragma: no cover - released immediately below
        return None

    assert queue.saturated() is False
    # Another process now owns the remaining slot.
    queue.durable_active = lambda: queue.capacity

    assert queue.saturated() is True
    with pytest.raises(MeetingQueueFull):
        queue.submit("mine", job)
    assert queue.snapshot()["durable_active"] == queue.capacity


def test_durable_probe_failure_admits_rather_than_wedges_uploads() -> None:
    def broken() -> int:
        raise RuntimeError("results.sqlite is locked")

    queue = MeetingJobQueue(durable_active=broken)

    assert queue.saturated() is False
    assert queue.snapshot()["durable_active"] == 0


# --------------------------------------------------------------------------
# Route behaviour: 429, Retry-After, no leaked disk
# --------------------------------------------------------------------------


def test_saturated_queue_rejects_with_429_and_retry_after(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        _ParkedMeetings(client).fill()
        assert client.app.state.meeting_queue.saturated() is True

        response = _post(client)

        assert response.status_code == 429, response.text
        body = response.json()
        assert body["ok"] is False
        assert body["error"] == MEETING_QUEUE_FULL_ERROR
        assert body["in_flight"] == 1
        assert body["max_concurrency"] == 1
        assert body["queued"] == 2
        assert body["max_queue"] == 2
        assert "saturated" in body["detail"]
        assert int(response.headers["Retry-After"]) == body["retry_after_seconds"] > 0
        assert response.headers["X-Meeting-Queue-In-Flight"] == "1"
        # Nothing was admitted, so nothing is on disk and no task exists.
        assert _staged(tmp_path) == []
        summary = client.get("/meeting/tasks").json()
        assert summary["counts"]["total"] == 0
        # Shed load is counted even though the upload never reached the disk.
        assert summary["queue"]["rejected"] == 1


def test_saturated_queue_refuses_then_accepts_once_a_slot_frees(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        parked = _ParkedMeetings(client).fill()
        assert _post(client).status_code == 429

        parked.release()

        assert _post(client).status_code == 200


def test_retry_after_is_configurable(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch, meeting_queue_retry_after_seconds=7.5) as client:
        _ParkedMeetings(client).fill()

        response = _post(client)

        assert response.status_code == 429
        assert response.headers["Retry-After"] == "8"  # rounded, never zero
        assert response.json()["retry_after_seconds"] == 8


def test_upload_rejected_mid_stream_leaves_no_staged_file(tmp_path, monkeypatch) -> None:
    """The pre-check passes, then the queue fills while the body is uploading.

    Staging happens before admission (it must: the shared policy owns the byte
    cap), so this is the path where a rejected request could leak disk.
    """
    app = create_app(_config(tmp_path))
    real_stream = app_module.stream_upload_to_path
    occupied: list[bool] = []

    async def park_forever() -> None:
        await asyncio.Event().wait()

    with TestClient(app) as client:
        queue = app.state.meeting_queue

        async def stream_into_a_queue_that_fills(upload, dest, policy, **kwargs):
            # This runs on the app's loop, inside the request, so the parked jobs
            # are admitted exactly as the route would admit them. A real 500 MB
            # upload takes long enough for the running meeting to take the last
            # slot; here that is injected deterministically.
            for index in range(queue.capacity):
                queue.submit(f"late-{index}", park_forever)
            occupied.append(queue.saturated())
            return await real_stream(upload, dest, policy, **kwargs)

        monkeypatch.setattr(app_module, "stream_upload_to_path", stream_into_a_queue_that_fills)
        response = _post(client)

        assert occupied == [True]
        assert response.status_code == 429, response.text
        assert _staged(tmp_path) == []
        summary = client.get("/meeting/tasks").json()
        assert summary["counts"]["total"] == 0
        assert summary["queue"]["rejected"] == 1


def test_rejected_request_never_parks_the_upload(tmp_path, monkeypatch) -> None:
    """The rejected body must not survive anywhere in the staging directory."""

    with _client(tmp_path, monkeypatch) as client:
        _ParkedMeetings(client).fill()

        for name, payload in (("standup.wav", WAV_BYTES), ("standup.m4a", b"\x00" * 4096)):
            assert _post(client, name, payload).status_code == 429

        assert _staged(tmp_path) == []


# --------------------------------------------------------------------------
# Route behaviour: slots come back
# --------------------------------------------------------------------------


def test_slot_is_released_after_a_completed_meeting(tmp_path, monkeypatch) -> None:
    observed: list[bool] = []

    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        observed.append(Path(input_path).exists())
        meeting_tasks.update(task_id, "completed", "done", 100, result={"ok": True})
        Path(input_path).unlink(missing_ok=True)

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    with _client(tmp_path, monkeypatch) as client:
        queue = client.app.state.meeting_queue
        first = _post(client)
        task_id = first.json()["task_id"]

        assert first.json()["state"] == "running"
        assert _wait_for_terminal(client, task_id)["result"] == {"ok": True}
        _wait_for(lambda: queue.snapshot()["in_flight"] == 0)
        assert queue.saturated() is False
        # The freed slot is usable, and the staged upload is still cleaned up.
        assert _staged(tmp_path) == []
        assert _post(client).status_code == 200

    assert observed == [True, True]


def test_slot_is_released_after_a_failed_meeting(tmp_path, monkeypatch) -> None:
    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        meeting_tasks.update(task_id, "error", "failed", 0, error="RuntimeError: diarize exploded")

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    with _client(tmp_path, monkeypatch) as client:
        queue = client.app.state.meeting_queue
        task_id = _post(client).json()["task_id"]

        assert _wait_for_terminal(client, task_id)["error"] == "RuntimeError: diarize exploded"
        _wait_for(lambda: queue.snapshot()["in_flight"] == 0)
        assert queue.saturated() is False
        assert _post(client).status_code == 200


def test_a_crashed_worker_is_settled_and_frees_its_slot(tmp_path, monkeypatch) -> None:
    """The backstop for a job that raises outside the pipeline's own handlers."""

    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        raise RuntimeError("the pipeline itself blew up")

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    with _client(tmp_path, monkeypatch) as client:
        queue = client.app.state.meeting_queue
        task_id = _post(client).json()["task_id"]

        status = _wait_for_terminal(client, task_id)
        assert status["status"] == "error"
        assert "RuntimeError" in status["error"]
        _wait_for(lambda: queue.snapshot()["in_flight"] == 0)
        assert queue.saturated() is False


def test_queued_upload_waits_and_runs_when_a_slot_frees(tmp_path, monkeypatch) -> None:
    """A job that fits in the waiting room is queued, not refused — and it is not
    left queued forever once the running meeting finishes."""
    started = threading.Event()

    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        started.set()
        meeting_tasks.update(task_id, "completed", "done", 100, result={"ok": True})
        Path(input_path).unlink(missing_ok=True)

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    with _client(tmp_path, monkeypatch) as client:
        queue = client.app.state.meeting_queue
        blocker = _ParkedMeetings(client).fill(running=1, waiting=0)

        response = _post(client)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["state"] == "queued"
        assert body["queue"]["max_concurrency"] == 1
        # Queued, and visible as queued: the UI already treats this as in progress.
        assert client.get(f"/meeting/status/{body['task_id']}").json()["status"] == "queued"
        assert not started.is_set()
        assert queue.snapshot()["queued"] == 1

        blocker.release()

        assert started.wait(timeout=10)
        assert _wait_for_terminal(client, body["task_id"])["result"] == {"ok": True}
        _wait_for(lambda: queue.snapshot()["in_flight"] == 0)


def test_restart_recovery_frees_capacity_taken_by_a_dead_worker(tmp_path, monkeypatch) -> None:
    """A worker crash takes its in-memory slot with it; the durable record is what
    could have leaked, and startup recovery is what settles it.

    Verified rather than assumed: a row left ``processing`` by a process that no
    longer exists would otherwise hold one admission slot forever, because the
    queue counts the shared task table as well as its own counters. With no
    waiting room (``capacity == 1``) that stale row would refuse every upload.
    """
    runtime = {"meeting_max_concurrency": 1, "meeting_max_queue": 0}
    with _client(tmp_path, monkeypatch, **runtime) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("crashed-worker")
        tasks.update("crashed-worker", "processing", "transcribing segment 3/9", 45)
        assert client.app.state.meeting_queue.snapshot()["durable_active"] == 1

    # Restart: recovery settles the abandoned task before the app serves anything.
    with _client(tmp_path, monkeypatch, **runtime) as restarted:
        queue = restarted.app.state.meeting_queue
        assert restarted.app.state.meeting_task_recovery["interrupted"] == 1
        assert queue.snapshot()["durable_active"] == 0
        assert queue.saturated() is False
        assert restarted.get("/meeting/status/crashed-worker").json()["status"] == "interrupted"
        assert _post(restarted).status_code == 200


def test_shutdown_cancels_meeting_workers_and_frees_slots(tmp_path, monkeypatch) -> None:
    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        await asyncio.Event().wait()

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    app = create_app(_config(tmp_path))
    with TestClient(app) as client:
        queue = app.state.meeting_queue
        _post(client)
        _wait_for(lambda: queue.snapshot()["in_flight"] == 1)

    assert queue.snapshot()["in_flight"] == 0
    assert queue.saturated() is False


# --------------------------------------------------------------------------
# Observability: /status, /readyz, /meeting/tasks
# --------------------------------------------------------------------------


def test_status_reports_depth_and_limits(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        empty = client.get("/status").json()["meeting_queue"]
        assert empty["max_concurrency"] == 1
        assert empty["max_queue"] == 2
        assert empty["capacity"] == 3
        assert empty["in_flight"] == 0
        assert empty["queued"] == 0
        assert empty["accepting"] is True
        assert empty["saturated"] is False
        assert empty["retry_after_seconds"] == 30

        _ParkedMeetings(client).fill()
        full = client.get("/status").json()["meeting_queue"]
        assert (full["in_flight"], full["queued"]) == (1, 2)
        assert full["saturated"] is True
        assert full["accepting"] is False
        assert client.get("/meeting/tasks").json()["queue"] == full


def _pretend_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image installs ffmpeg; the dev box may not, and it gates ``/readyz``."""
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)


def test_readiness_reports_the_queue_without_gating_on_it(tmp_path, monkeypatch) -> None:
    _pretend_ffmpeg(monkeypatch)
    with _client(tmp_path, monkeypatch) as client:
        _ParkedMeetings(client).fill()

        response = client.get("/readyz")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["blocking_failures"] == []
        # A full queue is backpressure, not an unhealthy process: it must never
        # make the container healthcheck fail or count as a degradation.
        assert "meeting_queue" not in body["degraded"]
        check = body["checks"]["meeting_queue"]
        assert check["blocking"] is False
        assert check["ok"] is True
        assert check["in_flight"] == 1
        assert check["queued"] == 2
        assert check["max_concurrency"] == 1
        assert check["max_queue"] == 2
        assert check["accepting"] is False
        assert "429" in check["reason"]


def test_saturated_queue_does_not_gate_health_checks(tmp_path, monkeypatch) -> None:
    """``/healthz`` and ``/readyz`` stay green under load; only uploads are shed."""

    _pretend_ffmpeg(monkeypatch)
    with _client(tmp_path, monkeypatch) as client:
        _ParkedMeetings(client).fill()

        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200

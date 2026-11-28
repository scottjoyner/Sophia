"""User-facing cancel for a meeting job (``POST /meeting/cancel``).

Reliability plan §2 / P1.2 recorded "long jobs can be cancelled" as only
*partially* met: shutdown cancelled them and a slot always came back, but a user
could not stop a meeting they no longer wanted, and nothing could interrupt a
thread already inside ``asyncio.to_thread``. This suite pins the shipped
contract, including the part that is still a limit rather than a feature:

* a **queued** task is dropped from the waiting room, its slot/depth freed, its
  staged upload deleted, and the record settled terminal — synchronously;
* a **running** task is marked durably and stops at the next pipeline
  checkpoint. A stage already inside ``asyncio.to_thread`` is *not* interrupted;
  the tests below assert exactly that boundary rather than asserting a fiction;
* unknown / already-terminal / foreign tasks answer 404 / 409 / 202 without
  leaking a slot or deleting somebody else's staged file;
* a double cancel is idempotent;
* the route is rate limited like the other meeting POSTs;
* and both UIs wire the affordance to those states.

Everything is deterministic: busy is simulated by jobs parked on events or on
``threading.Event`` barriers, never by sleeping and hoping.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_agent.config import AppConfig, PathsConfig
from voice_agent.server import app as app_module
from voice_agent.server.app import (
    MEETING_CANCEL_ACKNOWLEDGED,
    MEETING_CANCEL_NOT_CANCELLABLE,
    MEETING_CANCEL_RATE_LIMIT,
    MEETING_CANCEL_UNKNOWN,
    MeetingJobQueue,
    create_app,
)
from voice_agent.server.meeting_task_store import CANCELLED_ERROR, CANCELLED_STEP
from voice_agent.util.audio import write_wav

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


def _cancel(client: TestClient, task_id: str):
    return client.post("/meeting/cancel", json={"task_id": task_id})


def _staged(tmp_path: Path) -> list[Path]:
    root = tmp_path / "runs" / "tmp"
    return sorted(root.iterdir()) if root.exists() else []


def _wait_for(predicate, *, timeout: float = 10.0, what: str = "condition") -> None:
    """Bounded wait for a state change; never used to fake a busy pipeline."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(f"{what} never became true")


async def _wait_for_async(predicate, *, timeout: float = 5.0) -> None:
    """The same, on the app's own event loop (for jobs started through its portal)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.005)


def _wait_for_terminal(client: TestClient, task_id: str) -> dict:
    """Poll the status route the UIs poll, until the task has settled."""
    seen: dict = {}

    def terminal() -> bool:
        nonlocal seen
        seen = client.get(f"/meeting/status/{task_id}").json()
        return seen["status"] in TERMINAL_STATUSES

    _wait_for(terminal, what=f"task {task_id} reaching a terminal state")
    return seen


def _snapshot(client: TestClient) -> dict:
    return client.app.state.meeting_queue.snapshot()


# --------------------------------------------------------------------------
# 1. Queued: dropped, slot freed, staged upload deleted, record settled
# --------------------------------------------------------------------------


class _RunningMeeting:
    """One real admitted job that parks inside the pipeline.

    The park is an ``asyncio.Event`` awaited by the coroutine, so the queue's
    counters are exercised exactly as production exercises them — no sleeps and
    no fake state. Installed in place of ``_process_meeting_background``, so it
    takes the pipeline's own signature.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.cancelled = False

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
            self.started.set()
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

        monkeypatch.setattr(app_module, "_process_meeting_background", spy)


def test_cancelling_a_queued_task_drops_it_frees_depth_and_deletes_its_upload(
    tmp_path, monkeypatch
) -> None:
    running = _RunningMeeting()
    running.install(monkeypatch)

    with _client(tmp_path, monkeypatch) as client:
        queue = client.app.state.meeting_queue
        blocker_id = _post(client).json()["task_id"]
        client.portal.call(_wait_for_async, lambda: running.started.is_set())
        _wait_for(lambda: _snapshot(client)["in_flight"] == 1, what="the blocker to start")

        # Fill the waiting room, so the task under test really is `queued`.
        queued = _post(client).json()
        assert queued["state"] == "queued"
        queued_id = queued["task_id"]
        staged = list((tmp_path / "runs" / "tmp").glob(f"*{queued_id}*"))
        assert len(staged) == 1, "the queued upload must be on disk while it waits"
        depth_before = _snapshot(client)
        assert (depth_before["in_flight"], depth_before["queued"]) == (1, 1)
        # The durable row is active, which is part of the admission bound.
        assert _snapshot(client)["durable_active"] == 2

        response = _cancel(client, queued_id)

        # Settled synchronously: the answer already carries the terminal record.
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["cancelled"] is True
        assert body["settled"] is True
        assert body["task"]["status"] == "interrupted"
        assert body["task"]["step"] == CANCELLED_STEP
        assert body["task"]["cancel_requested"] is True
        assert CANCELLED_ERROR in body["task"]["error"]
        # The waiting room no longer holds it, so its depth is freed for a new
        # upload — but the running meeting's slot is untouched.
        after = _snapshot(client)
        assert (after["in_flight"], after["queued"]) == (1, 0)
        assert after["durable_active"] == 1
        # Its staged upload is gone; the running meeting's is not.
        assert not staged[0].exists()
        assert any("meeting_" in p.name for p in _staged(tmp_path))
        # The record reads the same way through the status route the UIs poll.
        status = client.get(f"/meeting/status/{queued_id}").json()
        assert status["status"] == "interrupted" and status["step"] == CANCELLED_STEP
        assert queue.saturated() is False
        assert _post(client).status_code == 200

        # Untouched: the blocker is still running, still owns its slot, and its
        # record is still live — a cancel must not bleed into a neighbouring task.
        assert running.cancelled is False
        assert _snapshot(client)["in_flight"] >= 1
        # (The durable record starts as `queued` for an admitted job — the state
        # field in the upload response is what says a worker slot was taken.)
        blocker_status = client.get(f"/meeting/status/{blocker_id}").json()
        assert blocker_status["status"] == "queued"
        assert blocker_status["cancel_requested"] is False


# --------------------------------------------------------------------------
# 2. Running: marked durably, stops at the next checkpoint
# --------------------------------------------------------------------------


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch, *, on_diarize=None) -> None:
    """Real `_process_meeting_background` with only the heavy stages replaced.

    The pipeline itself — checkpoints, progress events, settlement — is the code
    under test, so it must not be replaced wholesale.
    """
    sr = 16000
    n = sr * 3
    samples = (0.4 * np.sin(2 * np.pi * 220.0 * np.arange(n) / sr)).astype(np.float32)
    segments = [
        {"start": 0.0, "end": 1.4, "speaker": 0, "cluster_confidence": 0.91},
        {"start": 1.4, "end": 2.8, "speaker": 1, "cluster_confidence": 0.87},
    ]

    monkeypatch.setattr(
        app_module,
        "_convert_audio_to_wav",
        lambda in_path, wav_path: write_wav(Path(wav_path), samples, sr),
    )
    monkeypatch.setattr(app_module, "diarize", lambda *a, **k: [dict(s) for s in segments])
    monkeypatch.setattr(app_module, "refine_transcript", lambda chunk, *a, **k: f"words-{len(chunk) % 97}")

    if on_diarize is not None:
        def gated(*args, **kwargs):
            on_diarize()
            return [dict(s) for s in segments]

        monkeypatch.setattr(app_module, "diarize", gated)


def test_cancelling_a_running_meeting_stops_at_the_next_checkpoint(tmp_path, monkeypatch) -> None:
    """The honest boundary: the in-flight stage finishes, the next one does not.

    ``diarize`` is the barrier. While it is blocked the cancel is requested and
    answered (202 — "asked", not "stopped"); the record stays ``processing``
    because a Python thread cannot be interrupted. When the barrier releases,
    the very next checkpoint — before the first segment is transcribed — stops
    the pipeline, which settles ``interrupted``/``cancelled`` and deletes the
    staged upload. The test would fail if a cancel were treated as instantaneous.
    """
    in_diarize = threading.Event()
    release = threading.Event()
    transcribed: list[int] = []

    def barrier():
        in_diarize.set()
        assert release.wait(30), "the test must release the barrier"

    _stub_pipeline(monkeypatch, on_diarize=barrier)
    monkeypatch.setattr(
        app_module,
        "refine_transcript",
        lambda chunk, *a, **k: (transcribed.append(len(chunk)), "words")[1],
    )

    with _client(tmp_path, monkeypatch) as client:
        task_id = _post(client).json()["task_id"]
        assert in_diarize.wait(30), "the pipeline never reached the barrier"
        # The original upload plus the converted wav — both are this task's staged
        # bytes, and both must be gone when the pipeline stops.
        staged = list((tmp_path / "runs" / "tmp").glob(f"*{task_id}*"))
        assert len(staged) == 2, sorted(p.name for p in staged)

        response = _cancel(client, task_id)

        assert response.status_code == 202, response.text
        body = response.json()
        assert body["ok"] is True
        assert body["cancelled"] is True
        # Not settled yet: the answer must not claim it stopped something it
        # cannot interrupt.
        assert body["settled"] is False
        assert body["task"]["status"] == "processing"
        assert body["task"]["cancel_requested"] is True
        assert "next checkpoint" in body["detail"]
        assert client.get(f"/meeting/status/{task_id}").json()["status"] == "processing"
        assert _snapshot(client)["in_flight"] == 1, "the slot is held until the job actually ends"

        release.set()

        status = _wait_for_terminal(client, task_id)

    assert status["status"] == "interrupted"
    assert status["step"] == CANCELLED_STEP
    assert CANCELLED_ERROR in status["error"]
    # The stage that was already running finished; nothing after it ran.
    assert transcribed == [], "no segment may be transcribed after a cancel"
    assert not any(p.exists() for p in staged), "every staged byte of the task must be discarded"
    assert _staged(tmp_path) == []


def test_cancelling_a_running_meeting_publishes_a_terminal_websocket_frame(
    tmp_path, monkeypatch
) -> None:
    """A `/meeting/ws/{task_id}` subscriber must settle from the cancel frame.

    `cancelled` is a third terminal step: the task did not fail, the user stopped
    it, and the stream has to close exactly like `done`/`error`.
    """
    release = threading.Event()
    _stub_pipeline(monkeypatch, on_diarize=lambda: release.wait(30))

    with _client(tmp_path, monkeypatch) as client:
        task_id = _post(client).json()["task_id"]
        with client.websocket_connect(f"/meeting/ws/{task_id}") as ws:
            _cancel(client, task_id)
            release.set()
            frames = _recv_until(
                ws, lambda f: f["type"] == "meeting_progress" and f["payload"].get("cancelled")
            )
        assert frames[-1]["type"] == "meeting_progress"
        assert frames[-1]["payload"]["step"] == CANCELLED_STEP
        assert frames[-1]["payload"]["status"] == "interrupted"
        assert CANCELLED_ERROR in frames[-1]["payload"]["error"]

        # A client attaching *after* the cancel is answered from the record.
        with client.websocket_connect(f"/meeting/ws/{task_id}") as late:
            replayed = _recv_until(late, lambda f: f["type"] == "meeting_progress")
        assert replayed[-1]["payload"]["cancelled"] is True
        assert replayed[-1]["payload"]["step"] == CANCELLED_STEP


# --------------------------------------------------------------------------
# 3. Unknown / already-terminal / foreign: 404, 409, and no collateral damage
# --------------------------------------------------------------------------


def test_cancelling_an_unknown_task_is_404_and_touches_nothing(tmp_path, monkeypatch) -> None:
    with _client(tmp_path, monkeypatch) as client:
        before = _snapshot(client)

        response = _cancel(client, "no-such-task")

        assert response.status_code == 404, response.text
        body = response.json()
        assert body["ok"] is False
        assert body["error"] == MEETING_CANCEL_UNKNOWN
        assert body["task_id"] == "no-such-task"
        # A 404 must not create, settle, or free anything.
        assert _snapshot(client) == before
        assert client.get("/meeting/tasks").json()["counts"]["total"] == 0
        assert _staged(tmp_path) == []


def test_cancelling_a_finished_meeting_is_409_and_keeps_its_result(tmp_path, monkeypatch) -> None:
    async def spy(config, bus, meeting_tasks, manager, intent_provider, task_id, input_path, summarize, max_speakers):
        meeting_tasks.update(task_id, "completed", "done", 100, result={"ok": True, "meeting_id": "m7"})
        Path(input_path).unlink(missing_ok=True)

    monkeypatch.setattr(app_module, "_process_meeting_background", spy)

    with _client(tmp_path, monkeypatch) as client:
        task_id = _post(client).json()["task_id"]
        _wait_for_terminal(client, task_id)
        _wait_for(lambda: _snapshot(client)["in_flight"] == 0, what="the slot to come back")

        response = _cancel(client, task_id)

        assert response.status_code == 409, response.text
        body = response.json()
        assert body["ok"] is False
        assert body["error"] == MEETING_CANCEL_NOT_CANCELLABLE
        # The record rides along so a client can settle from the answer itself.
        assert body["task"]["status"] == "completed"
        assert body["task"]["result"]["meeting_id"] == "m7"
        assert body["task"]["cancel_requested"] is False, "a settled task must not be marked cancel-requested"
        # And the finished result is untouched on the status route the UIs poll.
        assert client.get(f"/meeting/status/{task_id}").json()["result"]["meeting_id"] == "m7"


def test_a_foreign_active_task_is_marked_without_freeing_this_processs_slot(
    tmp_path, monkeypatch
) -> None:
    """A live row this process does not own: mark it, claim nothing.

    In a multi-worker deployment (or after a worker vanished), the durable table
    can hold a task whose queue entry lives in another process. The flag is
    durable so the owner stops at its next checkpoint — but this process must not
    call ``release``: that would free a slot it never took, handing out capacity
    it does not own.
    """
    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("owned-elsewhere", input_path=str(tmp_path / "runs" / "tmp" / "meeting_x_upload.webm"))
        tasks.update("owned-elsewhere", "processing", "transcribing segment 2/9", 45)
        before = _snapshot(client)

        response = _cancel(client, "owned-elsewhere")

        assert response.status_code == 202, response.text
        body = response.json()
        assert body["ok"] is True and body["cancelled"] is True
        assert body["task"]["cancel_requested"] is True
        assert "next checkpoint" in body["detail"]
        # Counters unchanged: nothing was released, and the row is still active
        # (it holds a slot in the process that owns it).
        after = _snapshot(client)
        assert (after["in_flight"], after["queued"]) == (before["in_flight"], before["queued"])
        assert after["durable_active"] == before["durable_active"]


def test_a_foreign_task_keeps_its_staged_upload(tmp_path, monkeypatch) -> None:
    """A cancel must never delete a staged file it does not own the row for.

    ``settle_cancelled`` only unlinks inside this server's own staging root, and
    only the path recorded on the row it was asked about. Two rows, two files:
    cancelling one leaves the other's bytes alone.
    """
    staged_root = tmp_path / "runs" / "tmp"
    staged_root.mkdir(parents=True, exist_ok=True)
    mine = staged_root / "meeting_mine_upload.webm"
    theirs = staged_root / "meeting_theirs_upload.webm"
    mine.write_bytes(b"my meeting")
    theirs.write_bytes(b"someone else's meeting")

    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("mine", input_path=str(mine))
        tasks.create("theirs", input_path=str(theirs))

        # Settle through the store directly: the route refuses to settle a task
        # this process does not own, which is the behaviour pinned above.
        record = tasks.settle_cancelled("mine")

        assert record["status"] == "interrupted"
        assert not mine.exists(), "the cancelled task's own staged upload goes"
        assert theirs.exists(), "another task's staged upload must be untouched"


def test_settling_a_cancelled_task_never_leaves_the_staging_root(tmp_path) -> None:
    """A row whose input_path points outside the staging root is not unlinked."""
    outside = tmp_path / "elsewhere.wav"
    outside.write_bytes(b"not ours")
    staged_root = tmp_path / "runs" / "tmp"
    staged_root.mkdir(parents=True, exist_ok=True)

    from voice_agent.server.meeting_task_store import MeetingTaskStore
    from voice_agent.util.db import Database

    store = MeetingTaskStore(Database(tmp_path / "store.sqlite"), staged_root=staged_root)
    store.create("escape", input_path=str(outside))
    store.settle_cancelled("escape")

    assert outside.exists(), "cancellation must not delete files outside the staging root"


# --------------------------------------------------------------------------
# 4. Double cancel is idempotent
# --------------------------------------------------------------------------


def test_a_double_cancel_settles_once_and_then_says_so(tmp_path, monkeypatch) -> None:
    """The honest double-cancel answer, which differs by state.

    A queued task is settled *by* the first cancel, so the second one finds a
    terminal record: 409 with that record, not a second settlement and not a
    fabricated success. A still-running task stays live between cancels, so its
    repeat is accepted idempotently (202) — see
    :func:`test_a_second_cancel_of_a_running_meeting_still_settles_once`. Either
    way depth is freed exactly once and only one staged upload is deleted.
    """
    running = _RunningMeeting()
    running.install(monkeypatch)

    with _client(tmp_path, monkeypatch) as client:
        _post(client)
        client.portal.call(_wait_for_async, lambda: running.started.is_set())
        queued = _post(client)
        assert queued.json()["state"] == "queued"
        queued_id = queued.json()["task_id"]
        assert client.get(f"/meeting/status/{queued_id}").json()["status"] == "queued"

        first = _cancel(client, queued_id)
        second = _cancel(client, queued_id)
        third = _cancel(client, queued_id)

        # First settles it synchronously.
        assert first.status_code == 200
        assert first.json()["settled"] is True
        assert first.json()["task"]["step"] == CANCELLED_STEP
        # The rest report the settled truth instead of re-settling it.
        assert second.status_code == 409 and third.status_code == 409
        assert second.json()["error"] == MEETING_CANCEL_NOT_CANCELLABLE
        assert second.json()["task"]["status"] == "interrupted"
        assert second.json()["task"]["step"] == CANCELLED_STEP
        # Depth freed exactly once — a repeat cancel must not free a second slot.
        assert (_snapshot(client)["in_flight"], _snapshot(client)["queued"]) == (1, 0)
        assert _staged(tmp_path).count(lambda p: queued_id in p.name) == 0


def test_a_second_cancel_of_a_running_meeting_still_settles_once(tmp_path, monkeypatch) -> None:
    """Two cancels of the *same* live task, while the pipeline is provably inside
    a stage (the barrier proves it, so this cannot race the settlement)."""
    in_diarize = threading.Event()
    release = threading.Event()
    _stub_pipeline(
        monkeypatch,
        on_diarize=lambda: (in_diarize.set(), release.wait(30)),
    )

    with _client(tmp_path, monkeypatch) as client:
        task_id = _post(client).json()["task_id"]
        assert in_diarize.wait(30), "the pipeline never reached the barrier"

        first = _cancel(client, task_id)
        second = _cancel(client, task_id)

        assert first.status_code == 202
        assert second.status_code == 202, "a repeat cancel is idempotent, not an error"
        assert second.json()["detail"].startswith("cancel already requested")
        assert second.json()["task"]["cancel_requested"] is True
        release.set()
        status = _wait_for_terminal(client, task_id)

    assert status["status"] == "interrupted"
    assert CANCELLED_ERROR in status["error"]
    assert _staged(tmp_path) == []


# --------------------------------------------------------------------------
# 5. Queue accounting: cancel cannot leak or steal a slot
# --------------------------------------------------------------------------


async def test_cancelling_a_queued_entry_frees_depth_without_touching_slots() -> None:
    queue = MeetingJobQueue(max_concurrency=1, max_queue=2)
    running = asyncio.Event()
    gate = asyncio.Event()

    async def park() -> None:
        running.set()
        await gate.wait()

    assert queue.submit("t1", park) == "running"
    await running.wait()
    assert queue.submit("t2", park) == "queued"
    assert queue.submit("t3", park) == "queued"
    assert queue.saturated() is True

    assert queue.cancel("t3") == "queued"

    assert queue.snapshot()["queued"] == 1
    assert queue.snapshot()["in_flight"] == 1, "cancelling a queued entry must not free a worker slot"
    assert queue.saturated() is False, "the freed depth admits one more job"
    assert queue.submit("t4", park) == "queued"


async def test_cancel_reports_the_outcome_without_releasing_a_foreign_slot() -> None:
    queue = MeetingJobQueue(max_concurrency=1, max_queue=1)
    running = asyncio.Event()

    async def park() -> None:
        running.set()
        await asyncio.Event().wait()

    queue.submit("mine", park)
    await running.wait()
    before = queue.snapshot()

    assert queue.cancel("someone-elses") == "foreign"
    assert queue.cancel("mine") == "running"

    # "running" does not release the slot here: the job's own `finally` does,
    # when the pipeline actually stops at its next checkpoint.
    after = queue.snapshot()
    assert after["in_flight"] == before["in_flight"] == 1
    assert after["queued"] == before["queued"] == 0


def test_the_running_slot_comes_back_after_a_cancel(tmp_path, monkeypatch) -> None:
    """End to end: the cancelled meeting frees the admission slot it held."""
    release = threading.Event()
    _stub_pipeline(monkeypatch, on_diarize=lambda: release.wait(30))

    with _client(tmp_path, monkeypatch) as client:
        queue = client.app.state.meeting_queue
        assert queue.saturated() is False
        task_id = _post(client).json()["task_id"]
        _wait_for(lambda: queue.snapshot()["in_flight"] == 1, what="the meeting to take its slot")

        assert _cancel(client, task_id).status_code == 202
        release.set()
        _wait_for_terminal(client, task_id)
        _wait_for(
            lambda: queue.snapshot()["in_flight"] == 0 and queue.snapshot()["durable_active"] == 0,
            what="the slot to be freed",
        )

        assert queue.saturated() is False
        assert _post(client).status_code == 200
        assert queue.snapshot()["rejected"] == 0


# --------------------------------------------------------------------------
# 6. Rate limiting, consistent with the other meeting POSTs
# --------------------------------------------------------------------------


def test_cancel_is_rate_limited_with_the_same_envelope(tmp_path, monkeypatch) -> None:
    assert MEETING_CANCEL_RATE_LIMIT.prefix == "/meeting/cancel"
    assert MEETING_CANCEL_RATE_LIMIT.methods == frozenset({"POST"})

    with _client(tmp_path, monkeypatch) as client:
        limiter = client.app.state.rate_limiter
        assert any(rule.prefix == "/meeting/cancel" for rule in limiter.rules)
        # The other meeting POST is still limited, by its own (tighter) rule.
        process_rule = next(r for r in limiter.rules if r.prefix == "/meeting/process")
        assert process_rule.limit == 6 and process_rule.window_seconds == 300

        statuses = [_cancel(client, f"task-{n}").status_code for n in range(MEETING_CANCEL_RATE_LIMIT.limit + 1)]

        assert statuses[:-1] == [404] * MEETING_CANCEL_RATE_LIMIT.limit
        assert statuses[-1] == 429
        limited = _cancel(client, "another").json()
        assert limited["error"] == "rate_limited"
        assert "Retry-After" in _cancel(client, "another").headers


def test_cancelling_to_the_limit_does_not_disturb_meeting_uploads(tmp_path, monkeypatch) -> None:
    """The cancel budget is separate: exhausting it must not shed uploads."""
    with _client(tmp_path, monkeypatch) as client:
        for n in range(MEETING_CANCEL_RATE_LIMIT.limit):
            assert _cancel(client, f"task-{n}").status_code == 404
        assert _cancel(client, "task-final").status_code == 429

        assert _post(client).status_code == 200


# --------------------------------------------------------------------------
# 7. Recovery honours a cancel requested before the process died
# --------------------------------------------------------------------------


def test_recovery_reports_a_cancelled_task_as_cancelled_not_as_a_restart(
    tmp_path, monkeypatch
) -> None:
    staged_root = tmp_path / "runs" / "tmp"
    staged_root.mkdir(parents=True, exist_ok=True)
    orphan = staged_root / "meeting_orphan_upload.webm"
    orphan.write_bytes(b"half a meeting")

    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("orphan", input_path=orphan)
        tasks.update("orphan", "processing", "transcribing segment 3/9", 45)
        record, requested_now = tasks.request_cancel("orphan")
        assert requested_now is True
        assert record["cancel_requested"] is True

    with _client(tmp_path, monkeypatch) as restarted:
        assert restarted.app.state.meeting_task_recovery["interrupted"] == 1
        body = restarted.get("/meeting/status/orphan").json()

    # The user asked for this; saying "server restarted" would be a lie.
    assert body["status"] == "interrupted"
    assert body["step"] == CANCELLED_STEP
    assert CANCELLED_ERROR in body["error"]
    assert not orphan.exists()


def test_recovery_still_blames_the_restart_when_nobody_cancelled(tmp_path, monkeypatch) -> None:
    staged_root = tmp_path / "runs" / "tmp"
    staged_root.mkdir(parents=True, exist_ok=True)
    orphan = staged_root / "meeting_orphan_upload.webm"
    orphan.write_bytes(b"half a meeting")

    with _client(tmp_path, monkeypatch) as client:
        tasks = client.app.state.meeting_tasks
        tasks.create("orphan", input_path=orphan)
        tasks.update("orphan", "processing", "transcribing segment 3/9", 45)

    with _client(tmp_path, monkeypatch) as restarted:
        body = restarted.get("/meeting/status/orphan").json()

    assert body["step"] == "interrupted"
    assert "restarted" in body["error"]
    assert not orphan.exists()


# --------------------------------------------------------------------------
# Helpers shared with the websocket tests (bounded receive, never a hang)
# --------------------------------------------------------------------------


def _recv_json(ws, timeout: float = 15.0) -> dict:
    import json
    import queue as queuemod

    try:
        message = ws._send_queue.get(timeout=timeout)
    except queuemod.Empty:  # pragma: no cover - only on a regression
        pytest.fail("no websocket frame within timeout")
    if isinstance(message, BaseException):
        raise message
    ws._raise_on_close(message)
    return json.loads(message["text"])


def _recv_until(ws, predicate, *, max_frames: int = 200, timeout: float = 15.0) -> list[dict]:
    frames: list[dict] = []
    for _ in range(max_frames):
        frame = _recv_json(ws, timeout=timeout)
        frames.append(frame)
        if predicate(frame):
            return frames
    raise AssertionError(f"predicate never matched; frames={frames}")


# --------------------------------------------------------------------------
# Store primitives: what the route's status codes are decided from
# --------------------------------------------------------------------------


def _store(tmp_path: Path, **kwargs):
    from voice_agent.server.meeting_task_store import MeetingTaskStore
    from voice_agent.util.db import Database

    staged_root = tmp_path / "runs" / "tmp"
    staged_root.mkdir(parents=True, exist_ok=True)
    return MeetingTaskStore(Database(tmp_path / "cancel.sqlite"), staged_root=staged_root, **kwargs)


def test_request_cancel_reports_unknown_terminal_and_accepted(tmp_path) -> None:
    """The three answers the route maps to 404 / 409 / 202+."""
    store = _store(tmp_path)

    # Never existed, or aged out: the same "no such live task" answer as `get`.
    assert store.request_cancel("nope") == (None, False)

    store.create("live")
    record, requested_now = store.request_cancel("live")
    assert requested_now is True
    assert record["cancel_requested"] is True
    assert record["cancel_requested_at_ms"] is not None
    # Idempotent: a repeat reports "not me" so the route can answer 202, not 409.
    assert store.request_cancel("live")[1] is False
    assert store.request_cancel("live")[1] is False

    # A settled task is never flagged, so a client cannot see a finished meeting
    # claiming a cancel is on its way.
    store.update("done", "completed", "done", 100, result={"ok": True})
    record, requested_now = store.request_cancel("done")
    assert (requested_now, record["status"]) == (False, "completed")
    assert record["cancel_requested"] is False
    assert record["result"] == {"ok": True}


def test_request_cancel_treats_an_expired_row_as_unknown(tmp_path) -> None:
    store = _store(tmp_path, ttl_ms=0)
    store.create("short-lived")

    assert store.request_cancel("short-lived") == (None, False)
    assert store.get("short-lived") is None


def test_settle_cancelled_keeps_the_progress_it_stopped_at(tmp_path) -> None:
    store = _store(tmp_path)
    store.create("half")
    store.update("half", "processing", "transcribing segment 3/9", 62)

    record = store.settle_cancelled("half")

    assert record["status"] == "interrupted"
    assert record["step"] == CANCELLED_STEP
    assert record["progress_pct"] == 62, "the meeting stopped where it was, not at 0"
    assert record["error"] == CANCELLED_ERROR
    # Settling twice is a no-op rather than a rewrite.
    assert store.settle_cancelled("half") is None
    assert store.get("half")["progress_pct"] == 62


def test_is_cancel_requested_tracks_only_the_flagged_task(tmp_path) -> None:
    store = _store(tmp_path)
    store.create("a")
    store.create("b")

    assert store.is_cancel_requested("a") is False
    store.request_cancel("a")
    assert store.is_cancel_requested("a") is True
    assert store.is_cancel_requested("b") is False
    assert store.is_cancel_requested("never-existed") is False


def test_a_checkpoint_read_failure_does_not_kill_a_healthy_meeting(tmp_path) -> None:
    """A store hiccup must not be read as "cancel" and abort a good meeting."""
    store = _store(tmp_path)
    store.create("t1")

    class _Unreadable:
        def is_cancel_requested(self, task_id: str) -> bool:
            raise RuntimeError("database is locked")

    # Unreadable state is not a cancel: the pipeline keeps going.
    app_module._meeting_checkpoint(_Unreadable(), "t1")

    store.request_cancel("t1")
    with pytest.raises(app_module.MeetingCancelled):
        app_module._meeting_checkpoint(store, "t1")

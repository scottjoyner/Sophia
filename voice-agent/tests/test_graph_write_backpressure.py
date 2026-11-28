"""Neo4j write-path hardening (reliability plan §7).

Everything here is deterministic and needs no Neo4j: the driver is stubbed with a
fake that blocks, fails fast, or succeeds, so the assertions are about the enforced
timeouts, the latency ceiling, the outbox hand-off, and the client-visible
``saved locally`` vs ``saved to graph`` signal.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_agent.auth import neo4j_ingest, voiceprint_graph
from voice_agent.auth.neo4j_write_policy import (
    GraphWritePolicy,
    GraphWriteTimeout,
    bounded_graph_call,
    clear_graph_breakers,
    graph_driver,
    guarded_graph_call,
)
from voice_agent.auth.voiceprint_graph import VoiceprintGraphStore
from voice_agent.config import AppConfig, Neo4jConfig, PathsConfig
from voice_agent.server.app import create_app
from voice_agent.server.graph_outbox import GRAPH_SAVE_PENDING, GraphOutbox, graph_save_signal
from voice_agent.util.audio import write_wav

# Ceilings small enough to keep the suite fast, shaped like the shipped defaults.
FAST_POLICY = GraphWritePolicy(
    connect_timeout_seconds=0.25,
    transaction_timeout_seconds=0.25,
    request_timeout_seconds=0.5,
    circuit_open_seconds=0.5,
)


# --------------------------------------------------------------------------- #
# Fake driver
# --------------------------------------------------------------------------- #


class _FakeResult:
    """Stand-in for ``neo4j.Result``."""

    def __init__(self, *, rows: list[dict[str, Any]] | None = None, fail_on_consume: BaseException | None = None) -> None:
        self._rows = rows or []
        self._fail_on_consume = fail_on_consume
        self.consumed = False

    def consume(self) -> _FakeResult:
        self.consumed = True
        if self._fail_on_consume is not None:
            raise self._fail_on_consume
        return self

    def single(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def data(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _FakeSession:
    def __init__(self, *, database: str | None, behaviour: str, hang_seconds: float) -> None:
        self.database = database
        self.behaviour = behaviour
        self.hang_seconds = hang_seconds
        self.queries: list[str] = []
        self.driver_kwargs: dict[str, Any] = {}

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def run(self, query: Any = None, **params: Any) -> _FakeResult:
        text = getattr(query, "text", query)
        self.queries.append(str(text))
        if self.behaviour == "hang":
            # A hung graph: the socket is up and nothing ever comes back. Nothing
            # inside the driver can time this out, which is why the client-side
            # ceiling exists.
            time.sleep(self.hang_seconds)
            return _FakeResult()
        if self.behaviour == "fail":
            return _FakeResult(fail_on_consume=RuntimeError("ServiceUnavailable: could not perform write"))
        if text and "SHOW DATABASES" in str(text):
            return _FakeResult(rows=[{"name": "neo4j"}, {"name": "system"}])
        return _FakeResult()


class _FakeDriver:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session
        self.closed = False

    def session(self, database: str | None = None) -> _FakeSession:
        self._session.database = database
        return self._session

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _clean_breaker_state():
    """The write circuit and database cache are process-global; isolate tests."""
    clear_graph_breakers()
    VoiceprintGraphStore._schema_bootstrapped.clear()
    voiceprint_graph._resolved_databases.clear()
    yield
    clear_graph_breakers()
    VoiceprintGraphStore._schema_bootstrapped.clear()
    voiceprint_graph._resolved_databases.clear()


def _install_driver(monkeypatch: pytest.MonkeyPatch, *, behaviour: str, hang_seconds: float = 5.0):
    """Swap ``neo4j.GraphDatabase.driver`` for a recording fake.

    Patching there rather than at the policy helpers keeps ``graph_driver`` itself in
    the loop, so these tests also prove the enforced ``connection_timeout`` /
    ``max_transaction_retry_time`` actually reach the driver.
    """
    import neo4j as real_neo4j

    created: list[_FakeDriver] = []
    driver_kwargs: list[dict[str, Any]] = []

    def factory(uri: str, auth: Any = None, **kwargs: Any) -> _FakeDriver:
        driver_kwargs.append(dict(kwargs))
        session = _FakeSession(database=None, behaviour=behaviour, hang_seconds=hang_seconds)
        driver = _FakeDriver(session)
        created.append(driver)
        return driver

    monkeypatch.setattr(real_neo4j.GraphDatabase, "driver", staticmethod(factory))
    return created, driver_kwargs


GRAPH_URI = "bolt://graph:7687"
GRAPH_DB = "neo4j"


def _capture(**overrides: Any) -> None:
    neo4j_ingest.save_capture_to_neo4j(
        GRAPH_URI,
        "neo4j",
        "pw",
        user_id="scott",
        capture_id=overrides.pop("capture_id", "cap-1"),
        transcript="remember the milk",
        audio_path="/data/captures/cap-1.wav",
        content_type="audio/wav",
        database=GRAPH_DB,
        **overrides,
    )


# --------------------------------------------------------------------------- #
# 1. Short, explicit driver timeouts
# --------------------------------------------------------------------------- #


def test_graph_driver_is_built_with_explicit_timeouts() -> None:
    created: dict[str, Any] = {}

    class _Recorder:
        @staticmethod
        def driver(uri, auth, **kwargs):
            created.update(kwargs)
            created["auth"] = auth
            return object()

    import neo4j as real_neo4j

    original = real_neo4j.GraphDatabase
    real_neo4j.GraphDatabase = _Recorder
    try:
        graph_driver("bolt://graph:7687", "neo4j", "pw", policy=FAST_POLICY)
    finally:
        real_neo4j.GraphDatabase = original

    assert created["connection_timeout"] == FAST_POLICY.connect_timeout_seconds
    assert created["max_transaction_retry_time"] == FAST_POLICY.transaction_timeout_seconds
    assert created["auth"] == ("neo4j", "pw")


def test_driver_retry_time_never_exceeds_the_request_ceiling() -> None:
    policy = GraphWritePolicy(
        connect_timeout_seconds=2.0,
        transaction_timeout_seconds=30.0,
        request_timeout_seconds=4.0,
    )
    assert policy.max_transaction_retry_time == 4.0


def test_write_path_driver_carries_the_policy_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    _created, driver_kwargs = _install_driver(monkeypatch, behaviour="ok")

    _capture(policy=FAST_POLICY)

    assert driver_kwargs, "the write must build a driver through the policy seam"
    assert driver_kwargs[0]["connection_timeout"] == FAST_POLICY.connect_timeout_seconds
    assert driver_kwargs[0]["max_transaction_retry_time"] == FAST_POLICY.max_transaction_retry_time


def test_write_query_carries_a_server_side_transaction_timeout() -> None:
    from voice_agent.auth.neo4j_write_policy import graph_query

    query = graph_query("MERGE (n:X)", policy=FAST_POLICY)
    assert getattr(query, "text", query) == "MERGE (n:X)"
    assert getattr(query, "timeout", None) == FAST_POLICY.transaction_timeout_seconds


def test_capture_write_is_consumed_so_failures_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unconsumed auto-commit result is drained best-effort on session close and
    that drain swallows errors, so a failed write would be reported as saved."""
    created, _ = _install_driver(monkeypatch, behaviour="ok")
    results: list[_FakeResult] = []

    original_run = _FakeSession.run

    def spy(self, query: Any = None, **params: Any):
        result = original_run(self, query, **params)
        results.append(result)
        return result

    monkeypatch.setattr(_FakeSession, "run", spy)

    _capture(policy=FAST_POLICY)

    assert created and created[0].closed is True
    assert results, "the capture must issue a write query"
    assert all(result.consumed for result in results), "every write query must be consumed explicitly"


def test_consume_failure_is_reported_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_driver(monkeypatch, behaviour="fail")

    with pytest.raises(RuntimeError, match="could not perform write"):
        _capture(policy=FAST_POLICY)


# --------------------------------------------------------------------------- #
# 2. The latency ceiling
# --------------------------------------------------------------------------- #


def test_bounded_graph_call_returns_success_with_a_value() -> None:
    outcome = bounded_graph_call(lambda: 42, policy=FAST_POLICY, label="probe")
    assert outcome.ok is True
    assert outcome.value == 42
    assert outcome.timed_out is False


def test_bounded_graph_call_reports_failure_without_raising() -> None:
    def boom() -> None:
        raise ValueError("nope")

    outcome = bounded_graph_call(boom, policy=FAST_POLICY)
    assert outcome.status == "failed"
    assert "ValueError: nope" in (outcome.error or "")
    assert isinstance(outcome.exc, ValueError)


def test_hung_graph_write_is_abandoned_at_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A graph that accepts and never answers must not hold the caller longer than
    ``request_timeout_seconds`` — before this, it held it forever."""
    _install_driver(monkeypatch, behaviour="hang", hang_seconds=5.0)

    started = time.perf_counter()
    with pytest.raises(GraphWriteTimeout) as excinfo:
        _capture(policy=FAST_POLICY)
    elapsed = time.perf_counter() - started

    assert elapsed < FAST_POLICY.request_timeout_seconds * 3
    assert "exceeded" in str(excinfo.value)
    assert str(FAST_POLICY.request_timeout_seconds) in str(excinfo.value)
    # A timeout is still a RuntimeError for existing `except RuntimeError` handlers.
    assert isinstance(excinfo.value, RuntimeError)


def test_capture_route_stays_within_the_ceiling_when_the_graph_hangs(tmp_path, monkeypatch) -> None:
    """POST /capture is the user-facing half of the plan: it must answer, report
    "not saved to graph", and queue the capture while the graph is hung."""
    created, driver_kwargs = _install_driver(monkeypatch, behaviour="hang", hang_seconds=5.0)
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    config = AppConfig(
        neo4j=Neo4jConfig(
            uri="bolt://graph:7687",
            user="neo4j",
            password="pw",
            database="neo4j",
            connect_timeout_seconds=FAST_POLICY.connect_timeout_seconds,
            transaction_timeout_seconds=FAST_POLICY.transaction_timeout_seconds,
            request_timeout_seconds=FAST_POLICY.request_timeout_seconds,
            circuit_open_seconds=FAST_POLICY.circuit_open_seconds,
        ),
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs"), workspace_dir=str(tmp_path / "ws")),
    )
    client = TestClient(create_app(config))
    wav = tmp_path / "v.wav"
    write_wav(wav, (0.3 * np.sin(2 * np.pi * 220 * np.arange(16000 * 2) / 16000)).astype(np.float32), 16000)

    started = time.perf_counter()
    response = client.post(
        "/capture",
        files={"audio": ("v.wav", wav.read_bytes(), "audio/wav")},
        data={"user_id": "scott", "transcript": "remember the milk", "client_capture_id": "cli-hung"},
    )
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    body = response.json()
    # Ceiling plus transcription headroom; the point is that it is bounded at all.
    assert elapsed < FAST_POLICY.request_timeout_seconds + 8
    assert body["ok"] is True
    assert body["transcript"] == "remember the milk"
    assert body["graph_saved"] is False
    assert body["graph_error"]

    outbox = client.app.state.graph_outbox
    keys = [item.idempotency_key for item in outbox.list_due(limit=10)]
    assert "server:cli-hung" in keys

    # Second capture must not pay the ceiling again: the write circuit is open.
    driver_count = len(created)
    started = time.perf_counter()
    second = client.post("/capture", data={"user_id": "scott", "transcript": "second", "client_capture_id": "cli-2"})
    second_elapsed = time.perf_counter() - started
    assert second.status_code == 200
    assert second.json()["graph_saved"] is False
    assert second_elapsed < elapsed
    assert len(created) == driver_count, "an open circuit must not touch the network"
    assert driver_kwargs[0]["connection_timeout"] == FAST_POLICY.connect_timeout_seconds


def test_hung_graph_store_construction_and_reads_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The verify path builds a store per request. Construction plus the active-record
    read must stay inside the ceiling, and only the first call may pay it."""
    _install_driver(monkeypatch, behaviour="hang", hang_seconds=5.0)

    def build() -> tuple[float, float]:
        store = VoiceprintGraphStore(GRAPH_URI, "neo4j", "pw", GRAPH_DB, policy=FAST_POLICY)
        ctor_done = time.perf_counter()
        try:
            store.get_active_records("scott")
        except Exception:
            pass
        return ctor_done, time.perf_counter()

    started = time.perf_counter()
    ctor_done, read_done = build()
    total = read_done - started

    assert total < FAST_POLICY.request_timeout_seconds * 3
    # Subsequent requests (verify builds a fresh store every time) pay nothing.
    started = time.perf_counter()
    ctor_done2, read_done2 = build()
    assert read_done2 - started < 0.2
    assert ctor_done2 - started < 0.2


def test_circuit_window_matches_the_configured_open_seconds() -> None:
    """A trip lasts exactly ``circuit_open_seconds`` — not double, not forever."""
    from voice_agent.auth.neo4j_write_policy import endpoint_status

    key = ("write", GRAPH_URI, "neo4j", GRAPH_DB)
    guarded_graph_call(key, _raise_value_error, policy=FAST_POLICY, label="fail")

    opened = endpoint_status(key, policy=FAST_POLICY)
    assert opened["circuit_open"] is True
    assert 0 < opened["reopen_in_s"] <= FAST_POLICY.circuit_open_seconds
    assert opened["failures"] == 1

    time.sleep(FAST_POLICY.circuit_open_seconds + 0.05)
    assert endpoint_status(key, policy=FAST_POLICY)["circuit_open"] is False


def _raise_value_error() -> None:
    raise ValueError("nope")


def test_circuit_breaker_opens_after_one_failure_and_closes_on_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_driver(monkeypatch, behaviour="fail")
    key = ("write", GRAPH_URI, "neo4j", GRAPH_DB)

    with pytest.raises(RuntimeError):
        _capture(policy=FAST_POLICY)

    # The next call short-circuits: same error class, but no network attempt.
    def _explode() -> None:  # pragma: no cover - must never run
        raise AssertionError("circuit should have short-circuited")

    outcome = guarded_graph_call(key, _explode, policy=FAST_POLICY, label="second")
    assert outcome.status == "skipped"
    assert "circuit open" in (outcome.error or "")

    # After the circuit window the graph is tried again, and a success clears it.
    time.sleep(FAST_POLICY.circuit_open_seconds + 0.05)
    _install_driver(monkeypatch, behaviour="ok")
    _capture(policy=FAST_POLICY)
    outcome = guarded_graph_call(key, lambda: "ok", policy=FAST_POLICY, label="third")
    assert outcome.ok is True


def test_circuit_breaker_does_not_confuse_a_failed_read_with_a_failed_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read and write circuits are separate keys: a graph that fails one of them must
    not shunt the other."""
    read_key = ("read", GRAPH_URI, "neo4j", GRAPH_DB)
    write_key = ("write", GRAPH_URI, "neo4j", GRAPH_DB)

    def graph_call() -> None:
        driver = graph_driver(GRAPH_URI, "neo4j", "pw", policy=FAST_POLICY)
        try:
            with driver.session(database=GRAPH_DB) as session:
                session.run("MATCH (n) RETURN n").consume()
        finally:
            driver.close()

    _install_driver(monkeypatch, behaviour="fail")
    read_outcome = guarded_graph_call(read_key, graph_call, policy=FAST_POLICY, label="read")
    assert not read_outcome.ok

    # Reads now fail fast, but a graph that rejects reads must still get writes.
    assert guarded_graph_call(read_key, graph_call, policy=FAST_POLICY, label="read again").status == "skipped"
    _install_driver(monkeypatch, behaviour="ok")
    write_outcome = guarded_graph_call(write_key, graph_call, policy=FAST_POLICY, label="write")
    assert write_outcome.status == "saved"
    assert write_outcome.ok is True


# --------------------------------------------------------------------------- #
# 3. Failed writes are queued for retry
# --------------------------------------------------------------------------- #


def test_failed_capture_write_is_queued_in_the_outbox(tmp_path, monkeypatch) -> None:
    _install_driver(monkeypatch, behaviour="fail")
    outbox = GraphOutbox(tmp_path / "results.sqlite")

    with pytest.raises(RuntimeError):
        _capture(outbox=outbox, policy=FAST_POLICY)

    items = outbox.list_due(limit=10)
    assert len(items) == 1
    assert items[0].kind == "capture"
    assert items[0].idempotency_key == "server:cap-1"
    assert items[0].payload["transcript"] == "remember the milk"
    assert "could not perform write" in items[0].last_error


def test_timed_out_capture_write_is_queued_in_the_outbox(tmp_path, monkeypatch) -> None:
    """A timeout is a failed write: the capture must not just be dropped."""
    _install_driver(monkeypatch, behaviour="hang", hang_seconds=5.0)
    outbox = GraphOutbox(tmp_path / "results.sqlite")

    with pytest.raises(GraphWriteTimeout):
        _capture(outbox=outbox, policy=FAST_POLICY)

    item = outbox.get_by_key("server:cap-1")
    assert item is not None
    assert item.status == "pending"
    assert "exceeded" in item.last_error


def test_replay_drains_the_outbox_with_the_same_policy(tmp_path, monkeypatch) -> None:
    """The replay worker uses the enforced timeouts too, so one hung item cannot
    stall every item behind it."""
    outbox = GraphOutbox(tmp_path / "results.sqlite")
    outbox.enqueue(kind="capture", idempotency_key="server:cap-1", payload={
        "user_id": "scott",
        "capture_id": "cap-1",
        "transcript": "one",
        "audio_path": "",
        "content_type": "text/plain",
    })
    outbox.enqueue(kind="capture", idempotency_key="server:cap-2", payload={
        "user_id": "scott",
        "capture_id": "cap-2",
        "transcript": "two",
        "audio_path": "",
        "content_type": "text/plain",
    })
    _install_driver(monkeypatch, behaviour="hang", hang_seconds=5.0)

    from voice_agent.server.graph_outbox import replay_graph_outbox_items

    started = time.perf_counter()
    result = replay_graph_outbox_items(
        outbox,
        neo4j_uri="bolt://graph:7687",
        neo4j_user="neo4j",
        neo4j_password="pw",
        policy=FAST_POLICY,
    )
    elapsed = time.perf_counter() - started

    assert result["processed"] == 2
    assert result["succeeded"] == 0
    assert result["failed"] == 2
    assert elapsed < FAST_POLICY.request_timeout_seconds * 2 * 2
    # Both items stay queued, with the timeout recorded for the next sweep.
    assert outbox.due_count(now_ms=outbox.now_ms() + 10 * 60 * 1000) == 2


def test_replay_succeeds_and_marks_items_done(tmp_path, monkeypatch) -> None:
    outbox = GraphOutbox(tmp_path / "results.sqlite")
    outbox.enqueue(kind="capture", idempotency_key="server:cap-1", payload={
        "user_id": "scott",
        "capture_id": "cap-1",
        "transcript": "one",
        "audio_path": "",
        "content_type": "text/plain",
    })
    _install_driver(monkeypatch, behaviour="ok")

    from voice_agent.server.graph_outbox import replay_graph_outbox_items

    result = replay_graph_outbox_items(
        outbox,
        neo4j_uri="bolt://graph:7687",
        neo4j_user="neo4j",
        neo4j_password="pw",
        policy=FAST_POLICY,
    )

    assert result["ok"] is True
    assert result["succeeded"] == 1
    assert outbox.get_by_key("server:cap-1").status == "succeeded"


def test_verify_path_registry_falls_back_to_sqlite_when_the_graph_hangs(tmp_path, monkeypatch) -> None:
    """``POST /auth/verify`` scores against a registry that prefers the graph. With the
    graph hung, verify must still answer from the local store, inside the ceiling."""
    from voice_agent.auth.registry import VoiceprintRegistry

    _install_driver(monkeypatch, behaviour="hang", hang_seconds=5.0)
    config = AppConfig(
        neo4j=Neo4jConfig(
            uri=GRAPH_URI,
            user="neo4j",
            password="pw",
            database=GRAPH_DB,
            connect_timeout_seconds=FAST_POLICY.connect_timeout_seconds,
            transaction_timeout_seconds=FAST_POLICY.transaction_timeout_seconds,
            request_timeout_seconds=FAST_POLICY.request_timeout_seconds,
            circuit_open_seconds=FAST_POLICY.circuit_open_seconds,
        ),
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs")),
    )
    db_path = Path(config.paths.artifacts_dir) / "results.sqlite"
    registry = VoiceprintRegistry(db_path, config)
    registry.db.save_voiceprint(
        user_id="scott",
        embedding_mean=[0.1, 0.2, 0.3],
        samples={"samples": []},
        threshold=0.75,
    )

    started = time.perf_counter()
    records = registry.get_all_for_user("scott")
    elapsed = time.perf_counter() - started

    assert len(records) == 1
    assert list(records[0]["embedding"]) == [0.1, 0.2, 0.3]
    assert records[0]["threshold"] == 0.75
    assert elapsed < FAST_POLICY.request_timeout_seconds * 2
    # And the candidate search degrades to "no graph candidates" rather than raising.
    assert registry.get_historical_candidates("scott", [0.1, 0.2, 0.3]) == []


# --------------------------------------------------------------------------- #
# 4. saved locally vs saved to graph
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("kwargs", "state", "pending"),
    [
        ({"saved": True}, "saved", False),
        ({"saved": False, "queued": True}, GRAPH_SAVE_PENDING, True),
        ({"saved": False}, "failed", False),
        ({"saved": False, "configured": False}, "not_configured", False),
    ],
)
def test_graph_save_signal_states(kwargs: dict, state: str, pending: bool) -> None:
    signal = graph_save_signal(**kwargs)
    assert signal["graph_state"] == state
    assert signal["graph_pending"] is pending
    assert signal["graph_saved"] is bool(kwargs.get("saved"))
    assert signal["graph_save"]


def test_graph_save_signal_clears_the_error_once_saved() -> None:
    assert graph_save_signal(saved=True, error="boom")["graph_error"] is None
    assert graph_save_signal(saved=False, error="boom")["graph_error"] == "boom"


def test_capture_response_distinguishes_local_from_graph_save(tmp_path, monkeypatch) -> None:
    """The client contract: `graph_saved` false plus a queued capture means "saved
    locally, pending in the graph", never a silent loss and never a false success."""
    _install_driver(monkeypatch, behaviour="fail")
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    config = AppConfig(
        neo4j=Neo4jConfig(
            uri="bolt://graph:7687",
            user="neo4j",
            password="pw",
            database="neo4j",
            connect_timeout_seconds=FAST_POLICY.connect_timeout_seconds,
            transaction_timeout_seconds=FAST_POLICY.transaction_timeout_seconds,
            request_timeout_seconds=FAST_POLICY.request_timeout_seconds,
            circuit_open_seconds=FAST_POLICY.circuit_open_seconds,
        ),
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs"), workspace_dir=str(tmp_path / "ws")),
    )
    client = TestClient(create_app(config))

    failed = client.post("/capture", data={"user_id": "scott", "transcript": "local only"}).json()
    assert failed["graph_saved"] is False
    assert failed["graph_error"]
    # The local artifact is there regardless of the graph.
    assert failed["capture_id"]
    assert (Path(config.paths.capture_dir or Path(config.paths.artifacts_dir) / "captures")).exists()

    outbox = client.app.state.graph_outbox
    queued = outbox.get_by_key(f"server:{failed['capture_id']}")
    assert queued is not None, "a failed capture write must be replayable"
    signal = graph_save_signal(saved=False, error=failed["graph_error"], queued=queued is not None)
    assert signal["graph_state"] == GRAPH_SAVE_PENDING
    assert signal["graph_save"] == "saved locally; queued for the graph"


def test_capture_response_reports_graph_save_when_the_graph_accepts(tmp_path, monkeypatch) -> None:
    _install_driver(monkeypatch, behaviour="ok")
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    config = AppConfig(
        neo4j=Neo4jConfig(uri="bolt://graph:7687", user="neo4j", password="pw", database="neo4j"),
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs"), workspace_dir=str(tmp_path / "ws")),
    )
    client = TestClient(create_app(config))

    body = client.post("/capture", data={"user_id": "scott", "transcript": "to the graph"}).json()

    assert body["graph_saved"] is True
    assert body["graph_error"] is None
    # Nothing queued when the graph took it.
    assert client.app.state.graph_outbox.list_due(limit=10) == []


# --------------------------------------------------------------------------- #
# 5. Observability + configuration
# --------------------------------------------------------------------------- #


def test_status_publishes_the_enforced_timeouts(tmp_path, monkeypatch) -> None:
    from voice_agent.server.readiness import graph_write_status

    config = AppConfig(
        neo4j=Neo4jConfig(
            uri=GRAPH_URI,
            user="neo4j",
            password="pw",
            database=GRAPH_DB,
            connect_timeout_seconds=1.5,
            transaction_timeout_seconds=2.5,
            request_timeout_seconds=3.5,
            circuit_open_seconds=7.0,
        ),
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs")),
    )

    # A stub probe, not the process-wide one: this test is about the reported
    # values, and a live probe would poison readiness state for other tests.
    class _StubProbe:
        def policy(self, cfg: AppConfig) -> GraphWritePolicy:
            return GraphWritePolicy.from_config(cfg.neo4j)

        def request_refresh(self, cfg: AppConfig) -> bool:
            return False

        def snapshot(self, cfg: AppConfig) -> dict[str, Any]:
            return {
                "write_ready": True,
                "write_reason": None,
                "probed": True,
                "checked_at_ms": 1,
                "latency_ms": 1.0,
                "age_ms": 0,
            }

    status = graph_write_status(config, _StubProbe())

    assert status["timeouts"] == {
        "connect_timeout_seconds": 1.5,
        "transaction_timeout_seconds": 2.5,
        "request_timeout_seconds": 3.5,
        "circuit_open_seconds": 7.0,
    }
    assert status["blocking"] is False
    assert "circuit_open" in status["write_circuit"]


def test_readiness_report_publishes_the_enforced_timeouts(tmp_path, monkeypatch) -> None:
    from voice_agent.server.readiness import build_readiness_report

    config = AppConfig(
        neo4j=Neo4jConfig(uri=GRAPH_URI, user="neo4j", password="pw", database=GRAPH_DB),
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs"), capture_dir=str(tmp_path / "captures")),
    )
    report = build_readiness_report(config, graph_probe=_NeverProbe())
    graph = report["checks"]["memory_graph"]

    assert graph["timeouts"] == GraphWritePolicy.from_config(config.neo4j).to_dict()
    assert graph["blocking"] is False
    assert report["ok"] is True or "memory_graph" in report["degraded"]


class _NeverProbe:
    """Readiness probe that answers from a constant, so no network is touched."""

    def policy(self, config: AppConfig) -> GraphWritePolicy:
        return GraphWritePolicy.from_config(config.neo4j)

    def request_refresh(self, config: AppConfig) -> bool:
        return False

    def snapshot(self, config: AppConfig) -> dict[str, Any]:
        return {
            "write_ready": False,
            "write_reason": "probe stubbed",
            "probed": True,
            "checked_at_ms": 1,
            "latency_ms": 0.0,
            "age_ms": 0,
        }


def test_env_overrides_the_graph_timeouts(monkeypatch) -> None:
    from voice_agent.config import load_config

    monkeypatch.setenv("NEO4J_CONNECT_TIMEOUT_SECONDS", "1.25")
    monkeypatch.setenv("NEO4J_TRANSACTION_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("NEO4J_REQUEST_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("NEO4J_CIRCUIT_OPEN_SECONDS", "9")

    config = load_config(None)

    policy = GraphWritePolicy.from_config(config.neo4j)
    assert policy.connect_timeout_seconds == 1.25
    assert policy.transaction_timeout_seconds == 2.5
    assert policy.request_timeout_seconds == 3.0
    assert policy.circuit_open_seconds == 9.0


def test_shipped_defaults_are_short_enough_for_a_request_path() -> None:
    """Guard rail: the defaults are the numbers quoted in the plan, and the ceiling
    must stay under the driver's 30 s default and above the transaction budget."""
    from voice_agent.auth.neo4j_write_policy import GRAPH_WRITE_POLICY

    assert GRAPH_WRITE_POLICY.connect_timeout_seconds == 2.0
    assert GRAPH_WRITE_POLICY.transaction_timeout_seconds == 3.0
    assert GRAPH_WRITE_POLICY.request_timeout_seconds == 4.0
    assert GRAPH_WRITE_POLICY.request_timeout_seconds >= GRAPH_WRITE_POLICY.connect_timeout_seconds
    assert GRAPH_WRITE_POLICY.max_transaction_retry_time <= GRAPH_WRITE_POLICY.request_timeout_seconds


def test_abandoned_write_thread_does_not_hold_the_process() -> None:
    """The abandoned thread is a daemon: a hung graph must not block shutdown."""
    finished = threading.Event()

    def hang() -> None:
        time.sleep(10)
        finished.set()

    outcome = bounded_graph_call(hang, policy=FAST_POLICY, label="hang")
    assert outcome.timed_out is True
    assert finished.wait(0.05) is False
    assert [t for t in threading.enumerate() if t.name == "sophia-graph-hang"][0].daemon is True

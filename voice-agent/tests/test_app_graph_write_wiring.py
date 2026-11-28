"""The last raw Neo4j call sites in ``server/app.py`` obey the write policy (plan §7).

Every graph call reached from a request handler goes through
``neo4j_write_policy``: a driver with explicit connect/transaction timeouts, a hard
``request_timeout_seconds`` ceiling on a daemon thread, and a per-endpoint circuit
breaker. Two properties are asserted here that are easy to lose again:

1. **A write result is consumed.** An unconsumed auto-commit result is only drained
   best-effort by ``Session.close()``, and that drain swallows its own errors. A
   capture write that failed during close was therefore reported ``graph_saved:
   true`` and never queued. The fake driver below reproduces exactly that, so the
   tests fail if any write stops consuming its result.
2. **A bounded call cannot be awaited unbounded.** The UI-event log on the verify
   path and the meeting history routes are bounded by the same ceiling as a capture
   write, and a hung graph is answered within it.

Deterministic: the driver is a fake, a "hung" graph blocks on an ``Event`` that the
test releases (no sleeps, no sockets, no real Neo4j).
"""

from __future__ import annotations

import ast
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from voice_agent.auth import voiceprint_graph
from voice_agent.auth.neo4j_write_policy import GraphWritePolicy, clear_graph_breakers
from voice_agent.auth.voiceprint_graph import VoiceprintGraphStore
from voice_agent.config import AppConfig, Neo4jConfig, PathsConfig
from voice_agent.server import app as app_module
from voice_agent.server.app import create_app
from voice_agent.util.audio import write_wav

# Shaped like the shipped policy (2s connect / 3s transaction / 4s ceiling / 5s
# circuit) but fast enough to keep the suite quick. The assertions below are all
# "bounded", never "took exactly N seconds".
FAST_POLICY = GraphWritePolicy(
    connect_timeout_seconds=0.2,
    transaction_timeout_seconds=0.25,
    request_timeout_seconds=0.25,
    circuit_open_seconds=0.25,
)
# The ceiling a route must respect is 0.25 s; anything under this cannot be a
# driver's 30 s default connection timeout or an unbounded wait.
UNBOUNDED_MARKER_SECONDS = 5.0

GRAPH_URI = "bolt://graph:7687"
GRAPH_DB = "neo4j"

WRITE_AT_CLOSE_ERROR = RuntimeError("ServiceUnavailable: could not perform write")

HISTORY_ROWS = [
    {
        "id": "m1",
        "duration_s": 12.5,
        "num_speakers": 2,
        "transcript": "hello graph",
        "summary": None,
        "created_at": "2026-01-01T00:00:00",
        "seg_count": 3,
    },
]
DETAIL_ROW = {
    "id": "m1",
    "duration_s": 12.5,
    "num_speakers": 2,
    "transcript": "hello graph",
    "summary": "a summary",
    "created_at": "2026-01-01T00:00:00",
    "segments": [
        {"idx": 0, "start": 0.0, "end": 1.0, "speaker": 0, "transcript": "hi", "confidence": 0.9},
        {"idx": None, "start": 1.0, "end": 2.0, "speaker": 0, "transcript": "dropped", "confidence": 0.1},
    ],
}


def _rows_for(text: str) -> list[dict[str, Any]]:
    if "SHOW DATABASES" in text:
        return [{"name": "neo4j"}, {"name": "system"}]
    if "collect(" in text:
        return [dict(DETAIL_ROW)]
    if "MATCH (m:Meeting)" in text:
        return [dict(row) for row in HISTORY_ROWS]
    return []


# --------------------------------------------------------------------------- #
# Fake driver
# --------------------------------------------------------------------------- #


class _FakeResult:
    """Stand-in for ``neo4j.Result``.

    ``consume_error`` models the failure this file exists for: a write whose error
    only appears when the driver pulls the result. With ``consume()`` the caller
    sees it; without it, the error surfaces inside ``Session.close()``'s best-effort
    drain, which swallows it.
    """

    def __init__(self, rows: list[dict[str, Any]], consume_error: BaseException | None) -> None:
        self._rows = rows
        self._consume_error = consume_error
        self.consumed = False
        self.drained_at_close = False

    def consume(self) -> _FakeResult:
        self.consumed = True
        if self._consume_error is not None:
            raise self._consume_error
        return self

    def single(self, strict: bool = False) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def data(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _FakeSession:
    """Fake session that behaves like the driver's on close.

    ``Session.close()`` drains results the caller left unconsumed, best-effort: the
    drain's errors are swallowed. This is modelled explicitly so a test can show
    what a non-consuming caller would have missed.
    """

    def __init__(
        self,
        *,
        database: str | None,
        rows_for: Callable[[str], list[dict[str, Any]]],
        consume_error: BaseException | None = None,
        hang_on: str | None = None,
        gate: threading.Event | None = None,
    ) -> None:
        self.database = database
        self.results: list[_FakeResult] = []
        self.queries: list[str] = []
        self._rows_for = rows_for
        self._consume_error = consume_error
        self._hang_on = hang_on
        self._gate = gate

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: object) -> bool:
        for result in self.results:
            if result.consumed:
                continue
            result.drained_at_close = True
            try:
                result.consume()
            except Exception:
                pass  # the driver's best-effort drain swallows this
        return False

    def run(self, query: Any = None, **params: Any) -> _FakeResult:
        text = str(getattr(query, "text", query))
        self.queries.append(text)
        if self._hang_on and self._hang_on in text and self._gate is not None:
            # A graph that accepts and never answers. Bounded wait so a test that
            # forgets to release cannot pin a thread forever.
            self._gate.wait(30.0)
        result = _FakeResult(self._rows_for(text), self._consume_error)
        self.results.append(result)
        return result


class _FakeDriver:
    def __init__(self, **kwargs: Any) -> None:
        self._kwargs = kwargs
        self.sessions: list[_FakeSession] = []
        self.closed = False

    def session(self, database: str | None = None) -> _FakeSession:
        session = _FakeSession(database=database, **self._kwargs)
        self.sessions.append(session)
        return session

    def close(self) -> None:
        self.closed = True


def _install_driver(
    monkeypatch: pytest.MonkeyPatch,
    *,
    consume_error: BaseException | None = None,
    hang_on: str | None = None,
    rows_for: Callable[[str], list[dict[str, Any]]] = _rows_for,
) -> tuple[list[_FakeDriver], list[dict[str, Any]], threading.Event]:
    """Swap ``neo4j.GraphDatabase.driver`` for a recording fake.

    Patching there rather than at the policy helpers keeps ``graph_driver`` in the
    loop, so the enforced ``connection_timeout`` / ``max_transaction_retry_time``
    are proven to reach the driver.
    """
    import neo4j as real_neo4j

    created: list[_FakeDriver] = []
    driver_kwargs: list[dict[str, Any]] = []
    gate = threading.Event()
    _INSTALLED_GATES.append(gate)

    def factory(uri: str, auth: Any = None, **kwargs: Any) -> _FakeDriver:
        driver_kwargs.append(dict(kwargs))
        driver = _FakeDriver(
            rows_for=rows_for,
            consume_error=consume_error,
            hang_on=hang_on,
            gate=gate,
        )
        created.append(driver)
        return driver

    monkeypatch.setattr(real_neo4j.GraphDatabase, "driver", staticmethod(factory))
    return created, driver_kwargs, gate


# Gates from fake graphs the policy abandoned: released at teardown so the daemon
# threads they parked in finish instead of leaking past the test.
_INSTALLED_GATES: list[threading.Event] = []


@pytest.fixture(autouse=True)
def _clean_graph_state():
    """The breakers, the unreachable cache and the schema cache are process-global."""
    clear_graph_breakers()
    VoiceprintGraphStore._schema_bootstrapped.clear()
    voiceprint_graph._resolved_databases.clear()
    yield
    for gate in _INSTALLED_GATES:
        gate.set()
    _INSTALLED_GATES.clear()
    clear_graph_breakers()
    VoiceprintGraphStore._schema_bootstrapped.clear()
    voiceprint_graph._resolved_databases.clear()


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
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
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "ws"),
            capture_dir=str(tmp_path / "captures"),
        ),
    )
    return TestClient(create_app(config))


def _wav_bytes(path: Path, seconds: float = 1.0, sr: int = 16000) -> bytes:
    samples = (0.4 * np.sin(2 * np.pi * 220 * np.arange(int(seconds * sr)) / sr)).astype(np.float32)
    write_wav(path, samples, sr)
    return path.read_bytes()


def _events_of(client: TestClient, event_type: str) -> list[dict[str, Any]]:
    return [e.payload for e in client.app.state.events.snapshot() if e.type == event_type]


def _assert_drained_by_the_handler(sessions: list[_FakeSession]) -> None:
    """Every result was consumed *inside* the handler, not by the driver's close.

    ``consumed`` alone is not enough: the fake's close-time drain consumes too. Only
    ``drained_at_close`` distinguishes a write whose failure the caller actually saw
    from one the driver quietly finished on its way out.
    """
    results = [r for session in sessions for r in session.results]
    assert results, "no graph query was issued"
    assert all(r.consumed for r in results), "every graph result must be consumed"
    assert not any(
        r.drained_at_close for r in results
    ), "a result was left for Session.close()'s error-swallowing drain"


# --------------------------------------------------------------------------- #
# 1. The swallow-on-close trap
# --------------------------------------------------------------------------- #


def test_an_unconsumed_write_only_fails_at_close_where_the_driver_swallows_it() -> None:
    """Why consumption is mandatory, demonstrated on the fake itself.

    Nothing raises while the result is ignored, and the drain at close eats the
    error — so a caller that does not consume reports a clean success for a write
    that never happened.
    """
    session = _FakeSession(database=GRAPH_DB, rows_for=_rows_for, consume_error=WRITE_AT_CLOSE_ERROR)

    with session:
        result = session.run("MERGE (n:X)")
        assert result.consumed is False
    # Left to the driver's best-effort drain, which swallows its own errors.
    assert result.drained_at_close is True

    # Consumed explicitly, the same write reports the failure.
    second = _FakeSession(database=GRAPH_DB, rows_for=_rows_for, consume_error=WRITE_AT_CLOSE_ERROR)
    with second:
        written = second.run("MERGE (n:X)")
        with pytest.raises(RuntimeError, match="could not perform write"):
            written.consume()


# --------------------------------------------------------------------------- #
# 2. POST /capture: a queued write is distinguishable from a lost one
# --------------------------------------------------------------------------- #


def test_capture_write_failing_at_close_is_pending_and_queued(tmp_path, monkeypatch) -> None:
    """The regression this wiring exists for: this write fails, so it must never be
    reported as saved, and it must be durably queued for replay."""
    created, driver_kwargs, _gate = _install_driver(monkeypatch, consume_error=WRITE_AT_CLOSE_ERROR)
    client = _client(tmp_path, monkeypatch)

    response = client.post(
        "/capture",
        data={"user_id": "scott", "transcript": "remember the milk", "client_capture_id": "cli-close"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    # Not a silent success, not a silent loss.
    assert body["graph_saved"] is False
    assert body["graph_pending"] is True
    assert body["graph_state"] == "pending"
    assert body["graph_save"] == "saved locally; queued for the graph"
    assert "could not perform write" in body["graph_error"]
    # The capture itself is untouched: it is in the graph outbox, not in the graph.
    outbox = client.app.state.graph_outbox
    item = outbox.get_by_key("server:cli-close")
    assert item is not None, "a failed capture write must be replayable"
    assert item.status == "pending"
    assert item.payload["transcript"] == "remember the milk"

    # The failure surfaced through the explicit consume, not through a swallowed drain.
    capture_sessions = [
        s
        for driver in created
        for s in driver.sessions
        if any("SophiaCapture" in q for q in s.queries)
    ]
    assert capture_sessions, "the capture must issue a write query"
    _assert_drained_by_the_handler(capture_sessions)
    assert driver_kwargs[0]["connection_timeout"] == FAST_POLICY.connect_timeout_seconds
    assert driver_kwargs[0]["max_transaction_retry_time"] == FAST_POLICY.max_transaction_retry_time


def test_capture_that_cannot_be_queued_is_reported_failed_not_pending(tmp_path, monkeypatch) -> None:
    """A queued capture and a lost one look the same from the graph's side, so the
    response has to be told apart by what the outbox actually did."""
    _install_driver(monkeypatch, consume_error=WRITE_AT_CLOSE_ERROR)
    client = _client(tmp_path, monkeypatch)

    class _BrokenOutbox:
        def enqueue(self, **kwargs: Any) -> None:
            raise OSError("results.sqlite is gone")

    monkeypatch.setattr(app_module, "_graph_outbox", _BrokenOutbox())

    body = client.post(
        "/capture",
        data={"user_id": "scott", "transcript": "nowhere to go", "client_capture_id": "cli-lost"},
    ).json()

    assert body["graph_saved"] is False
    assert body["graph_pending"] is False
    assert body["graph_state"] == "failed"
    assert body["graph_save"] == "saved locally; graph write lost"
    assert body["graph_error"]


def test_capture_reports_saved_only_when_the_graph_committed(tmp_path, monkeypatch) -> None:
    created, _kwargs, _gate = _install_driver(monkeypatch)
    client = _client(tmp_path, monkeypatch)

    body = client.post(
        "/capture",
        data={"user_id": "scott", "transcript": "to the graph", "client_capture_id": "cli-ok"},
    ).json()

    assert body["graph_saved"] is True
    assert body["graph_state"] == "saved"
    assert body["graph_pending"] is False
    assert body["graph_error"] is None
    assert client.app.state.graph_outbox.list_due(limit=10) == []
    # A committed write is consumed too: otherwise a failure hiding until session
    # close would still be reported as a success.
    _assert_drained_by_the_handler(
        [
            s
            for driver in created
            for s in driver.sessions
            if any("SophiaCapture" in q for q in s.queries)
        ]
    )


def test_capture_without_neo4j_says_not_configured_rather_than_failed(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    config = AppConfig(paths=PathsConfig(artifacts_dir=str(tmp_path / "runs"), capture_dir=str(tmp_path / "captures")))
    client = TestClient(create_app(config))

    body = client.post("/capture", data={"user_id": "scott", "transcript": "local only"}).json()

    assert body["graph_saved"] is False
    assert body["graph_state"] == "not_configured"
    assert body["graph_pending"] is False
    assert body["graph_save"] == "saved locally; no graph configured"


# --------------------------------------------------------------------------- #
# 3. The verify path's UI-event log honours the same ceiling
# --------------------------------------------------------------------------- #


def _stub_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the STT/embedding half of verify so the graph write is the subject."""

    def fake_verify(config, session_id: str, user_id: str, samples, sr) -> dict[str, Any]:
        return {
            "accepted": True,
            "score": 0.91,
            "match_source": "graph",
            "user_id": user_id,
            "session_id": session_id,
            "ts_ms": 1_700_000_000_000,
        }

    monkeypatch.setattr(app_module, "verify_audio_segment", fake_verify)


def test_verify_ui_event_logging_is_bounded_by_the_request_ceiling(tmp_path, monkeypatch) -> None:
    """The event log runs on the verify path, so a blackholed graph must not hold
    the answer. Before the policy it built its driver inline with the 30 s default."""
    _created, _kwargs, gate = _install_driver(monkeypatch, hang_on="SophiaVoiceUiEvent")
    _stub_verify(monkeypatch)
    client = _client(tmp_path, monkeypatch)
    wav = _wav_bytes(tmp_path / "verify.wav")

    started = time.perf_counter()
    try:
        response = client.post(
            "/auth/verify",
            files={"audio": ("verify.wav", wav, "audio/wav")},
            data={"user_id": "scott", "session_id": "mobile"},
        )
        elapsed = time.perf_counter() - started
    finally:
        gate.set()

    assert response.status_code == 200
    body = response.json()
    # The graph did not take the event, and the route says so instead of claiming it.
    assert body["accepted"] is True
    assert body["neo4j_logged"] is False
    assert elapsed < UNBOUNDED_MARKER_SECONDS, "a hung graph must not hold the verify answer"
    assert elapsed >= FAST_POLICY.request_timeout_seconds * 0.5, "the ceiling, not an early skip, is what stopped it"
    errors = _events_of(client, "neo4j_voice_ui_event_error")
    assert errors, "a write that did not happen must be reported on the bus"
    assert "exceeded" in errors[-1]["error"]


def test_verify_ui_event_write_uses_the_policy_driver_and_consumes_its_result(tmp_path, monkeypatch) -> None:
    created, driver_kwargs, _gate = _install_driver(monkeypatch)
    _stub_verify(monkeypatch)
    client = _client(tmp_path, monkeypatch)
    wav = _wav_bytes(tmp_path / "verify.wav")

    body = client.post(
        "/auth/verify",
        files={"audio": ("verify.wav", wav, "audio/wav")},
        data={"user_id": "scott", "session_id": "mobile"},
    ).json()

    assert body["neo4j_logged"] is True
    assert driver_kwargs, "the UI event write must build a driver through the policy seam"
    assert driver_kwargs[0]["connection_timeout"] == FAST_POLICY.connect_timeout_seconds
    assert driver_kwargs[0]["max_transaction_retry_time"] == FAST_POLICY.max_transaction_retry_time

    event_sessions = [
        s
        for driver in created
        for s in driver.sessions
        if any("SophiaVoiceUiEvent" in q for q in s.queries)
    ]
    assert event_sessions, "the UI event write must reach the graph"
    for session in event_sessions:
        _assert_drained_by_the_handler([session])
        assert session.database == GRAPH_DB
    assert all(driver.closed for driver in created), "every driver is closed, even on failure"


def test_verify_ui_event_logging_shares_the_write_circuit_with_captures(tmp_path, monkeypatch) -> None:
    """One outage, one breaker: while the graph is down the UI event log must stop
    touching the network instead of paying a connect timeout on every verify."""
    created, _kwargs, _gate = _install_driver(monkeypatch, consume_error=WRITE_AT_CLOSE_ERROR)
    _stub_verify(monkeypatch)
    client = _client(tmp_path, monkeypatch)
    wav = _wav_bytes(tmp_path / "verify.wav")

    capture = client.post(
        "/capture",
        data={"user_id": "scott", "transcript": "first", "client_capture_id": "cli-circuit"},
    ).json()
    assert capture["graph_saved"] is False, "the capture write is what trips the breaker"
    drivers_after_capture = len(created)

    body = client.post(
        "/auth/verify",
        files={"audio": ("verify.wav", wav, "audio/wav")},
        data={"user_id": "scott", "session_id": "mobile"},
    ).json()

    assert body["neo4j_logged"] is False
    errors = _events_of(client, "neo4j_voice_ui_event_error")
    assert errors and "circuit open" in errors[-1]["error"]
    # Only the verify path's own store construction may touch the graph; the UI event
    # write itself was short-circuited.
    assert len(created) - drivers_after_capture <= 1


# --------------------------------------------------------------------------- #
# 4. The meeting history routes go through the policy
# --------------------------------------------------------------------------- #


def test_meeting_history_and_detail_build_their_driver_through_the_policy(tmp_path, monkeypatch) -> None:
    created, driver_kwargs, _gate = _install_driver(monkeypatch)
    client = _client(tmp_path, monkeypatch)

    history = client.get("/meeting/history?limit=5").json()

    assert history["meetings"] == [
        {
            "id": "m1",
            "duration_s": 12.5,
            "num_speakers": 2,
            "transcript": "hello graph",
            "has_summary": False,
            "segment_count": 3,
            "created_at": "2026-01-01T00:00:00",
        }
    ]
    assert history["graph_read_state"] == "saved"
    assert driver_kwargs[0]["connection_timeout"] == FAST_POLICY.connect_timeout_seconds
    assert driver_kwargs[0]["max_transaction_retry_time"] == FAST_POLICY.max_transaction_retry_time

    detail = client.get("/meeting/history/m1").json()
    assert detail["id"] == "m1"
    assert detail["summary"] == "a summary"
    # The segment without an index is dropped, as before.
    assert [s["idx"] for s in detail["segments"]] == [0]
    assert detail["graph_read_state"] == "saved"

    history_sessions = [
        s for driver in created for s in driver.sessions if any("MATCH (m:Meeting)" in q for q in s.queries)
    ]
    assert history_sessions
    for session in history_sessions:
        _assert_drained_by_the_handler([session])
        assert session.database == GRAPH_DB
    assert all(driver.closed for driver in created)


def test_meeting_history_not_found_keeps_its_shape(tmp_path, monkeypatch) -> None:
    _install_driver(monkeypatch, rows_for=lambda text: [])
    client = _client(tmp_path, monkeypatch)

    body = client.get("/meeting/history/missing").json()

    assert body["error"] == "Meeting not found"
    assert body["graph_read_state"] == "saved"


def test_meeting_history_routes_answer_within_the_ceiling_when_the_graph_hangs(tmp_path, monkeypatch) -> None:
    _created, _kwargs, gate = _install_driver(monkeypatch, hang_on="MATCH (m:Meeting)")
    client = _client(tmp_path, monkeypatch)

    try:
        started = time.perf_counter()
        history = client.get("/meeting/history").json()
        history_elapsed = time.perf_counter() - started

        started = time.perf_counter()
        detail = client.get("/meeting/history/m1").json()
        detail_elapsed = time.perf_counter() - started
    finally:
        gate.set()

    assert history["meetings"] == []
    assert "exceeded" in history["error"]
    assert history["graph_read_state"] == "timeout"
    assert history_elapsed < UNBOUNDED_MARKER_SECONDS

    assert detail["graph_read_state"] in {"timeout", "skipped"}
    assert detail["error"]
    assert detail_elapsed < UNBOUNDED_MARKER_SECONDS


def test_meeting_history_reports_an_unreachable_graph_instead_of_an_empty_history(tmp_path, monkeypatch) -> None:
    _install_driver(monkeypatch, consume_error=RuntimeError("ServiceUnavailable: could not perform read"))
    client = _client(tmp_path, monkeypatch)

    body = client.get("/meeting/history").json()

    assert body["meetings"] == []
    assert body["graph_read_state"] == "failed"
    assert "could not perform read" in body["error"]


def test_meeting_delete_consumes_the_write_and_reports_the_save(tmp_path, monkeypatch) -> None:
    created, driver_kwargs, _gate = _install_driver(monkeypatch)
    client = _client(tmp_path, monkeypatch)
    assert client.post("/auth/login", json={"passphrase": "test-pass"}).status_code == 200

    body = client.delete("/meeting/history/m1").json()

    assert body["ok"] is True
    assert body["meeting_id"] == "m1"
    assert body["graph_saved"] is True
    assert body["graph_state"] == "saved"
    assert driver_kwargs[0]["connection_timeout"] == FAST_POLICY.connect_timeout_seconds
    delete_sessions = [
        s for driver in created for s in driver.sessions if any("DETACH DELETE" in q for q in s.queries)
    ]
    assert delete_sessions, "the delete must reach the graph"
    _assert_drained_by_the_handler(delete_sessions)


def test_meeting_delete_does_not_report_success_when_the_write_only_fails_at_close(tmp_path, monkeypatch) -> None:
    """`ok: True` for a delete that never happened is the same lie the capture path
    used to tell, so the delete consumes its result or reports a failure."""
    _install_driver(monkeypatch, consume_error=WRITE_AT_CLOSE_ERROR)
    client = _client(tmp_path, monkeypatch)
    assert client.post("/auth/login", json={"passphrase": "test-pass"}).status_code == 200

    response = client.delete("/meeting/history/m1")

    assert response.status_code == 500
    assert "could not perform write" in response.json()["detail"]


# --------------------------------------------------------------------------- #
# 5. Source-level audit: the pattern cannot come back quietly
# --------------------------------------------------------------------------- #

_CONSUMING_METHODS = {"consume", "single", "data", "peek", "value", "fetch"}
# Ways a result handed to a local name still gets drained by this module.
_DRAINING_CALLS = {"list", "tuple", "sorted", "len", "dict", "sum", "any", "all"}


def _app_source() -> str:
    return Path(app_module.__file__).read_text()


def test_app_builds_every_driver_through_the_write_policy() -> None:
    """No raw ``GraphDatabase.driver(...)`` in the request path any more.

    Every driver in app.py must come from ``neo4j_write_policy.graph_driver``, which
    is the only place the enforced connect/transaction timeouts are applied.
    """
    source = _app_source()
    assert "GraphDatabase" not in source, "app.py must go through graph_driver(), not the raw driver factory"
    assert "from ..auth.neo4j_write_policy import" in source
    for seam in ("graph_driver", "graph_query", "guarded_graph_call", "GraphWritePolicy.from_config"):
        assert seam in source, f"{seam} must be used from app.py"


def _is_session_run(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in {"sess", "session"}
    )


def _unconsumed_runs_in_scope(scope: ast.AST) -> list[str]:
    """Session writes in one scope that no code path drains."""
    parents: dict[int, ast.AST] = {}
    drained_names: set[str] = set()
    for node in ast.walk(scope):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _CONSUMING_METHODS:
            if isinstance(node.func.value, ast.Name):
                drained_names.add(node.func.value.id)
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Name):
            drained_names.add(node.iter.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _DRAINING_CALLS:
            if node.args and isinstance(node.args[0], ast.Name):
                drained_names.add(node.args[0].id)

    unconsumed: list[str] = []
    for node in ast.walk(scope):
        if not _is_session_run(node):
            continue
        parent = parents.get(id(node))
        # ``sess.run(...).consume()``
        if isinstance(parent, ast.Attribute) and parent.attr in _CONSUMING_METHODS:
            continue
        # ``for rec in sess.run(...):``
        if isinstance(parent, ast.For) and parent.iter is node:
            continue
        # ``result = sess.run(...)`` where the name is drained somewhere below.
        if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
            target = parent.targets[0]
            if isinstance(target, ast.Name) and target.id in drained_names:
                continue
        unconsumed.append(f"app.py:{node.lineno}")
    return unconsumed


def test_every_graph_query_in_app_is_consumed_or_iterated() -> None:
    """Audit for the swallow-on-close pattern across app.py, not just one site.

    Any ``sess.run(...)`` whose result nothing consumes nor iterates can report a
    phantom success when the driver drains it at session close. Each function is
    audited on its own, so a drain in one handler cannot vouch for a write in
    another.
    """
    tree = ast.parse(_app_source())
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    unconsumed: list[str] = []
    audited = 0
    for scope in scopes:
        unconsumed.extend(_unconsumed_runs_in_scope(scope))
        audited += sum(1 for n in ast.walk(scope) if _is_session_run(n))

    assert audited >= 4, "the audit must actually see app.py's graph queries"
    assert not unconsumed, f"graph results are neither consumed nor iterated: {sorted(set(unconsumed))}"

"""Explicit timeouts and a latency ceiling for every Neo4j call (plan §7).

Why this module exists
----------------------
The graph write path is synchronous inside request handlers, so "how long can the
graph hold a capture or verify?" is a product question, not a driver detail.
Before this, every write built its driver as ``GraphDatabase.driver(uri,
auth=...)`` and relied on driver defaults. Measured on this deployment shape
(``voice-agent`` + a single Neo4j on the same host network):

    blackhole host (SYN dropped)   ->  30.0 s, the driver's default connection_timeout
    silent graph (accepts, no Bolt reply) -> unbounded, still running after 45 s

Because ``POST /capture`` and ``POST /auth/verify`` are ``async def`` handlers that
call the driver inline, that wait does not just delay one request: it stalls the
event loop, so *every* other request stalls with it (measured: zero event-loop
ticks during a single 30 s write).

What is enforced here
---------------------
1. Short, explicit driver timeouts on every graph call (``connect_timeout_seconds``,
   ``max_transaction_retry_time``) plus a server-side transaction timeout on the
   query itself via ``neo4j.Query(..., timeout=...)``.
2. A hard wall on any graph work reached from a request path
   (``request_timeout_seconds``). It is enforced by running the call on a daemon
   thread and abandoning it at the deadline, so a driver that ignores its own
   timeouts still cannot hold a request longer than the ceiling.
3. A small per-endpoint circuit breaker. Once a graph call fails or times out,
   subsequent calls for the same endpoint skip the network entirely for
   ``open_seconds``. That is the backpressure: while Neo4j is down, capture and
   verify stop paying a connect timeout per request and fall straight through to
   the local store plus the graph outbox.

Late-writer safety
------------------
Abandoning a thread cannot un-send a Bolt message, so a write that loses the race
with the ceiling may still commit afterwards. Every graph write in Sophia is
``MERGE``-keyed (``SophiaCapture.dedupe_key``, ``VoiceprintGroup.group_key``,
outbox ``idempotency_key``), so a late commit and a replayed outbox item converge
on the same graph state instead of duplicating it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any, TypeVar

# Driver connection acquisition. 2 s matches the readiness probe and is far below
# the 30 s driver default; the graph is one hop away, so a healthy connect is
# milliseconds and anything past ~2 s is an outage, not slowness.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 2.0
# Server-side budget for a single transaction (kills a runaway query server-side).
DEFAULT_TRANSACTION_TIMEOUT_SECONDS = 3.0
# Hard wall for one graph operation reached from a request path. Worst case added
# latency for POST /capture and POST /auth/verify, whichever fails first.
DEFAULT_REQUEST_TIMEOUT_SECONDS = 4.0
# How long an endpoint stays short-circuited after a failure. Long enough that an
# outage does not turn into a per-request timeout tax, short enough that recovery
# is picked up without an operator restart.
DEFAULT_CIRCUIT_OPEN_SECONDS = 5.0
# Cache for "this endpoint did not answer", used so a per-request store
# construction does not re-probe a dead graph on every verify.
UNREACHABLE_CACHE_SECONDS = 30.0

T = TypeVar("T")

__all__ = [
    "DEFAULT_CIRCUIT_OPEN_SECONDS",
    "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_TRANSACTION_TIMEOUT_SECONDS",
    "UNREACHABLE_CACHE_SECONDS",
    "GRAPH_WRITE_POLICY",
    "GraphCircuitOpen",
    "GraphWriteOutcome",
    "GraphWritePolicy",
    "GraphWriteTimeout",
    "bounded_graph_call",
    "clear_graph_breakers",
    "endpoint_breaker",
    "endpoint_unreachable",
    "graph_driver",
    "graph_query",
    "guarded_graph_call",
    "mark_endpoint_reachable",
    "mark_endpoint_unreachable",
]


@dataclass(frozen=True)
class GraphWritePolicy:
    """Timeouts applied to one graph endpoint.

    ``request_timeout_seconds`` is the threshold named in the plan: no graph write
    may hold a capture/verify longer than this.
    """

    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    transaction_timeout_seconds: float = DEFAULT_TRANSACTION_TIMEOUT_SECONDS
    request_timeout_seconds: float = DEFAULT_REQUEST_TIMEOUT_SECONDS
    circuit_open_seconds: float = DEFAULT_CIRCUIT_OPEN_SECONDS

    @classmethod
    def from_config(cls, config: Any | None) -> GraphWritePolicy:
        """Build a policy from a ``Neo4jConfig`` (or anything with those fields)."""
        if config is None:
            return GRAPH_WRITE_POLICY
        return cls(
            connect_timeout_seconds=_positive(
                getattr(config, "connect_timeout_seconds", None),
                DEFAULT_CONNECT_TIMEOUT_SECONDS,
            ),
            transaction_timeout_seconds=_positive(
                getattr(config, "transaction_timeout_seconds", None),
                DEFAULT_TRANSACTION_TIMEOUT_SECONDS,
            ),
            request_timeout_seconds=_positive(
                getattr(config, "request_timeout_seconds", None),
                DEFAULT_REQUEST_TIMEOUT_SECONDS,
            ),
            circuit_open_seconds=_positive(
                getattr(config, "circuit_open_seconds", None),
                DEFAULT_CIRCUIT_OPEN_SECONDS,
            ),
        )

    @property
    def max_transaction_retry_time(self) -> float:
        """Driver-level managed-transaction budget (kept <= the request ceiling)."""
        return min(self.transaction_timeout_seconds, self.request_timeout_seconds)

    def to_dict(self) -> dict[str, float]:
        return {
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "transaction_timeout_seconds": self.transaction_timeout_seconds,
            "request_timeout_seconds": self.request_timeout_seconds,
            "circuit_open_seconds": self.circuit_open_seconds,
        }


def _positive(value: Any, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    return number if number > 0 else fallback


GRAPH_WRITE_POLICY = GraphWritePolicy()


class GraphWriteTimeout(RuntimeError):
    """A graph call exceeded ``request_timeout_seconds`` and was abandoned.

    Subclasses ``RuntimeError`` so existing ``except RuntimeError`` handlers keep
    classifying it as a graph write failure.
    """


class GraphCircuitOpen(RuntimeError):
    """The endpoint is short-circuited after a recent failure; no network was used."""


class GraphDriverMissing(RuntimeError):
    """The optional ``neo4j`` driver is not installed."""


@dataclass(frozen=True)
class GraphWriteOutcome:
    """Result of a bounded graph call: never an exception, always a verdict."""

    status: str
    label: str = "graph call"
    value: Any = None
    error: str | None = None
    exc: BaseException | None = None
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status == "saved"

    @property
    def timed_out(self) -> bool:
        return self.status == "timeout"

    @property
    def skipped(self) -> bool:
        return self.status == "skipped"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "label": self.label,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
        }


def graph_driver(uri: str, user: str, password: str, *, policy: GraphWritePolicy | None = None, **kwargs: Any) -> Any:
    """Build a Neo4j driver with explicit connect and transaction timeouts.

    This is the single seam every graph module goes through so the enforced
    timeouts cannot drift apart between call sites.
    """
    active = policy or GRAPH_WRITE_POLICY
    try:
        from neo4j import GraphDatabase
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise GraphDriverMissing("neo4j driver not installed") from exc
    kwargs.setdefault("connection_timeout", active.connect_timeout_seconds)
    kwargs.setdefault("max_transaction_retry_time", active.max_transaction_retry_time)
    return GraphDatabase.driver(uri, auth=(user, password), **kwargs)


def graph_query(text: str, *, policy: GraphWritePolicy | None = None) -> Any:
    """Attach the server-side transaction timeout to a query when the driver supports it.

    ``neo4j.Query`` exists in driver 5.x/6.x; on anything older the client-side
    ceiling in :func:`bounded_graph_call` is the only bound, which is why both
    layers exist.
    """
    active = policy or GRAPH_WRITE_POLICY
    try:
        from neo4j import Query
    except ImportError:  # pragma: no cover - older driver
        return text
    try:
        return Query(text, timeout=active.transaction_timeout_seconds)
    except Exception:  # pragma: no cover - defensive
        return text


def bounded_graph_call(
    fn: Callable[[], T],
    *,
    policy: GraphWritePolicy | None = None,
    label: str = "graph call",
) -> GraphWriteOutcome:
    """Run ``fn`` with a hard wall of ``policy.request_timeout_seconds``.

    The call runs on a daemon thread so a driver that ignores its own timeouts
    (a socket that accepts and never answers, for instance) cannot hold the caller
    past the ceiling. The abandoned thread is left to die on the driver's own
    timeouts; a late commit is harmless because every graph write is MERGE-keyed.
    """
    active = policy or GRAPH_WRITE_POLICY
    started = time.perf_counter()
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised to the caller as the outcome's exc
            # BaseException, not Exception: if the thread dies for any reason the
            # caller must see a failure, never a phantom success with no value.
            box["exc"] = exc

    thread = threading.Thread(target=target, name=f"sophia-graph-{label}", daemon=True)
    thread.start()
    thread.join(active.request_timeout_seconds)
    if thread.is_alive():
        return GraphWriteOutcome(
            status="timeout",
            label=label,
            error=(
                f"graph call exceeded {active.request_timeout_seconds}s "
                f"(connect={active.connect_timeout_seconds}s, "
                f"transaction={active.transaction_timeout_seconds}s); "
                "abandoned without a result"
            ),
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    exc = box.get("exc")
    if exc is not None:
        return GraphWriteOutcome(
            status="failed",
            label=label,
            error=f"{type(exc).__name__}: {exc}",
            exc=exc,
            elapsed_ms=elapsed_ms,
        )
    return GraphWriteOutcome(status="saved", label=label, value=box.get("value"), elapsed_ms=elapsed_ms)


class _Breaker:
    """Per-endpoint short circuit: one failure opens it for ``open_seconds``."""

    __slots__ = ("_lock", "opened_at", "failures", "last_error")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.opened_at: float | None = None
        self.failures = 0
        self.last_error: str | None = None

    def open_for(self, open_seconds: float) -> float:
        if self.opened_at is None:
            return 0.0
        remaining = self.opened_at + open_seconds - time.monotonic()
        return remaining if remaining > 0 else 0.0

    def is_open(self, open_seconds: float) -> bool:
        with self._lock:
            if self.opened_at is None:
                return False
            if self.open_for(open_seconds) <= 0:
                self.opened_at = None
                return False
            return True

    def record_success(self) -> None:
        with self._lock:
            self.opened_at = None
            self.last_error = None

    def record_failure(self, error: str | None) -> None:
        with self._lock:
            self.failures += 1
            self.last_error = error
            # ``opened_at`` is *when* the circuit opened; ``open_for`` adds the
            # window, so the two must not both account for it.
            self.opened_at = time.monotonic()


_BREAKERS: dict[tuple[Hashable, ...], _Breaker] = {}
_UNREACHABLE: dict[tuple[Hashable, ...], tuple[float, str]] = {}
_REGISTRY_LOCK = threading.Lock()


def endpoint_breaker(key: tuple[Hashable, ...]) -> _Breaker:
    with _REGISTRY_LOCK:
        breaker = _BREAKERS.get(key)
        if breaker is None:
            breaker = _Breaker()
            _BREAKERS[key] = breaker
        return breaker


def clear_graph_breakers() -> None:
    """Drop all short-circuit state. Used by tests and by operator recovery."""
    with _REGISTRY_LOCK:
        _BREAKERS.clear()
        _UNREACHABLE.clear()


def mark_endpoint_unreachable(key: tuple[Hashable, ...], error: str | None = None) -> None:
    now = time.monotonic()
    with _REGISTRY_LOCK:
        _UNREACHABLE[key] = (now, error or "")


def mark_endpoint_reachable(key: tuple[Hashable, ...]) -> None:
    with _REGISTRY_LOCK:
        _UNREACHABLE.pop(key, None)


def endpoint_unreachable(key: tuple[Hashable, ...], *, ttl_seconds: float = UNREACHABLE_CACHE_SECONDS) -> str | None:
    """Return the cached failure reason when the endpoint was recently dead."""
    now = time.monotonic()
    with _REGISTRY_LOCK:
        entry = _UNREACHABLE.get(key)
        if entry is None:
            return None
        seen_at, error = entry
        if now - seen_at >= ttl_seconds:
            _UNREACHABLE.pop(key, None)
            return None
        return error or "graph endpoint recently unreachable"


def guarded_graph_call(
    key: tuple[Hashable, ...],
    fn: Callable[[], T],
    *,
    policy: GraphWritePolicy | None = None,
    label: str = "graph call",
    use_breaker: bool = True,
    record: bool = True,
) -> GraphWriteOutcome:
    """Short-circuited :func:`bounded_graph_call` with outcome bookkeeping.

    Success clears the endpoint's failure memory; a failure or timeout opens the
    circuit for ``policy.circuit_open_seconds`` so the next request does not pay
    the same timeout again.

    ``use_breaker=False`` forces the attempt even when the circuit is open (used by
    the cold path that *is* the failure detector). ``record=False`` consults the
    circuit but never trips it — for maintenance calls like the schema bootstrap,
    whose failure reasons (an unsupported index type, a permissions problem) are not
    evidence that writes are failing.
    """
    active = policy or GRAPH_WRITE_POLICY
    breaker = endpoint_breaker(key)
    if use_breaker and breaker.is_open(active.circuit_open_seconds):
        remaining = round(breaker.open_for(active.circuit_open_seconds), 1)
        return GraphWriteOutcome(
            status="skipped",
            label=label,
            error=f"graph circuit open for another {remaining}s after: {breaker.last_error or 'recent failure'}",
        )
    outcome = bounded_graph_call(fn, policy=active, label=label)
    if outcome.ok:
        if record:
            breaker.record_success()
            mark_endpoint_reachable(key)
    elif record:
        breaker.record_failure(outcome.error)
        mark_endpoint_unreachable(key, outcome.error)
    return outcome


def endpoint_status(key: tuple[Hashable, ...], *, policy: GraphWritePolicy | None = None) -> dict[str, Any]:
    """Observability for ``/status`` and ``/readyz``: is this endpoint shunted?"""
    active = policy or GRAPH_WRITE_POLICY
    breaker = endpoint_breaker(key)
    return {
        "circuit_open": breaker.is_open(active.circuit_open_seconds),
        "reopen_in_s": round(breaker.open_for(active.circuit_open_seconds), 1),
        "failures": breaker.failures,
        "last_error": breaker.last_error,
    }

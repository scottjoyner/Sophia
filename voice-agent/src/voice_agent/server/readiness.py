"""Readiness contract for the Sophia voice agent.

``/healthz`` answers "is the HTTP process alive". ``/readyz`` answers the harder
question: can this process still perform its core local job (accept an upload,
decode it, persist a capture or voiceprint, transcribe)?

Only checks that break that core work are marked ``blocking`` and flip the
top-level ``ok``. Everything else -- memory-graph reachability, optional speech
engines, owner-override misconfiguration -- is reported as a degraded signal so a
partial dependency outage never marks the container unhealthy. That split is
deliberate: graph failure must not block capture/verify UX, and failed graph
writes are already queued for replay in the graph outbox.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..auth.neo4j_write_policy import (
    GraphWritePolicy,
    endpoint_status,
    graph_driver,
    graph_query,
)
from ..config import AppConfig
from ..util.time import now_ms

VALID_PROTOCOLS = {"native_ws", "hermes_overlay_v1"}
VALID_LLM_PROVIDERS = {"mock", "openai", "hermes"}
VALID_TTS_BACKENDS = {"fallback", "piper", "openvoice", "coqui"}
KNOWN_STT_MODEL_SIZES = frozenset(
    {
        "tiny",
        "tiny.en",
        "base",
        "base.en",
        "small",
        "small.en",
        "medium",
        "medium.en",
        "large",
        "large-v1",
        "large-v2",
        "large-v3",
        "distil-small.en",
        "distil-medium.en",
        "distil-large-v2",
        "distil-large-v3",
        "turbo",
    }
)

REGISTRY_DB_NAME = "results.sqlite"
RELAY_DB_NAME = "relay.sqlite"
REQUIRED_REGISTRY_TABLES = frozenset(
    {
        "events",
        "voiceprints",
        "voiceprint_devices",
        "device_calibration",
        "task_outbox",
        "meeting_tasks",
        "pending_graph_writes",
    }
)
REQUIRED_RELAY_TABLES = frozenset(
    {"relay_devices", "relay_sessions", "relay_leases", "relay_events", "relay_transcripts"}
)

SQLITE_TIMEOUT_S = 1.0
_INTEGRITY_CACHE_MAX = 64
_integrity_cache: dict[str, tuple[tuple[int, int] | None, dict[str, Any]]] = {}
_integrity_lock = threading.Lock()


def _looks_like_path(value: str) -> bool:
    separators = {os.sep, os.altsep} - {None}
    return value.startswith(("/", "./", "../", "~")) or any(sep in value for sep in separators)


def _check_writable_dir(path: Path, *, create: bool) -> dict[str, Any]:
    check: dict[str, Any] = {
        "path": str(path),
        "ok": False,
        "blocking": True,
        "required": True,
        "exists": False,
        "is_dir": False,
        "writable": False,
    }
    try:
        if not path.exists():
            if not create:
                check["reason"] = f"{path} does not exist"
                return check
            path.mkdir(parents=True, exist_ok=True)
            check["created"] = True
        if not path.is_dir():
            check["reason"] = f"{path} exists but is not a directory"
            return check
        with tempfile.NamedTemporaryFile(dir=path, prefix=".sophia-ready-", delete=True) as fh:
            fh.write(b"ok")
            fh.flush()
        check["exists"] = True
        check["is_dir"] = True
        check["writable"] = True
        check["ok"] = True
        check["reason"] = None
        try:
            usage = shutil.disk_usage(path)
            check["free_bytes"] = int(usage.free)
            check["total_bytes"] = int(usage.total)
        except OSError:
            check["free_bytes"] = None
    except Exception as exc:
        check["reason"] = f"{type(exc).__name__}: {exc}"
    return check


def _sqlite_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_size, stat.st_mtime_ns)


def _open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT_S)


def _open_readwrite(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=SQLITE_TIMEOUT_S)


def _sqlite_integrity(path: Path, signature: tuple[int, int] | None) -> dict[str, Any]:
    """Run ``PRAGMA quick_check`` and memoise the verdict per file signature."""
    key = str(path)
    with _integrity_lock:
        cached = _integrity_cache.get(key)
        if cached is not None and cached[0] == signature:
            return {**cached[1], "cached": True}

    result: dict[str, Any]
    try:
        with closing(_open_readonly(path)) as conn:
            rows = [str(row[0]) for row in conn.execute("PRAGMA quick_check(1)").fetchall()]
        if rows and rows[0].strip().lower() == "ok":
            result = {"ok": True, "reason": None}
        else:
            result = {
                "ok": False,
                "reason": (rows[0] if rows else "quick_check returned no rows")[:200],
            }
    except Exception as exc:
        result = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}

    with _integrity_lock:
        if len(_integrity_cache) > _INTEGRITY_CACHE_MAX:
            _integrity_cache.clear()
        _integrity_cache[key] = (signature, result)
    return {**result, "cached": False}


def _probe_sqlite(path: Path) -> tuple[str, set[str], dict[str, Any]]:
    """Open ``path`` and read its table list, preferring a read-only handle."""
    signature = _sqlite_signature(path)
    last_error: Exception | None = None
    for mode, factory in (("read-only", _open_readonly), ("read-write", _open_readwrite)):
        try:
            with closing(factory(path)) as conn:
                tables = {
                    str(row[0])
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
            return mode, tables, _sqlite_integrity(path, signature)
        except sqlite3.Error as exc:
            last_error = exc
            continue
    raise last_error if last_error else sqlite3.DatabaseError("sqlite probe failed")


def _check_sqlite(
    path: Path,
    *,
    label: str,
    required_tables: frozenset[str] = frozenset(),
    blocking: bool = True,
    required: bool = True,
) -> dict[str, Any]:
    check: dict[str, Any] = {
        "path": str(path),
        "ok": False,
        "blocking": blocking,
        "required": required,
        "exists": False,
        "openable": False,
    }
    try:
        if not path.exists():
            check["exists"] = False
            if not required:
                check["ok"] = True
                check["reason"] = f"{label} database not created yet ({path})"
                return check
            check["reason"] = f"{label} database is missing at {path}"
            return check
        check["exists"] = True
        mode, tables, integrity = _probe_sqlite(path)
        check["openable"] = True
        check["mode"] = mode
        check["integrity"] = integrity
        missing = sorted(required_tables - tables)
        check["table_count"] = len(tables)
        check["missing_tables"] = missing
        if not integrity.get("ok"):
            check["reason"] = f"{label} database failed integrity check: {integrity.get('reason')}"
        elif missing:
            check["reason"] = f"{label} database is missing tables: {', '.join(missing)}"
        else:
            check["ok"] = True
            check["reason"] = None
    except Exception as exc:
        check["reason"] = f"{type(exc).__name__}: {exc}"
    return check


def _check_ffmpeg(config: AppConfig) -> dict[str, Any]:
    required = bool(getattr(config.runtime, "audio_conversion_enabled", True))
    path = shutil.which("ffmpeg")
    if path:
        reason = None
    elif required:
        reason = "ffmpeg not found; non-wav uploads (webm/m4a/mp3/opus) cannot be converted to wav"
    else:
        reason = "ffmpeg not found; audio conversion disabled via runtime.audio_conversion_enabled"
    return {
        "ok": bool(path) if required else True,
        "blocking": required,
        "required": required,
        "path": path,
        "reason": reason,
    }


def _check_protocol(config: AppConfig) -> dict[str, Any]:
    valid = config.server.protocol in VALID_PROTOCOLS
    return {
        "ok": valid,
        "blocking": True,
        "value": config.server.protocol,
        "valid_values": sorted(VALID_PROTOCOLS),
        "reason": None if valid else f"unknown server.protocol '{config.server.protocol}'",
    }


def _check_model_config(config: AppConfig) -> dict[str, Any]:
    """Config-only checks: values that cannot work no matter what is installed."""
    problems: list[str] = []
    stt_model = (config.stt.model_size or "").strip()
    if not stt_model:
        problems.append("stt.model_size is empty")
    elif stt_model not in KNOWN_STT_MODEL_SIZES and not _looks_like_path(stt_model):
        problems.append(f"unknown stt.model_size '{stt_model}'")
    if config.stt.sample_rate <= 0:
        problems.append("stt.sample_rate must be positive")
    if config.stt.chunk_ms <= 0 or config.stt.decode_interval_ms <= 0:
        problems.append("stt.chunk_ms and stt.decode_interval_ms must be positive")
    if not 0 < config.auth.threshold <= 1:
        problems.append("auth.threshold must be within (0, 1]")
    if config.vad.energy_threshold < 0:
        problems.append("vad.energy_threshold must be >= 0")
    if config.runtime.max_memory_gb <= 0:
        problems.append("runtime.max_memory_gb must be positive")
    return {
        "ok": not problems,
        "blocking": True,
        "stt_model": stt_model,
        "compute_type": config.stt.compute_type,
        "sample_rate": config.stt.sample_rate,
        "auth_threshold": config.auth.threshold,
        "problems": problems,
        "reason": "; ".join(problems) or None,
    }


def _check_providers(config: AppConfig) -> dict[str, Any]:
    """Non-blocking: unknown providers fall back instead of failing."""
    unknown: list[str] = []
    if config.llm.provider not in VALID_LLM_PROVIDERS:
        unknown.append(f"llm.provider='{config.llm.provider}'")
    if config.llm.intent_provider not in VALID_LLM_PROVIDERS:
        unknown.append(f"llm.intent_provider='{config.llm.intent_provider}'")
    if config.tts.backend not in VALID_TTS_BACKENDS:
        unknown.append(f"tts.backend='{config.tts.backend}'")
    return {
        "ok": not unknown,
        "blocking": False,
        "llm_provider": config.llm.provider,
        "intent_provider": config.llm.intent_provider,
        "tts_backend": config.tts.backend,
        "problems": unknown,
        "reason": "; ".join(unknown) + " -> local fallback provider/TTS is used"
        if unknown
        else None,
    }


def _module_installed(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _local_whisper_weights(model_size: str) -> bool | None:
    if not _module_installed("faster_whisper"):
        return None
    if _looks_like_path(model_size):
        return Path(model_size).expanduser().exists()
    roots = [
        Path(value)
        for env in (
            "SOPHIA_WHISPER_CACHE_DIR",
            "WHISPER_CACHE_DIR",
            "HF_HUB_CACHE",
            "HUGGINGFACE_HUB_CACHE",
        )
        if (value := os.getenv(env))
    ]
    roots.append(Path.home() / ".cache" / "huggingface" / "hub")
    roots.append(Path.home() / ".cache" / "whisper")
    for root in roots:
        if (root / f"models--Systran--faster-whisper-{model_size}").is_dir():
            return True
        if (root / model_size).is_dir():
            return True
    return False


def _check_stt_engine(config: AppConfig) -> dict[str, Any]:
    """Non-blocking: the pipeline has a deterministic fallback when the engine is absent."""
    installed = _module_installed("faster_whisper")
    return {
        "ok": True,
        "blocking": False,
        "degraded": not installed,
        "engine": "faster-whisper" if installed else "deterministic-fallback",
        "faster_whisper_installed": installed,
        "model_size": config.stt.model_size,
        "local_weights": _local_whisper_weights(config.stt.model_size),
        "allow_hf_downloads": bool(config.runtime.allow_hf_downloads),
        "reason": None
        if installed
        else "faster-whisper is not installed; transcription falls back to the deterministic stub",
    }


def _check_owner_override(config: AppConfig) -> dict[str, Any]:
    enabled = bool(config.auth.owner_override_enabled)
    configured = bool(config.auth.owner_override_token)
    misconfigured = enabled and not configured
    return {
        "ok": not misconfigured,
        "blocking": False,
        "degraded": misconfigured,
        "enabled": enabled,
        "key_configured": configured,
        "reason": (
            "owner override is enabled but SOPHIA_OWNER_OVERRIDE_TOKEN is empty; "
            "/voiceprints/owner-override-enroll returns 503"
        )
        if misconfigured
        else None,
    }


class Neo4jWriteProbe:
    """Cached, never-blocking Neo4j write-readiness probe.

    The graph is a degraded signal, not a readiness gate: capture/verify must keep
    working (and queue graph writes in the outbox) while Neo4j is unavailable.
    Probes run on a background thread with a short timeout so ``/readyz`` and
    ``/status`` never pay network latency.

    The timeout is the same policy the write path enforces (``connect`` /
    ``transaction`` from ``neo4j.connect_timeout_seconds`` /
    ``neo4j.transaction_timeout_seconds``) so a green probe means the same thing
    the write path will do. ``timeout_seconds`` overrides both when given.
    """

    def __init__(self, *, interval_seconds: float = 60.0, timeout_seconds: float | None = None) -> None:
        self.interval_seconds = interval_seconds
        self.timeout_seconds = timeout_seconds
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_attempt_ms: int | None = None
        self._last_result: dict[str, Any] | None = None

    def policy(self, config: AppConfig) -> GraphWritePolicy:
        policy = GraphWritePolicy.from_config(config.neo4j)
        if self.timeout_seconds is None:
            return policy
        # Explicit probe timeout wins for connect *and* transaction so the probe
        # cannot be slower than the ceiling it is measuring against.
        seconds = min(float(self.timeout_seconds), policy.request_timeout_seconds)
        return replace(policy, connect_timeout_seconds=seconds, transaction_timeout_seconds=seconds)

    @property
    def last_attempt_ms(self) -> int | None:
        with self._lock:
            return self._last_attempt_ms

    @property
    def last_result(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last_result) if self._last_result else None

    def reset(self) -> None:
        with self._lock:
            self._thread = None
            self._last_attempt_ms = None
            self._last_result = None

    def probe_once(self, config: AppConfig) -> dict[str, Any]:
        """Probe graph write access synchronously; callers should be off the hot path."""
        started = time.perf_counter()
        policy = self.policy(config)
        result: dict[str, Any]
        if not config.neo4j.password:
            result = {
                "ok": False,
                "reason": "Neo4j password not configured; local capture still works",
            }
        else:
            try:
                # The probe deliberately skips the write circuit breaker: it is the
                # thing that tells us the graph came back.
                driver = graph_driver(
                    config.neo4j.uri,
                    config.neo4j.user,
                    config.neo4j.password,
                    policy=policy,
                )
                try:
                    with driver.session(database=config.neo4j.database) as sess:
                        # Write probe with no residue: a node is created and
                        # deleted inside the same transaction.
                        sess.run(
                            graph_query(
                                "CREATE (p:SophiaReadinessProbe {id: $id, ts_ms: $ts_ms}) "
                                "WITH p DELETE p RETURN 1 AS ok",
                                policy=policy,
                            ),
                            id=uuid.uuid4().hex,
                            ts_ms=now_ms(),
                        ).consume()
                finally:
                    driver.close()
                result = {"ok": True, "reason": None}
            except Exception as exc:
                detail = " ".join(str(exc).split())
                result = {"ok": False, "reason": f"{type(exc).__name__}: {detail}"[:300]}
        finished = now_ms()
        payload = {
            **result,
            "checked_at_ms": finished,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        with self._lock:
            self._last_attempt_ms = finished
            self._last_result = payload
        return payload

    def request_refresh(self, config: AppConfig) -> bool:
        """Schedule a probe if one is due. Returns True when a probe was started."""
        if not config.neo4j.password:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            last = self._last_attempt_ms
            if last is not None and (now_ms() - last) < self.interval_seconds * 1000:
                return False
            thread = threading.Thread(
                target=self._run_probe,
                args=(config,),
                name="sophia-neo4j-readiness",
                daemon=True,
            )
            self._thread = thread
            self._last_attempt_ms = now_ms()
        thread.start()
        return True

    def _run_probe(self, config: AppConfig) -> None:
        try:
            self.probe_once(config)
        except Exception:
            pass

    def snapshot(self, config: AppConfig) -> dict[str, Any]:
        result = self.last_result
        password_configured = bool(config.neo4j.password)
        write_ready = password_configured if result is None else bool(result.get("ok"))
        reason = result.get("reason") if result else None
        if not reason and not password_configured:
            reason = "Neo4j password not configured"
        return {
            "write_ready": write_ready,
            "write_reason": reason,
            "probed": result is not None,
            "checked_at_ms": result.get("checked_at_ms") if result else None,
            "latency_ms": result.get("latency_ms") if result else None,
            "age_ms": (now_ms() - int(result["checked_at_ms"]))
            if result and result.get("checked_at_ms")
            else None,
        }


GRAPH_WRITE_PROBE = Neo4jWriteProbe()


def _probe_policy(probe: Any, config: AppConfig) -> GraphWritePolicy:
    """Timeouts for the injected probe.

    The probe is an injection point (tests pass a stub), so fall back to the
    config-derived policy instead of raising: a readiness endpoint must never 500
    because a probe double is incomplete.
    """
    policy_of = getattr(probe, "policy", None)
    if callable(policy_of):
        try:
            return policy_of(config)
        except Exception:  # pragma: no cover - defensive
            pass
    return GraphWritePolicy.from_config(config.neo4j)


def graph_write_status(config: AppConfig, probe: Neo4jWriteProbe | None = None) -> dict[str, Any]:
    """Neo4j write readiness for ``/status`` and ``/memory-graph/status``.

    ``timeouts`` publishes the values the write path actually enforces (plan §7), so
    "why did my capture report graph_pending" is answerable from ``/status`` alone.
    """
    active = probe or GRAPH_WRITE_PROBE
    active.request_refresh(config)
    policy = _probe_policy(active, config)
    return {
        "uri": config.neo4j.uri,
        "user": config.neo4j.user,
        "database": config.neo4j.database,
        "password_configured": bool(config.neo4j.password),
        "password_file": config.neo4j.password_file,
        "default_speaker_name": config.neo4j.default_speaker_name,
        "blocking": False,
        "timeouts": policy.to_dict(),
        "write_circuit": endpoint_status(("write", config.neo4j.uri, config.neo4j.user, config.neo4j.database), policy=policy),
        **active.snapshot(config),
    }


def _check_memory_graph(config: AppConfig, probe: Neo4jWriteProbe | None = None) -> dict[str, Any]:
    active = probe or GRAPH_WRITE_PROBE
    active.request_refresh(config)
    status = active.snapshot(config)
    write_ready = bool(status["write_ready"])
    policy = _probe_policy(active, config)
    return {
        "ok": write_ready,
        "blocking": False,
        "degraded": not write_ready,
        "uri": config.neo4j.uri,
        "database": config.neo4j.database,
        "password_configured": bool(config.neo4j.password),
        "probed": status["probed"],
        "checked_at_ms": status["checked_at_ms"],
        "age_ms": status["age_ms"],
        "latency_ms": status["latency_ms"],
        "reason": status["write_reason"],
        # Enforced bounds, so the degraded signal is actionable: a graph write can
        # hold a capture/verify for at most request_timeout_seconds.
        "timeouts": policy.to_dict(),
        "note": "graph readiness never blocks capture/verify; failed writes queue in the graph outbox",
    }


def build_readiness_report(
    config: AppConfig, *, graph_probe: Neo4jWriteProbe | None = None
) -> dict[str, Any]:
    """Full readiness report: blocking checks gate ``ok``, others only degrade."""
    started = time.perf_counter()
    artifacts_dir = Path(config.paths.artifacts_dir)
    capture_dir = Path(config.paths.capture_dir or (artifacts_dir / "captures"))

    checks = {
        "artifacts_dir": _check_writable_dir(artifacts_dir, create=False),
        "capture_dir": _check_writable_dir(capture_dir, create=True),
        "voiceprint_registry": _check_sqlite(
            artifacts_dir / REGISTRY_DB_NAME,
            label="voiceprint registry",
            required_tables=REQUIRED_REGISTRY_TABLES,
            blocking=True,
        ),
        "relay_store": _check_sqlite(
            artifacts_dir / RELAY_DB_NAME,
            label="relay store",
            required_tables=REQUIRED_RELAY_TABLES,
            blocking=False,
            required=False,
        ),
        "ffmpeg": _check_ffmpeg(config),
        "protocol": _check_protocol(config),
        "model_config": _check_model_config(config),
        "providers": _check_providers(config),
        "stt_engine": _check_stt_engine(config),
        "memory_graph": _check_memory_graph(config, graph_probe),
        "owner_override": _check_owner_override(config),
    }

    blocking_failures = sorted(
        name for name, check in checks.items() if check.get("blocking") and not check.get("ok")
    )
    degraded = sorted(
        name
        for name, check in checks.items()
        if not check.get("blocking") and (check.get("degraded") or not check.get("ok"))
    )
    ok = not blocking_failures
    if not ok:
        state = "not_ready"
    elif degraded:
        state = "degraded"
    else:
        state = "ready"

    return {
        "ok": ok,
        "status": state,
        "service": "sophia-voice-agent",
        "protocol": config.server.protocol,
        "artifacts_dir": str(artifacts_dir),
        "capture_dir": str(capture_dir),
        "voiceprint_db": str(artifacts_dir / REGISTRY_DB_NAME),
        "checked_at_ms": now_ms(),
        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        "blocking_failures": blocking_failures,
        "degraded": degraded,
        "checks": checks,
    }

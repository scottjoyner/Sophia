from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field


class AuthConfig(BaseModel):
    threshold: float = 0.75
    require_challenge: bool = False
    challenge_phrases_file: str | None = None
    owner_user_id: str = "scott"
    owner_override_enabled: bool = False
    owner_override_token: str | None = None
    owner_override_token_file: str | None = None
    enrollment_token: str | None = None
    enrollment_token_file: str | None = None
    owner_append_min_seconds: float = 2.0
    owner_append_max_seconds: float = 30.0
    global_speaker_link_enabled: bool = True
    global_speaker_link_threshold: float = 0.85
    adaptive_threshold_enabled: bool = True
    adaptive_threshold_min: float = 0.6
    adaptive_threshold_max: float = 1.0
    adaptive_threshold_alpha: float = 0.1
    adaptive_threshold_margin: float = 0.05
    session_cookie_samesite: str = "lax"
    session_cookie_secure: bool | None = None
    # Trusted voice sessions (reliability plan P0.1): the server-side store the
    # browser cache optimistically mirrors. Disabling it turns /auth/verify back
    # into a stateless check and makes /session/status report trusted=false.
    trusted_session_enabled: bool = True
    trusted_session_ttl_minutes: float = 10.0


class STTConfig(BaseModel):
    sample_rate: int = 16000
    chunk_ms: int = 30
    decode_interval_ms: int = 500
    window_ms: int = 5000
    overlap_ms: int = 1000
    refine_enabled: bool = True
    model_size: str = "tiny"
    compute_type: str = "int8"
    cpu_threads: int = 2


class VADConfig(BaseModel):
    aggressiveness: int = 2
    energy_threshold: float = 0.01
    min_speech_ms: int = 300
    max_silence_ms: int = 500


class LLMConfig(BaseModel):
    provider: str = "mock"
    base_url: str | None = None
    api_key: str | None = None
    model: str = "local-model"
    intent_provider: str = "mock"
    intent_base_url: str | None = None
    intent_api_key: str | None = None
    intent_model: str = "draft-model"
    task_model: str | None = None
    timeout: float = 60.0
    task_timeout: float | None = None
    task_extract_timeout: float | None = None
    max_steps: int = 4
    system_prompt: str = (
        "You are Sophia voice overlay for Hermes. Keep responses concise, actionable, and safe."
    )


class TTSConfig(BaseModel):
    backend: str = "fallback"
    voice: str | None = None
    openvoice_model_path: str | None = None
    coqui_model_name: str = "tts_models/multilingual/multi-dataset/xtts_v2"
    speaker_wav: str | None = None
    use_gpu: bool = False


class PathsConfig(BaseModel):
    artifacts_dir: str = "runs"
    workspace_dir: str = "workspace"
    capture_dir: str | None = None


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8765
    protocol: str = "native_ws"


class RuntimeConfig(BaseModel):
    max_memory_gb: float = 8.0
    allow_hf_downloads: bool = False
    # Uploaded audio is normalised to 16 kHz mono wav through ffmpeg. Disable
    # only on deployments that accept wav uploads exclusively: every conversion
    # path then refuses non-wav uploads with an actionable 503 instead of
    # shelling out, and readiness reports a missing ffmpeg as a non-blocking
    # signal instead of failing.
    audio_conversion_enabled: bool = True
    # Meeting task retention (reliability plan §2). The task table is bounded on
    # both axes so it cannot accumulate forever; in-flight tasks are never
    # pruned, and interrupted ones are reconciled at startup.
    meeting_task_ttl_hours: float = 24.0
    meeting_task_max_retained: int = 200
    # Bounded worker queue for meeting processing (reliability plan §2 / P1.2).
    # Diarization + whisper are CPU/RAM hungry and the box is CPU-only, so one
    # meeting runs at a time and a couple may wait; anything beyond that is shed
    # with 429 instead of queued. Defaults are deliberately serial: an in-flight
    # meeting holds the whole decoded clip as float32 PCM (~0.9 GB at the 4h
    # policy ceiling), so a second concurrent job is how this container runs out
    # of memory. A queued job only holds its staged upload on disk, which is why a
    # small waiting room is affordable.
    meeting_max_concurrency: int = 1
    meeting_max_queue: int = 2
    # Floor for the ``Retry-After`` header on a saturated queue. It is a hint, not
    # a promise: the honest answer for "a slot freed" is "unknown", so this stays
    # small enough that a retry is cheap.
    meeting_queue_retry_after_seconds: float = 30.0


class ReconciliationConfig(BaseModel):
    enabled: bool = True
    interval_seconds: int = 60
    graph_outbox_prune_days: int = 7
    voiceprint_drift_sync: bool = True
    task_outbox_sweep: bool = True


class Neo4jConfig(BaseModel):
    uri: str = "bolt://host.docker.internal:7687"
    user: str = "neo4j"
    password: str | None = None
    password_file: str | None = None
    # Canonical multi-database targeting (see LLD §3.1 / W-08 and HLD §5):
    #   - "neo4j"   → unified personal MEMORY graph (SophiaCapture, Transcript,
    #                 MeetingSegment, Speaker, KgNode, embeddings).
    #   - "assistx" → CONTROL plane (Task, Intent, Dispatch, EventEnvelope,
    #                 TraceEvent, TraceGroup) owned by AssistX.
    # The legacy "memory" database is RETIRED; Sophia captures/meetings write to
    # "neo4j" and any control-plane writes target "assistx".
    database: str = "neo4j"
    default_speaker_name: str | None = None
    # Graph timeouts (reliability plan §7). Graph calls run synchronously inside
    # request handlers, so they are bounded twice: the driver gets explicit
    # connect/transaction timeouts, and the caller gets a hard wall so a hung
    # graph cannot stall capture/verify. Defaults are tuned for the deployed
    # shape (Neo4j one hop away on the compose network): a healthy connect is
    # milliseconds and a write is a single MERGE, so ~2 s to connect and ~4 s for
    # the whole operation is generous while staying under the "did it hang?"
    # threshold of an interactive request. The old behaviour was the driver's
    # 30 s default for connects and *no* bound at all once the socket was up.
    connect_timeout_seconds: float = 2.0
    transaction_timeout_seconds: float = 3.0
    # Hard ceiling on one graph operation reached from a request path. On
    # timeout the write is treated as failed and queued in the graph outbox.
    request_timeout_seconds: float = 4.0
    # How long an endpoint stays short-circuited after a failed graph call, so a
    # sustained outage is not paid for again on every request.
    circuit_open_seconds: float = 5.0


class AppConfig(BaseModel):
    auth: AuthConfig = Field(default_factory=AuthConfig)
    stt: STTConfig = Field(default_factory=STTConfig)
    vad: VADConfig = Field(default_factory=VADConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    tts: TTSConfig = Field(default_factory=TTSConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    neo4j: Neo4jConfig = Field(default_factory=Neo4jConfig)
    reconciliation: ReconciliationConfig = Field(default_factory=ReconciliationConfig)


def load_config(path: str | None) -> AppConfig:
    if not path:
        return _apply_env(AppConfig())
    data = yaml.safe_load(Path(path).read_text())
    return _apply_env(AppConfig.model_validate(data or {}))


def _read_secret_file(path: str | None) -> str | None:
    if not path:
        return None
    secret_path = Path(path).expanduser()
    if not secret_path.exists():
        return None
    value = secret_path.read_text(encoding="utf-8").strip()
    return value or None


def _apply_env(config: AppConfig) -> AppConfig:
    runtime_update = {}
    if os.getenv("SOPHIA_ALLOW_HF_DOWNLOADS"):
        runtime_update["allow_hf_downloads"] = os.environ["SOPHIA_ALLOW_HF_DOWNLOADS"].lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if os.getenv("SOPHIA_MAX_MEMORY_GB"):
        runtime_update["max_memory_gb"] = float(os.environ["SOPHIA_MAX_MEMORY_GB"])
    if os.getenv("SOPHIA_AUDIO_CONVERSION_ENABLED"):
        runtime_update["audio_conversion_enabled"] = os.environ["SOPHIA_AUDIO_CONVERSION_ENABLED"].lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if os.getenv("SOPHIA_MEETING_TASK_TTL_HOURS"):
        runtime_update["meeting_task_ttl_hours"] = float(os.environ["SOPHIA_MEETING_TASK_TTL_HOURS"])
    if os.getenv("SOPHIA_MEETING_TASK_MAX_RETAINED"):
        runtime_update["meeting_task_max_retained"] = int(os.environ["SOPHIA_MEETING_TASK_MAX_RETAINED"])
    if os.getenv("SOPHIA_MEETING_MAX_CONCURRENCY"):
        runtime_update["meeting_max_concurrency"] = int(os.environ["SOPHIA_MEETING_MAX_CONCURRENCY"])
    if os.getenv("SOPHIA_MEETING_MAX_QUEUE"):
        runtime_update["meeting_max_queue"] = int(os.environ["SOPHIA_MEETING_MAX_QUEUE"])
    if os.getenv("SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS"):
        runtime_update["meeting_queue_retry_after_seconds"] = float(
            os.environ["SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS"]
        )
    if runtime_update:
        config.runtime = config.runtime.model_copy(update=runtime_update)
    update = {}
    if os.getenv("NEO4J_URI"):
        update["uri"] = os.environ["NEO4J_URI"]
    if os.getenv("NEO4J_USER"):
        update["user"] = os.environ["NEO4J_USER"]
    if os.getenv("NEO4J_PASSWORD"):
        update["password"] = os.environ["NEO4J_PASSWORD"]
    if os.getenv("NEO4J_PASSWORD_FILE"):
        update["password_file"] = os.environ["NEO4J_PASSWORD_FILE"]
    if os.getenv("NEO4J_DATABASE"):
        update["database"] = os.environ["NEO4J_DATABASE"]
    if os.getenv("NEO4J_DEFAULT_SPEAKER"):
        update["default_speaker_name"] = os.environ["NEO4J_DEFAULT_SPEAKER"]
    if os.getenv("NEO4J_CONNECT_TIMEOUT_SECONDS"):
        update["connect_timeout_seconds"] = float(os.environ["NEO4J_CONNECT_TIMEOUT_SECONDS"])
    if os.getenv("NEO4J_TRANSACTION_TIMEOUT_SECONDS"):
        update["transaction_timeout_seconds"] = float(os.environ["NEO4J_TRANSACTION_TIMEOUT_SECONDS"])
    if os.getenv("NEO4J_REQUEST_TIMEOUT_SECONDS"):
        update["request_timeout_seconds"] = float(os.environ["NEO4J_REQUEST_TIMEOUT_SECONDS"])
    if os.getenv("NEO4J_CIRCUIT_OPEN_SECONDS"):
        update["circuit_open_seconds"] = float(os.environ["NEO4J_CIRCUIT_OPEN_SECONDS"])
    if update:
        config.neo4j = config.neo4j.model_copy(update=update)
    if config.neo4j.password is None and config.neo4j.password_file:
        token = _read_secret_file(config.neo4j.password_file)
        if token:
            config.neo4j = config.neo4j.model_copy(update={"password": token})
    if os.getenv("SOPHIA_CAPTURE_DIR"):
        config.paths = config.paths.model_copy(update={"capture_dir": os.environ["SOPHIA_CAPTURE_DIR"]})

    llm_update = {}
    if os.getenv("SOPHIA_LLM_PROVIDER"):
        llm_update["provider"] = os.environ["SOPHIA_LLM_PROVIDER"]
    if os.getenv("SOPHIA_LLM_BASE_URL"):
        llm_update["base_url"] = os.environ["SOPHIA_LLM_BASE_URL"]
    if os.getenv("SOPHIA_LLM_API_KEY"):
        llm_update["api_key"] = os.environ["SOPHIA_LLM_API_KEY"]
    if os.getenv("SOPHIA_LLM_MODEL"):
        llm_update["model"] = os.environ["SOPHIA_LLM_MODEL"]
    if os.getenv("SOPHIA_INTENT_PROVIDER"):
        llm_update["intent_provider"] = os.environ["SOPHIA_INTENT_PROVIDER"]
    if os.getenv("SOPHIA_INTENT_BASE_URL"):
        llm_update["intent_base_url"] = os.environ["SOPHIA_INTENT_BASE_URL"]
    if os.getenv("SOPHIA_INTENT_API_KEY"):
        llm_update["intent_api_key"] = os.environ["SOPHIA_INTENT_API_KEY"]
    if os.getenv("SOPHIA_INTENT_MODEL"):
        llm_update["intent_model"] = os.environ["SOPHIA_INTENT_MODEL"]
    if os.getenv("SOPHIA_TASK_MODEL"):
        llm_update["task_model"] = os.environ["SOPHIA_TASK_MODEL"]
    if os.getenv("SOPHIA_LLM_TIMEOUT"):
        llm_update["timeout"] = float(os.environ["SOPHIA_LLM_TIMEOUT"])
    if os.getenv("SOPHIA_TASK_TIMEOUT"):
        llm_update["task_timeout"] = float(os.environ["SOPHIA_TASK_TIMEOUT"])
    if os.getenv("SOPHIA_TASK_EXTRACT_TIMEOUT"):
        llm_update["task_extract_timeout"] = float(os.environ["SOPHIA_TASK_EXTRACT_TIMEOUT"])
    if llm_update:
        config.llm = config.llm.model_copy(update=llm_update)

    auth_update = {}
    if os.getenv("SOPHIA_OWNER_USER_ID"):
        auth_update["owner_user_id"] = os.environ["SOPHIA_OWNER_USER_ID"]
    if os.getenv("SOPHIA_OWNER_OVERRIDE_ENABLED"):
        auth_update["owner_override_enabled"] = os.environ["SOPHIA_OWNER_OVERRIDE_ENABLED"].lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if os.getenv("SOPHIA_OWNER_OVERRIDE_TOKEN"):
        auth_update["owner_override_token"] = os.environ["SOPHIA_OWNER_OVERRIDE_TOKEN"]
    if os.getenv("SOPHIA_OWNER_OVERRIDE_TOKEN_FILE"):
        auth_update["owner_override_token_file"] = os.environ["SOPHIA_OWNER_OVERRIDE_TOKEN_FILE"]
    if os.getenv("SOPHIA_ENROLLMENT_TOKEN"):
        auth_update["enrollment_token"] = os.environ["SOPHIA_ENROLLMENT_TOKEN"]
    if os.getenv("SOPHIA_ENROLLMENT_TOKEN_FILE"):
        auth_update["enrollment_token_file"] = os.environ["SOPHIA_ENROLLMENT_TOKEN_FILE"]
    if os.getenv("SOPHIA_OWNER_APPEND_MIN_SECONDS"):
        auth_update["owner_append_min_seconds"] = float(os.environ["SOPHIA_OWNER_APPEND_MIN_SECONDS"])
    if os.getenv("SOPHIA_OWNER_APPEND_MAX_SECONDS"):
        auth_update["owner_append_max_seconds"] = float(os.environ["SOPHIA_OWNER_APPEND_MAX_SECONDS"])
    if os.getenv("SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED"):
        auth_update["global_speaker_link_enabled"] = os.environ["SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED"].lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if os.getenv("SOPHIA_GLOBAL_SPEAKER_LINK_THRESHOLD"):
        auth_update["global_speaker_link_threshold"] = float(os.environ["SOPHIA_GLOBAL_SPEAKER_LINK_THRESHOLD"])
    if os.getenv("SOPHIA_ADAPTIVE_THRESHOLD_ENABLED"):
        auth_update["adaptive_threshold_enabled"] = os.environ["SOPHIA_ADAPTIVE_THRESHOLD_ENABLED"].lower() in {
            "1", "true", "yes", "on",
        }
    if os.getenv("SOPHIA_ADAPTIVE_THRESHOLD_MIN"):
        auth_update["adaptive_threshold_min"] = float(os.environ["SOPHIA_ADAPTIVE_THRESHOLD_MIN"])
    if os.getenv("SOPHIA_ADAPTIVE_THRESHOLD_MAX"):
        auth_update["adaptive_threshold_max"] = float(os.environ["SOPHIA_ADAPTIVE_THRESHOLD_MAX"])
    if os.getenv("SOPHIA_ADAPTIVE_THRESHOLD_ALPHA"):
        auth_update["adaptive_threshold_alpha"] = float(os.environ["SOPHIA_ADAPTIVE_THRESHOLD_ALPHA"])
    if os.getenv("SOPHIA_ADAPTIVE_THRESHOLD_MARGIN"):
        auth_update["adaptive_threshold_margin"] = float(os.environ["SOPHIA_ADAPTIVE_THRESHOLD_MARGIN"])
    if os.getenv("SOPHIA_TRUSTED_SESSION_ENABLED"):
        auth_update["trusted_session_enabled"] = os.environ["SOPHIA_TRUSTED_SESSION_ENABLED"].lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
    if os.getenv("SOPHIA_TRUSTED_SESSION_TTL_MINUTES"):
        auth_update["trusted_session_ttl_minutes"] = float(os.environ["SOPHIA_TRUSTED_SESSION_TTL_MINUTES"])
    if auth_update:
        config.auth = config.auth.model_copy(update=auth_update)
    if config.auth.owner_override_token is None and config.auth.owner_override_token_file:
        token = _read_secret_file(config.auth.owner_override_token_file)
        if token:
            config.auth = config.auth.model_copy(update={"owner_override_token": token})
    if config.auth.enrollment_token is None and config.auth.enrollment_token_file:
        token = _read_secret_file(config.auth.enrollment_token_file)
        if token:
            config.auth = config.auth.model_copy(update={"enrollment_token": token})
    return config

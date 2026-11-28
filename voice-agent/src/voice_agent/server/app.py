from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import threading
import uuid
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import (
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..auth.diarization import diarize, identify_speakers
from ..auth.enroll import EnrollmentError, enroll_from_files, register_unknown_speaker
from ..auth.neo4j_ingest import (
    collect_audio_paths_from_neo4j,
    list_recent_captures,
    save_capture_to_neo4j,
)
from ..auth.neo4j_write_policy import (
    GraphWritePolicy,
    graph_driver,
    graph_query,
    guarded_graph_call,
)
from ..auth.registry import VoiceprintRegistry
from ..auth.speaker_embedder import SpeakerEmbedder
from ..auth.verify import verify_audio_segment
from ..config import AppConfig, load_config
from ..llm.intent import detect_voice_intent, intent_from_model_payload
from ..llm.openai_compat_provider import OpenAICompatProvider
from ..stt.faster_whisper_batch import refine_transcript
from ..util.audio import b64decode, read_wav
from ..util.time import now_ms
from .assistant import Assistant
from .assistx_dispatch import (
    ASSISTX_VOICE_WEBHOOK_BASE_URL,
    ASSISTX_VOICE_WEBHOOK_SECRET,
    build_voice_event,
    dispatch_to_assistx,
    json_dumps,
    sign_headers,
)
from .assistx_dispatch import (
    assistx_base_url as _assistx_voice_base_url,
)
from .assistx_dispatch import (
    assistx_webhook_url as _assistx_voice_webhook_url,
)
from .auth_session import (
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    create_session_token,
    require_session,
    verify_session_token,
)
from .auth_session import (
    login as auth_login_check,
)
from .events import EventBus, event_to_dict
from .graph_outbox import graph_save_signal
from .meeting_task_store import ACTIVE_STATUSES as MEETING_ACTIVE_STATUSES
from .meeting_task_store import CANCELLED_ERROR as MEETING_CANCELLED_ERROR
from .meeting_task_store import CANCELLED_STEP as MEETING_CANCELLED_STEP
from .meeting_task_store import DEFAULT_MAX_RETAINED as DEFAULT_MEETING_TASK_MAX_RETAINED
from .meeting_task_store import DEFAULT_TTL_MS as DEFAULT_MEETING_TASK_TTL_MS
from .meeting_task_store import MeetingTaskStore
from .protocols import build_protocol_adapter
from .rate_limits import RateLimitRule, install_rate_limiter
from .readiness import build_readiness_report, graph_write_status
from .request_hardening import install_request_hardening
from .session_manager import SessionManager
from .templates_loader import load_template
from .trusted_sessions import TrustedSessionStatus, TrustedSessionStore
from .upload_limits import (
    CAPTURE_AUDIO_POLICY,
    LIVE_DIARIZE_MAX_BYTES,
    MEETING_AUDIO_POLICY,
    UPLOAD_ROUTE_POLICIES,
    VERIFY_AUDIO_POLICY,
    VOICEPRINT_AUDIO_POLICY,
    WS_AUDIO_MAX_BYTES,
    WS_CLOSE_TOO_BIG,
    AudioConversionError,
    UploadPolicy,
    convert_audio_to_wav,
    enforce_audio_duration,
    install_upload_size_guard,
    stream_upload_to_path,
    upload_dest_path,
)

logger = logging.getLogger(__name__)

# Module-level handle to the graph outbox so request handlers can enqueue
# failed Neo4j writes for the reconciliation supervisor to replay.
_graph_outbox = None

# Event types streamed over the per-task meeting websocket, and the idle
# keepalive interval (seconds) after which a ping frame is emitted so dead
# subscribers get reaped.
MEETING_WS_EVENT_TYPES = frozenset({"meeting_progress", "meeting_speakers", "meeting_segment"})
# "cancelled" is a third terminal step, distinct from "error": the meeting did not
# fail, the user stopped it. Both UIs read `status`/`cancelled` off the settled
# record, but the step is what closes the websocket stream.
MEETING_WS_TERMINAL_STEPS = frozenset({"done", "error", MEETING_CANCELLED_STEP})
MEETING_WS_KEEPALIVE_S = 15.0

# Bounded meeting worker queue (reliability plan §2 / P1.2). The same numbers are
# the RuntimeConfig defaults; they are repeated here so the queue can be built
# (and reasoned about in tests) without a full config object.
DEFAULT_MEETING_MAX_CONCURRENCY = 1
DEFAULT_MEETING_MAX_QUEUE = 2
DEFAULT_MEETING_QUEUE_RETRY_AFTER_SECONDS = 30

# Envelope for a saturated queue: same shape as the rate limiter's 429, so one
# client code path handles both. `Retry-After` is the only honest hint available
# — the time until a slot frees depends on how long the running meeting takes.
MEETING_QUEUE_FULL_ERROR = "meeting_queue_full"
MEETING_QUEUE_FULL_DETAIL = (
    "Meeting processing is saturated ({in_flight}/{max_concurrency} running, "
    "{queued}/{max_queue} queued); retry in {retry_after_seconds}s"
)

# User-facing cancel (`POST /meeting/cancel`). Same envelope as the 429 above, so a
# client has one error shape to read: `ok: false` + a stable `error` code + a
# human-readable `detail`.
MEETING_CANCEL_UNKNOWN = "meeting_task_unknown"
MEETING_CANCEL_NOT_CANCELLABLE = "meeting_task_not_cancellable"
MEETING_CANCEL_ACKNOWLEDGED = "cancel_requested"
MEETING_CANCEL_RATE_LIMIT = RateLimitRule("/meeting/cancel", 30, 60)


def _is_meeting_terminal(event) -> bool:
    return (
        event.type == "meeting_progress"
        and event.payload.get("step") in MEETING_WS_TERMINAL_STEPS
    )


def _meeting_terminal_frame(task_id: str, record: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the terminal ``meeting_progress`` frame for a settled task.

    The event bus is process-local, so a task that finished before this client
    attached — or that startup recovery reconciled to ``interrupted`` — has no
    replayable terminal event. Without this the websocket would sit open emitting
    keepalives for a task that will never progress again. The durable record is
    the source of truth, so the terminal frame is synthesized from it; the client
    still reads the full result from ``GET /meeting/status/{task_id}``.

    A task the user cancelled keeps saying so here (``cancelled``), so a client
    that attaches after the fact is told "stopped on purpose" rather than the
    generic "error" a non-completed record would otherwise get.
    """
    status = str(record.get("status") or "error")
    cancelled = bool(record.get("cancel_requested"))
    if status == "completed":
        step = "done"
    elif cancelled:
        step = MEETING_CANCELLED_STEP
    else:
        step = "error"
    return {
        "id": None,
        "type": "meeting_progress",
        "payload": {
            "task_id": task_id,
            "status": status,
            "step": step,
            "interrupted_step": record.get("step") or status,
            "pct": int(record.get("progress_pct") or 0),
            "cancelled": cancelled,
            "error": record.get("error"),
        },
    }


class IntentRequest(BaseModel):
    transcript: str


class VoiceChatRequest(BaseModel):
    transcript: str
    session_id: str = "text"
    user_id: str = "default"


class Neo4jEnrollRequest(BaseModel):
    neo4j_uri: str | None = None
    neo4j_user: str | None = None
    neo4j_pass: str | None = None
    neo4j_database: str | None = None
    user_id: str
    speaker_node_id: str | None = None
    speaker_name: str | None = None
    limit: int = 200


class DispatchRequest(BaseModel):
    event_type: str = "voice_auth"
    text: str = ""
    metadata: dict[str, Any] = {}
    auto_dispatch: bool = True
    target_url: str = ASSISTX_VOICE_WEBHOOK_BASE_URL
    target_token: str = ""
    session_id: str | None = "mobile"


class AuthLoginRequest(BaseModel):
    passphrase: str


class ChatRequest(BaseModel):
    messages: list[dict[str, Any]] = []
    session_id: str = "console"
    context: dict[str, Any] = {}


class MeetingCancelRequest(BaseModel):
    task_id: str = ""


CAPTURE_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Sophia Voice</title>
  <style>
    :root { color-scheme: dark; font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
    * { box-sizing: border-box; }
    body { margin: 0; min-height: 100vh; background: #0b0f14; color: #f4f7fb; }
    main { width: min(100%, 760px); margin: 0 auto; padding: max(18px, env(safe-area-inset-top)) 16px 28px; }
    header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 20px; flex-wrap: wrap; }
    .logo h1 { margin: 0; font-size: 28px; letter-spacing: -.02em; }
    .status-bar { display: flex; gap: 8px; flex-wrap: wrap; }
    .pill { border-radius: 999px; padding: 6px 12px; font-size: 12px; white-space: nowrap; border: 1px solid #2e3947; background: #111821; color: #9aa7b6; }
    .pill.graph { color: #a8ffcb; background: #102018; }
    .pill.auth { min-width: 110px; text-align: center; transition: all .3s; }
    .pill.auth.pass { border-color: #34d399; background: #0a2a1a; color: #6ee7b7; }
    .pill.auth.fail { border-color: #fb7185; background: #2a0a14; color: #fda4af; }
    .pill.auth.enrolling { border-color: #fbbf24; background: #1f1a0a; color: #fcd34d; }
    .pill.auth.idle { border-color: #555; color: #9aa7b6; }
    .badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
    .badge.pass { background: #0a2a1a; color: #6ee7b7; }
    .badge.fail { background: #2a0a14; color: #fda4af; }
    section { border: 1px solid #253140; border-radius: 10px; padding: 16px; background: #111821; margin: 12px 0; }
    section.auth-section { border-color: #2e3947; }
    section.capture-section { border-color: #253140; }
    h2 { margin: 0 0 12px; font-size: 15px; font-weight: 600; color: #cbd5e1; display: flex; align-items: center; gap: 8px; }
    h2 .sub { color: #64748b; font-weight: 400; font-size: 13px; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    label { display: block; color: #94a3b8; font-size: 12px; margin-bottom: 6px; font-weight: 500; }
    input, textarea { width: 100%; border: 1px solid #334155; border-radius: 8px; background: #071019; color: #f8fafc; padding: 10px 12px; font: inherit; font-size: 14px; }
    input:focus, textarea:focus { outline: none; border-color: #7dd3fc; }
    textarea { min-height: 100px; resize: vertical; line-height: 1.45; }
    .controls { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 12px; }
    .btn-group { display: flex; gap: 8px; flex-wrap: wrap; }
    button { border: 0; border-radius: 8px; padding: 12px 16px; font: inherit; font-weight: 600; font-size: 14px; cursor: pointer; min-height: 48px; flex: 1; transition: opacity .15s, background .15s; }
    button:disabled { opacity: .35; cursor: default; }
    button.primary { background: #7dd3fc; color: #061014; }
    button.primary:hover:not(:disabled) { background: #67c5f0; }
    button.danger { background: #fb7185; color: #23060a; }
    button.warn { background: #fbbf24; color: #1f1300; }
    button.danger:hover:not(:disabled) { background: #f05e73; }
    button.secondary { background: #1e293b; color: #e2e8f0; }
    button.secondary:hover:not(:disabled) { background: #29394f; }
    button.success { background: #34d399; color: #052e16; }
    button.success:hover:not(:disabled) { background: #2bc48a; }
    button.warning { background: #fbbf24; color: #1c1900; }
    button.warning:hover:not(:disabled) { background: #f0b51c; }
    .auth-result { display: flex; align-items: center; gap: 12px; padding: 12px; border-radius: 8px; margin-top: 12px; background: #0f172a; min-height: 52px; }
    .auth-result.hidden { display: none; }
    .auth-score { font-size: 28px; font-weight: 700; letter-spacing: -.02em; }
    .auth-score.pass { color: #34d399; }
    .auth-score.fail { color: #fb7185; }
    .auth-label { font-size: 13px; color: #94a3b8; }
    .auth-accepted { font-size: 14px; font-weight: 600; }
    .enroll-count { font-size: 12px; color: #64748b; margin-left: auto; }
    .fallback { display: none; margin-top: 12px; }
    .fallback.active { display: block; }
    .status { min-height: 20px; color: #94a3b8; font-size: 13px; margin-top: 8px; transition: color .2s; }
    .meter { height: 8px; border-radius: 999px; background: #1e293b; overflow: hidden; margin-top: 10px; }
    .meter > div { height: 100%; width: 0%; background: linear-gradient(90deg, #34d399, #7dd3fc); transition: width .12s linear; }
    audio { width: 100%; margin-top: 10px; border-radius: 6px; }
    pre { overflow: auto; max-height: 180px; background: #071019; border: 1px solid #1e293b; border-radius: 8px; padding: 10px; color: #94a3b8; font-size: 12px; margin: 0; }
    .inline-meta { display: flex; gap: 16px; flex-wrap: wrap; margin-top: 8px; font-size: 12px; color: #64748b; }
    .mode-toggle { position: sticky; top: max(8px, env(safe-area-inset-top)); z-index: 20; display: flex; gap: 0; margin-bottom: 16px; border: 1px solid #2e3947; border-radius: 10px; overflow: hidden; background: #111821; box-shadow: 0 10px 24px rgba(0,0,0,.28); }
    .mode-btn { flex: 1; border: 0; border-radius: 0; padding: 10px 16px; font: inherit; font-weight: 600; font-size: 13px; cursor: pointer; background: transparent; color: #64748b; transition: all .15s; min-height: auto; }
    .mode-btn.active { background: #1e293b; color: #e2e8f0; }
    .mode-btn:hover:not(.active) { background: #1a2330; color: #94a3b8; }
    .mode-panel[hidden] { display: none !important; }
    .mode-panel { display: block; }
    .meeting-segment { padding: 8px 10px; border-left: 3px solid #7dd3fc; margin: 6px 0; background: #0f172a; border-radius: 0 6px 6px 0; font-size: 13px; line-height: 1.45; cursor: pointer; transition: opacity .15s; }
    .meeting-segment.filtered-out { opacity: .25; }
    .meeting-segment .speaker-label { font-weight: 600; color: #7dd3fc; font-size: 12px; margin-bottom: 2px; }
    .meeting-segment .seg-time { color: #64748b; font-size: 11px; margin-left: 8px; }
    .speaker-timeline { display: flex; height: 24px; border-radius: 6px; overflow: hidden; margin: 6px 0; background: #1e293b; cursor: pointer; }
    .speaker-timeline .tl-seg { height: 100%; display: flex; align-items: center; justify-content: center; font-size: 9px; font-weight: 700; color: #000c; transition: opacity .15s; min-width: 4px; }
    .speaker-timeline .tl-seg:hover { opacity: .8; }
    .speaker-filter { display: flex; gap: 6px; flex-wrap: wrap; margin: 6px 0; }
    .speaker-filter button { flex: 0; min-height: auto; padding: 4px 10px; font-size: 11px; border-radius: 999px; border: 1px solid #334155; background: transparent; color: #94a3b8; cursor: pointer; transition: all .15s; }
    .speaker-filter button:hover { background: #1e293b; }
    .speaker-filter button.active { background: #334155; color: #e2e8f0; border-color: #7dd3fc; }
    .dispatch-entry { padding: 6px 8px; border-left: 3px solid #555; margin: 4px 0; background: #0f172a; border-radius: 0 4px 4px 0; font-size: 12px; line-height: 1.4; }
    .dispatch-entry.sent { border-left-color: #34d399; }
    .dispatch-entry.failed { border-left-color: #fb7185; }
    .dispatch-entry .de-type { font-weight: 600; color: #7dd3fc; font-size: 11px; }
    .dispatch-entry .de-time { color: #64748b; font-size: 10px; margin-left: 8px; }
    .dispatch-entry .de-status { font-size: 11px; }
    .dispatch-entry .de-error { color: #fb7185; font-size: 11px; }
    select { width: 100%; border: 1px solid #334155; border-radius: 8px; background: #071019; color: #f8fafc; padding: 10px 12px; font: inherit; font-size: 14px; }
    @media (max-width: 520px) { .row { grid-template-columns: 1fr; } .controls { grid-template-columns: 1fr; } .btn-group { flex-direction: column; } button { width: 100%; } header { flex-direction: column; align-items: stretch; } }
    .status { min-height: 22px; color: #9aa7b6; font-size: 14px; margin-top: 10px; }
    .meter { height: 10px; border-radius: 999px; background: #1f2937; overflow: hidden; margin-top: 10px; }
    .meter > div { height: 100%; width: 0%; background: #34d399; transition: width .12s linear; }
    audio { width: 100%; margin-top: 12px; }
    pre { overflow: auto; max-height: 220px; background: #071019; border: 1px solid #253140; border-radius: 8px; padding: 10px; color: #cbd5e1; }
    .hint { color: #9aa7b6; font-size: 13px; line-height: 1.4; margin-top: 8px; }
    .pill.ok { border-color: #34d399; color: #6ee7b7; }
    .pill.bad { border-color: #fb7185; color: #fda4af; }
    .pill.warn { border-color: #fbbf24; color: #fcd34d; }
    .pill.busy { border-color: #7dd3fc; color: #7dd3fc; }
    .sophia-log-row { white-space: pre-wrap; word-break: break-word; }
    .sophia-log-error { color: #fda4af; }
    .sophia-log-warn { color: #fcd34d; }
    .sophia-log-info { color: #64748b; }
    @media (max-width: 520px) { .row, .controls { grid-template-columns: 1fr; } header { display: block; } .pill { display: inline-block; margin-top: 12px; } }
  </style>
</head>
<body>
<main>
  <header>
    <div class="logo">
      <h1>Sophia</h1>
      <div class="sub">Mobile recorder, transcript capture, memory graph ingest, and owner voiceprint recovery.</div>
    </div>
    <div class="status-bar">
      <div id="statusPill" class="pill busy">state: connecting...</div>
      <div id="netPill" class="pill">net: ...</div>
      <div id="graph" class="pill graph">graph ...</div>
      <div id="modelPill" class="pill">model: ...</div>
      <div id="authStatus" class="pill auth idle">voice: idle</div>
      <div id="sessionPill" class="pill idle" title="Server-side trusted voice session">session: checking...</div>
    </div>
  </header>

  <div class="mode-toggle">
    <button id="agentModeBtn" class="mode-btn active" type="button" aria-selected="true" data-mode="agent">&#x1F916; Agent</button>
    <button id="meetingModeBtn" class="mode-btn" type="button" aria-selected="false" data-mode="meeting">&#x1F91D; Meeting</button>
    <button id="dispatchModeBtn" class="mode-btn" type="button" aria-selected="false" data-mode="dispatch">&#x1F4E4; Dispatch</button>
  </div>

  <div id="agentMode" class="mode-panel" data-mode-panel="agent">
  <section class="auth-section">
    <h2>&#x1F3A4; Voice Authentication <span class="sub">enroll &amp; verify</span></h2>
    <div class="row">
      <div>
        <label for="userId">Speaker</label>
        <input id="userId" value="scott" autocomplete="username">
      </div>
      <div>
        <label for="sessionId">Session</label>
        <input id="sessionId" value="mobile">
      </div>
      <div>
        <label for="deviceId">Device/Mic</label>
        <input id="deviceId" placeholder="phone, headset, etc." style="font-size:13px;padding:8px 10px;">
      </div>
    </div>
    <div class="btn-group">
      <button id="startBtn" class="primary">&#x23FA; Record</button>
      <button id="stopBtn" class="danger" disabled>&#x25A0; Stop</button>
    </div>
    <div id="fallback" class="fallback">
      <label for="audioFile">Upload audio file</label>
      <input id="audioFile" type="file" accept="audio/*">
    </div>
    <div class="meter"><div id="level"></div></div>
    <div id="status" class="status">Tap Record, then speak naturally.</div>
    <audio id="preview" controls hidden></audio>
    <div id="authResult" class="auth-result hidden">
      <div>
        <div class="auth-label">Voice Match</div>
        <div class="auth-score" id="authScore">--%</div>
      </div>
      <div>
        <div class="auth-label">Status</div>
        <div id="authAccepted" class="auth-accepted">--</div>
      </div>
      <div id="enrollCount" class="enroll-count"></div>
      <div id="authDevice" class="enroll-count" style="font-size:11px;color:#64748b;margin-top:2px;"></div>
      <div id="authCandidates" class="enroll-count" style="font-size:11px;color:#94a3b8;margin-top:4px;"></div>
    </div>
    <div class="btn-group">
      <button id="verifyBtn" class="secondary" disabled>&#x1F50D; Verify Voice</button>
      <button id="forgetTrustBtn" class="secondary" style="flex:0 0 auto;min-height:auto;padding:10px 14px;font-size:12px;white-space:nowrap;">Forget trusted session</button>
    </div>
    <div id="trustStatus" class="status" title="Trusted voice session (server-owned)">session: checking the server...</div>
  </section>

  <section class="capture-section">
    <details style="margin-bottom:8px;">
      <summary style="cursor:pointer;color:#64748b;font-size:12px;font-weight:600;">&#x2699; Settings &amp; Status</summary>
      <div id="settingsPanel" style="padding:8px 0;font-size:12px;color:#94a3b8;">
        <div id="llmStatus"><span style="color:#64748b;">LLM: checking...</span></div>
        <div style="margin-top:6px;">
          <button id="testLlmBtn" class="secondary" style="flex:0;padding:4px 10px;min-height:auto;font-size:11px;">&#x1F50C; Test LLM</button>
          <span id="llmTestResult" style="margin-left:8px;font-size:11px;"></span>
        </div>
        <div style="margin-top:6px;">
          <button id="refreshStatusBtn" class="secondary" style="flex:0;padding:4px 10px;min-height:auto;font-size:11px;">&#x21BB; Refresh Status</button>
        </div>
      </div>
    </details>
    <details style="margin-bottom:8px;">
      <summary style="cursor:pointer;color:#64748b;font-size:12px;font-weight:600;">&#x1F50D; Debug Log</summary>
      <div style="margin-top:6px;font-size:11px;color:#64748b;">Refresh failures &amp; retries</div>
      <div id="statusLog" style="max-height:120px;overflow-y:auto;background:#071019;border:1px solid #253140;border-radius:6px;padding:8px;margin-top:4px;font-size:11px;font-family:monospace;line-height:1.5;">
        <div class="sophia-log-info">No refresh failures yet.</div>
      </div>
      <div id="eventLog" style="max-height:200px;overflow-y:auto;background:#071019;border:1px solid #1e293b;border-radius:6px;padding:8px;margin-top:6px;font-size:11px;font-family:monospace;line-height:1.6;">
        <div style="color:#64748b;">No events yet.</div>
      </div>
      <div class="btn-group" style="margin-top:4px;">
        <button id="refreshEventsBtn" class="secondary" style="flex:0;padding:4px 10px;min-height:auto;font-size:10px;">&#x21BB; Refresh</button>
      </div>
    </details>
    <h2>&#x1F4DD; Capture &amp; Save</h2>
    <label for="transcript">Transcript</label>
    <textarea id="transcript" placeholder="Speak or type what was said."></textarea>
    <label for="activityContext">Context</label>
    <input id="activityContext" placeholder="Where / what / why?">
    <div class="btn-group">
      <button id="saveBtn" class="success" disabled>&#x1F4BE; Save</button>
      <button id="clearBtn" class="secondary">&#x1F5D1; Clear</button>
    </div>
    <div id="saveStatus" class="status"></div>
    <div class="inline-meta">
      <span id="captureCount">no captures saved</span>
    </div>
  </section>

  <section>
    <h2>&#x1F510; Admin Voiceprint <span class="sub">reviewed clips only</span></h2>
    <label for="adminKey">Admin voiceprint enrollment key</label>
    <input id="adminKey" type="password" autocomplete="off" placeholder="Required only for admin voiceprint enrollment">
    <div class="hint">Use this only for reviewed Scott-only clips. Live browser recordings are converted to WAV before enrollment; uploaded WAV files are preferred when available.</div>
    <div class="controls">
      <button id="voiceprintBtn" class="warn" disabled>Append clip to owner voiceprint</button>
      <button id="dispatchAuthBtn" class="primary" disabled>Prepare auth event</button>
      <button id="clearKeyBtn" class="secondary">Clear key</button>
    </div>
    <div id="voiceprintStatus" class="status"></div>
  </section>

  <section>
    <label>Latest capture / voiceprint action</label>
    <pre id="latest">{}</pre>
  </section>
  <section>
    <h2>&#x1F464; Enrolled Speakers</h2>
    <div id="speakerList"><span class="status">Loading speakers...</span></div>
    <div class="inline-meta" style="margin-top:6px;">
      <button id="refreshSpeakersBtn" class="secondary" style="flex:0;padding:4px 10px;min-height:auto;font-size:11px;">&#x21BB; Refresh</button>
    </div>
  </section>
  </div>

  <div id="meetingMode" class="mode-panel" data-mode-panel="meeting" hidden>
  <section>
    <h2>&#x1F91D; Meeting Mode <span class="sub">diarize, transcribe &amp; summarize</span></h2>
    <label for="meetingFile">Upload meeting audio</label>
    <input id="meetingFile" type="file" accept="audio/*,video/*">
    <div class="inline-meta" style="margin-top:8px;gap:12px;">
      <label style="font-size:11px;display:flex;align-items:center;gap:4px;">
        Max speakers:
        <select id="meetingMaxSpeakers" style="font-size:11px;padding:2px 4px;">
          <option value="">auto</option>
          <option value="2">2</option>
          <option value="3">3</option>
          <option value="4">4</option>
          <option value="5">5</option>
          <option value="6">6</option>
        </select>
      </label>
    </div>
    <div class="btn-group" style="margin-top:10px;">
      <button id="processMeetingBtn" class="warning" disabled>&#x2699; Process Meeting</button>
      <button id="cancelMeetingBtn" class="danger" hidden>Cancel Meeting</button>
    </div>
    <div class="meter"><div id="meetingProgress"></div></div>
    <div id="meetingQueue" class="status" title="Bounded meeting worker queue (server admission control)">queue: checking...</div>
    <div id="meetingStatus" class="status">Upload an audio file to process.</div>
  </section>
  <section id="meetingResults" style="display:none;">
    <h2>&#x1F4CA; Results</h2>
    <div id="meetingMeta" class="inline-meta"></div>
    <div id="speakerTimeline" class="speaker-timeline"></div>
    <div id="speakerFilter" class="speaker-filter"></div>
    <div id="meetingTranscript" style="margin-top:12px;"></div>
    <div id="meetingSummary" style="margin-top:12px;display:none;">
      <h3>&#x1F4DD; Summary</h3>
      <pre id="summaryText" style="max-height:400px;"></pre>
    </div>
    <div class="btn-group" style="margin-top:10px;">
      <button id="dispatchMeetingBtn" class="primary" disabled>&#x1F4E4; Dispatch to AssistX</button>
      <button id="downloadTranscriptBtn" class="secondary">&#x1F4E5; Download</button>
    </div>
  </section>
  <section id="meetingHistory">
    <h2>&#x1F4C2; Past Meetings</h2>
    <div id="meetingHistoryList" style="max-height:300px;overflow-y:auto;"></div>
    <div id="meetingHistoryStatus" class="status">Loading history...</div>
  </section>
  </div>

  <div id="dispatchMode" class="mode-panel" data-mode-panel="dispatch" hidden>
  <section>
    <h2>&#x1F4E4; Auto-Assist Bridge <span class="sub">dispatch voice events to assistx</span></h2>
    <div class="status-bar" id="dispatchStatusBar">
      <div id="assistxPill" class="pill" style="border-color:#555;color:#9aa7b6;">assistx: checking...</div>
      <div id="autoDispatchPill" class="pill" style="border-color:#555;color:#9aa7b6;display:none;">auto: off</div>
    </div>
    <div class="row" style="margin-top:10px;">
      <div>
        <label for="dispatchUrl">AssistX URL</label>
        <input id="dispatchUrl" value="http://host.docker.internal:8000">
      </div>
      <div>
        <label for="dispatchToken">Webhook Secret</label>
        <input id="dispatchToken" type="password" placeholder="optional">
      </div>
    </div>
    <div style="display:flex;align-items:center;gap:10px;margin-top:8px;">
      <input id="autoDispatchToggle" type="checkbox" style="width:auto;">
      <label for="autoDispatchToggle" style="margin:0;font-size:13px;cursor:pointer;">Auto-dispatch voice events to AssistX</label>
      <button id="saveDispatchConfigBtn" class="secondary" style="flex:0;padding:6px 12px;min-height:auto;font-size:12px;">Save Config</button>
    </div>
  </section>
  <section>
    <h2>&#x1F9EE; Execution Trace</h2>
    <div id="executionTrace" style="font-size:12px;line-height:1.55;background:#071019;border:1px solid #1e293b;border-radius:8px;padding:10px;color:#cbd5e1;"></div>
  </section>
  <section>
    <h2>&#x1F514; Dispatch Event</h2>
    <div class="row">
      <div>
        <label for="dispatchEventType">Event Type</label>
        <select id="dispatchEventType">
          <option value="voice_auth">voice_auth</option>
          <option value="meeting_transcript">meeting_transcript</option>
          <option value="ralph_iteration">ralph_iteration</option>
          <option value="tts_chunk">tts_chunk</option>
          <option value="barge_in">barge_in</option>
          <option value="task_created">task_created</option>
        </select>
      </div>
      <div>
        <label for="dispatchAuto">Auto Dispatch</label>
        <select id="dispatchAuto">
          <option value="true">Yes</option>
          <option value="false">No</option>
        </select>
      </div>
    </div>
    <label for="dispatchText">Event Text</label>
    <textarea id="dispatchText" placeholder="Enter text payload to dispatch to assistx..." style="min-height:60px;"></textarea>
    <label for="dispatchMeta">Metadata (JSON)</label>
    <input id="dispatchMeta" placeholder='{"source":"sophia","confidence":0.95}'>
    <div class="btn-group" style="margin-top:10px;">
      <button id="dispatchSendBtn" class="primary">&#x1F4E4; Send to AssistX</button>
    </div>
  </section>
  <section id="dispatchLogSection">
    <h2>&#x1F4CB; Dispatch Log</h2>
    <div id="dispatchLog" style="max-height:300px;overflow-y:auto;"></div>
  </section>
  </div>
</main>
<script src="/static/sophia-status.js"></script>
<script src="/static/sophia-trust.js"></script>
<script>
(() => {
  // Shared status layer (also used by the new console): one visible state pill,
  // one failure log, one backoff schedule, one refreshTopStatus() loop.
  // Without it every refresh below would have to swallow its own errors again.
  const StatusApi = window.SophiaStatus;
  // Server-owned trusted voice sessions (P0.1): the same shared module the
  // console uses, so the trust rules cannot drift between the two pages.
  const TrustApi = window.SophiaTrust;
  if (!StatusApi) {
    document.getElementById('statusPill').textContent = 'state: degraded — /static/sophia-status.js failed to load';
    document.getElementById('statusLog').innerHTML = '<div class="sophia-log-error">shared status module missing; refresh failures cannot be surfaced</div>';
    throw new Error('SophiaStatus is unavailable');
  }
  const startBtn = document.getElementById('startBtn');
  const stopBtn = document.getElementById('stopBtn');
  const saveBtn = document.getElementById('saveBtn');
  const verifyBtn = document.getElementById('verifyBtn');
  const clearBtn = document.getElementById('clearBtn');
  const statusEl = document.getElementById('status');
  const saveStatus = document.getElementById('saveStatus');
  const transcriptEl = document.getElementById('transcript');
  const preview = document.getElementById('preview');
  const levelEl = document.getElementById('level');
  const latest = document.getElementById('latest');
  const graph = document.getElementById('graph');
  const authStatus = document.getElementById('authStatus');
  const authResult = document.getElementById('authResult');
  const authScore = document.getElementById('authScore');
  const authAccepted = document.getElementById('authAccepted');
  const enrollCount = document.getElementById('enrollCount');
  const captureCount = document.getElementById('captureCount');
  const userId = document.getElementById('userId');
  const sessionId = document.getElementById('sessionId');
  const activityContext = document.getElementById('activityContext');
  const fallback = document.getElementById('fallback');
  const audioFile = document.getElementById('audioFile');
  const adminKey = document.getElementById('adminKey');
  const voiceprintBtn = document.getElementById('voiceprintBtn');
  const clearKeyBtn = document.getElementById('clearKeyBtn');
  const voiceprintStatus = document.getElementById('voiceprintStatus');
  const agentModeBtn = document.getElementById('agentModeBtn');
  const meetingModeBtn = document.getElementById('meetingModeBtn');
  const agentMode = document.getElementById('agentMode');
  const meetingMode = document.getElementById('meetingMode');
  const meetingFile = document.getElementById('meetingFile');
  const processMeetingBtn = document.getElementById('processMeetingBtn');
  const cancelMeetingBtn = document.getElementById('cancelMeetingBtn');
  const meetingStatus = document.getElementById('meetingStatus');
  const meetingProgress = document.getElementById('meetingProgress');
  const meetingResults = document.getElementById('meetingResults');
  const meetingMeta = document.getElementById('meetingMeta');
  const meetingTranscript = document.getElementById('meetingTranscript');
  const meetingSummary = document.getElementById('meetingSummary');
  const summaryText = document.getElementById('summaryText');
  const dispatchModeBtn = document.getElementById('dispatchModeBtn');
  const dispatchMode = document.getElementById('dispatchMode');
  const assistxPill = document.getElementById('assistxPill');
  const dispatchUrl = document.getElementById('dispatchUrl');
  const dispatchToken = document.getElementById('dispatchToken');
  const dispatchEventType = document.getElementById('dispatchEventType');
  const dispatchAuto = document.getElementById('dispatchAuto');
  const dispatchText = document.getElementById('dispatchText');
  const dispatchMeta = document.getElementById('dispatchMeta');
  const dispatchSendBtn = document.getElementById('dispatchSendBtn');
  const dispatchLog = document.getElementById('dispatchLog');
  const executionTrace = document.getElementById('executionTrace');
  const dispatchAuthBtn = document.getElementById('dispatchAuthBtn');
  const dispatchMeetingBtn = document.getElementById('dispatchMeetingBtn');
  const downloadTranscriptBtn = document.getElementById('downloadTranscriptBtn');
  const meetingHistoryList = document.getElementById('meetingHistoryList');
  const meetingHistoryStatus = document.getElementById('meetingHistoryStatus');
  const speakerList = document.getElementById('speakerList');
  const refreshSpeakersBtn = document.getElementById('refreshSpeakersBtn');
  const autoDispatchToggle = document.getElementById('autoDispatchToggle');
  const autoDispatchPill = document.getElementById('autoDispatchPill');
  const saveDispatchConfigBtn = document.getElementById('saveDispatchConfigBtn');
  const statusPill = document.getElementById('statusPill');
  const netPill = document.getElementById('netPill');
  const modelPill = document.getElementById('modelPill');
  const llmStatus = document.getElementById('llmStatus');
  const sessionPill = document.getElementById('sessionPill');
  const trustStatus = document.getElementById('trustStatus');
  const forgetTrustBtn = document.getElementById('forgetTrustBtn');
  const meetingQueue = document.getElementById('meetingQueue');

  // ONE status hub for the page. Every refresh below reports through it:
  //   hub.fetchJSON(path, { scope })  - records its own HTTP/network failure
  //   hub.report(name, health, why)   - degraded / processing / auth needed
  //   hub.retry(name, fn)              - one shared exponential backoff
  //   hub.start(REFRESH_MS)            - the single refreshTopStatus() loop
  const REFRESH_MS = 15000;
  const hub = StatusApi.createStatusHub({
    pill: statusPill,
    log: document.getElementById('statusLog'),
    pillPrefix: 'state: ',
    intervalMs: REFRESH_MS,
    onState: (state, detail) => {
      // The top bar net pill mirrors the shared state instead of showing a
      // permanent "net: ..." placeholder.
      netPill.className = 'pill ' + (state === 'offline' ? 'bad' : (state === 'connected' ? 'ok' : 'warn'));
      netPill.textContent = 'net: ' + (state === 'offline' ? 'offline' : 'online')
        + (state !== 'connected' && detail ? ' — ' + detail : '');
    },
  });

  function panelVisible(panel) { return panel && !panel.hidden; }

  // ---------- trusted voice session (server-owned, P0.1) ----------
  // The server decides; this client mirrors and renders. Same shared module the
  // console loads, so the rules cannot drift. Two properties matter here:
  //   - the server is asked FIRST (on load and by the shared loop below); the
  //     localStorage mirror is read only when /session/status cannot answer, so
  //     a cache entry can never grant trust the server withheld.
  //   - no polling or backoff of its own: 'trust' joins the one
  //     refreshTopStatus() loop, and the module's own timer only repaints the
  //     countdown (it never fetches).
  // speaker/session come from this page's inputs, so /session/status asks about
  // the same identity the last /auth/verify wrote; device_id is the same
  // `sophia_device_id` getDeviceId() already uses for captures.
  const trust = TrustApi
    ? TrustApi.createTrustedSession({
        hub,
        userId: () => userId.value || 'scott',
        sessionId: () => sessionId.value || 'mobile',
      })
    : null;
  if (!trust) {
    sessionPill.className = 'pill warn';
    sessionPill.textContent = 'session: unknown';
    trustStatus.textContent = 'Trusted-session module missing — trust cannot be shown.';
  }

  function trustLabel(s) {
    return s.trusted
      ? 'trusted ' + TrustApi.formatRemaining(s.expiresInMs) + (s.source === 'cache' ? ' (cached)' : '')
      : 'not trusted — ' + s.reason;
  }

  function trustStatusText(s) {
    const bits = [];
    // The countdown is already in the label, so the detail carries the why/ttl.
    if (s.trusted) bits.push('the server trusts this device · ttl ' + TrustApi.formatRemaining(s.ttlMs));
    else bits.push(s.reasonText + ' (' + s.reason + ')');
    // A cache read and a still-owed clear are states the user must be told
    // about; otherwise "forgotten" would look like it worked while it did not.
    if (s.source === 'cache') bits.push('server unreachable, showing the local cache');
    if (s.pendingClear) bits.push('server clear still pending');
    bits.push('device ' + s.deviceId);
    return bits.join(' · ');
  }

  // Repaint only: the 1s countdown must not fetch, and it must not overwrite
  // the verify/capture status lines that share this area.
  function renderTrust(s) {
    const view = s || (trust ? trust.status() : null);
    if (!view) return;
    sessionPill.className = 'pill ' + (view.trusted ? (view.source === 'cache' ? 'warn' : 'ok') : 'warn');
    sessionPill.textContent = 'session: ' + trustLabel(view);
    sessionPill.setAttribute('title', trustStatusText(view));
    trustStatus.textContent = 'session: ' + trustLabel(view) + ' — ' + trustStatusText(view);
    trustStatus.setAttribute('data-trusted', view.trusted ? 'true' : 'false');
    trustStatus.setAttribute('data-trust-reason', view.reason);
    trustStatus.setAttribute('data-trust-source', view.source);
  }

  if (trust) {
    // Registered, not hand-scheduled: the ONE loop refreshes trusted state too.
    hub.register('trust', () => trust.refresh());
    trust.onChange(renderTrust);
  }
  forgetTrustBtn.onclick = async () => {
    if (!trust) return;
    forgetTrustBtn.disabled = true;
    trustStatus.textContent = 'session: forgetting…';
    try {
      await trust.forget();
    } finally {
      forgetTrustBtn.disabled = false;
      renderTrust(trust.status());
    }
  };
  // Changing the speaker or session changes the identity trust is keyed by, so
  // the server is re-read rather than showing the previous answer for a new key.
  // (refreshNow already records its own failure in the hub, hence the guard.)
  [userId, sessionId].forEach((input) => {
    input.addEventListener('change', () => {
      if (!trust) return;
      renderTrust(trust.status());
      hub.refreshNow('trust').catch(() => {});
    });
  });

  let lastScore = null, lastAccepted = null;

  let recorder, stream, chunks = [], blob = null, selectedFile = null, startedAt = 0, recognition = null;
  let audioCtx, analyser, raf, wavSource, wavProcessor, wavGain;
  let wavBuffers = [], wavSampleRate = 0, wavBlob = null;
  let cachedContext = null;
  let lastAuthResult = null, lastMeetingResult = null;
  let meetingTaskWatching = null;
  // Bounded-queue facts the meeting view renders (P1.2), plus the submit/cancel
  // in-flight flags. Same shape as the console's `state.meeting*` fields.
  let meetingQueueSaturated = false, meetingQueueSnapshot = null;
  let meetingSubmitting = false, meetingCancelling = false;

  function updateDispatchActions() {
    dispatchAuthBtn.disabled = !(lastAuthResult && lastAuthResult.accepted);
    dispatchMeetingBtn.disabled = !lastMeetingResult;
  }

  function getDeviceId() {
    const key = 'sophia_device_id';
    let value = localStorage.getItem(key);
    if (!value) {
      value = (crypto.randomUUID && crypto.randomUUID()) || ('device-' + Date.now() + '-' + Math.random().toString(16).slice(2));
      localStorage.setItem(key, value);
    }
    return value;
  }

  async function sha256(text) {
    if (!crypto.subtle) return btoa(text).slice(0, 64);
    const bytes = new TextEncoder().encode(text);
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(hash)).map(b => b.toString(16).padStart(2, '0')).join('');
  }

  function getPosition() {
    return new Promise(resolve => {
      if (!navigator.geolocation) return resolve({});
      navigator.geolocation.getCurrentPosition(
        pos => resolve({
          location_lat: pos.coords.latitude,
          location_lng: pos.coords.longitude,
          location_accuracy_m: pos.coords.accuracy
        }),
        () => resolve({}),
        { enableHighAccuracy: false, timeout: 3500, maximumAge: 300000 }
      );
    });
  }

  async function collectContext() {
    const base = {
      device_id: getDeviceId(),
      user_agent: navigator.userAgent,
      platform: navigator.platform || '',
      language: navigator.language || '',
      languages: navigator.languages || [],
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || '',
      timezone_offset_minutes: new Date().getTimezoneOffset(),
      screen: { width: screen.width, height: screen.height, pixel_ratio: window.devicePixelRatio || 1 },
      hardware_concurrency: navigator.hardwareConcurrency || null,
      device_memory_gb: navigator.deviceMemory || null,
      online: navigator.onLine,
      visibility_state: document.visibilityState,
      page_url: location.href,
      referrer: document.referrer || '',
      activity_context: activityContext.value || '',
      captured_at: new Date().toISOString()
    };
    const fingerprintSource = JSON.stringify({
      ua: base.user_agent,
      platform: base.platform,
      language: base.language,
      timezone: base.timezone,
      screen: base.screen,
      cores: base.hardware_concurrency,
      memory: base.device_memory_gb
    });
    base.device_fingerprint = await sha256(fingerprintSource);
    Object.assign(base, await getPosition());
    cachedContext = base;
    return base;
  }

  // Refresher bodies throw on failure; the hub records the failure in the
  // debug log and in the shared state pill, then clears it on the next success.
  async function fetchGraphStatus() {
    const data = await hub.fetchJSON('/memory-graph/status', { scope: 'graph' });
    if (data.has_password) {
      graph.textContent = 'graph connected: ' + (data.database || 'default');
      hub.ok('graph');
    } else {
      graph.textContent = 'graph needs credentials';
      hub.report('graph', 'warn', 'graph needs credentials');
    }
  }
  hub.register('graph', fetchGraphStatus);

  async function fetchEventLog() {
    const data = await hub.fetchJSON('/events?limit=50', { scope: 'events' });
    const evts = (data.events || []).slice(-50);
    const el = document.getElementById('eventLog');
    if (!evts.length) {
      el.innerHTML = '<div style="color:#64748b;">No events yet.</div>';
      return;
    }
    el.innerHTML = evts.map(e => {
      const p = e.payload || {};
      const text = p.text || p.transcript || '';
      const score = p.score !== undefined ? ' score=' + p.score.toFixed(3) : '';
      const accepted = p.accepted !== undefined ? (p.accepted ? '✓' : '✗') : '';
      const match = p.match_source ? ' match=' + p.match_source : '';
      const fallback = p.fallback_reason ? ' fallback=' + p.fallback_reason : '';
      const info = text ? ' <span style="color:#94a3b8;">' + text.slice(0, 60) + '</span>' : '';
      return '<div style="color:#7dd3fc;">' + e.type + '</div><div style="color:#64748b;margin-left:12px;">' + score + accepted + match + fallback + info + '</div>';
    }).join('');
  }
  const refreshEventLog = () => hub.refreshNow('events');
  document.getElementById('refreshEventsBtn').onclick = refreshEventLog;
  hub.register('events', fetchEventLog);

  // P1.2 bounded meeting queue. Depth + limits come from the /status answer the
  // refresher below already fetches, so saturation is visible *before* an upload
  // instead of only as a 429 afterwards (one request, not a second poll).
  function meetingQueueDepthText(snap) {
    if (!snap || (snap.max_concurrency == null && snap.max_queue == null)) return '';
    const running = Number(snap.in_flight || 0);
    const queued = Number(snap.queued || 0);
    const width = snap.max_concurrency == null ? '?' : snap.max_concurrency;
    const depth = snap.max_queue == null ? '?' : snap.max_queue;
    return running + '/' + width + ' running · ' + queued + '/' + depth + ' queued';
  }

  function renderMeetingQueue(snap, fromStatus) {
    if (!meetingQueue) return;
    const depth = meetingQueueDepthText(snap);
    if (!depth) {
      // A /status answer always carries meeting_queue, so nothing there means
      // this server does not report depth. A 429 body may simply not carry it,
      // and must not erase a depth line that is still true.
      if (fromStatus) meetingQueue.textContent = 'queue: not reported by this server';
      syncMeetingSubmitAffordance();
      return;
    }
    // A 429 body says so with `error`, a /status snapshot with saturated/accepting.
    const full = snap.saturated === true || snap.accepting === false || snap.error === 'meeting_queue_full';
    const used = Number(snap.in_flight || 0) + Number(snap.queued || 0);
    const capacity = snap.capacity == null
      ? Number(snap.max_concurrency || 0) + Number(snap.max_queue || 0)
      : Number(snap.capacity);
    meetingQueue.textContent = 'queue: ' + used + '/' + capacity + ' in use · ' + depth
      + (full
        ? ' — full, new uploads are refused; retry in ' + (snap.retry_after_seconds == null ? '?' : snap.retry_after_seconds) + 's'
        : ' — accepting');
    meetingQueue.style.color = full ? '#fbbf24' : '';
    meetingQueue.setAttribute('data-queue-saturated', full ? 'true' : 'false');
    // The configured limits, machine-readable: same numbers the line shows, so a
    // test can pin them and the submit affordance below cannot disagree with it.
    meetingQueue.setAttribute('data-queue-limits',
      (snap.max_concurrency == null ? '?' : snap.max_concurrency) + '+' + (snap.max_queue == null ? '?' : snap.max_queue));
    meetingQueueSnapshot = {
      in_flight: Number(snap.in_flight || 0),
      queued: Number(snap.queued || 0),
      max_concurrency: snap.max_concurrency == null ? null : Number(snap.max_concurrency),
      max_queue: snap.max_queue == null ? null : Number(snap.max_queue),
      retry_after_seconds: snap.retry_after_seconds == null ? null : Number(snap.retry_after_seconds),
    };
    meetingQueueSaturated = full;
    syncMeetingSubmitAffordance();
  }

  // Saturation is visible *before* submitting, not only after a 429: the line
  // above states the depth and the limits, and this stamps the same state onto the
  // submit control so the user sees it where the decision is made. Deliberately
  // not a disable — the depth is a snapshot from the shared /status read, so a
  // slot may be free by the time the button is pressed, and the server's 429 stays
  // the authority rather than a possibly-stale pill.
  function syncMeetingSubmitAffordance() {
    const hasFile = !!(meetingFile.files && meetingFile.files[0]);
    processMeetingBtn.disabled = meetingSubmitting || !hasFile;
    if (!meetingQueueSaturated) {
      processMeetingBtn.title = '';
      processMeetingBtn.removeAttribute('data-queue-saturated');
      return;
    }
    const snap = meetingQueueSnapshot || {};
    const retry = snap.retry_after_seconds == null ? 'a short while' : (snap.retry_after_seconds + 's');
    processMeetingBtn.title = 'Meeting queue is full (' + (snap.in_flight || 0) + '/' + (snap.max_concurrency == null ? '?' : snap.max_concurrency)
      + ' running, ' + (snap.queued || 0) + '/' + (snap.max_queue == null ? '?' : snap.max_queue)
      + ' queued) — the server would refuse this upload for about ' + retry + '.';
    processMeetingBtn.setAttribute('data-queue-saturated', 'true');
  }

  // 429 on /meeting/process is admission control, not a broken upload: the
  // bounded queue shed the request before anything was staged. It shares the
  // rate limiter's envelope, so one affordance covers both — an honest
  // "server busy — retry in Ns" instead of a generic error string.
  function meetingBusySeconds(body, res) {
    const header = res && res.headers && res.headers.get ? res.headers.get('Retry-After') : null;
    const secs = parseInt((body && body.retry_after_seconds) || header || '0', 10);
    return isFinite(secs) && secs > 0 ? secs : 0;
  }

  function meetingBusyNotice(body, res) {
    const secs = meetingBusySeconds(body, res);
    const why = (body && body.error === 'meeting_queue_full')
      ? 'the meeting worker queue is full'
      : 'the server is shedding load';
    const depth = meetingQueueDepthText(body);
    return 'server busy — retry in ' + (secs > 0 ? secs + 's' : 'a moment')
      + ' (' + why + (depth ? ', ' + depth : '') + '). Nothing was uploaded — press Process Meeting again.';
  }

  async function fetchStatus() {
    const d = await hub.fetchJSON('/status', { scope: 'status' });
    const llm = d.llm || {};
    const prov = llm.intent_provider || llm.provider || 'unknown';
    const enabled = llm.intent_draft_enabled ? '&#x2705;' : '&#x274C;';
    llmStatus.innerHTML = 'LLM: <span style="color:#7dd3fc;">' + prov + '</span>'
      + ' <span style="color:#64748b;">model=' + (llm.intent_model || llm.model) + '</span>'
      + ' <span>' + enabled + '</span>';
    // Honest model pill: "mock" is not a connected model (parity with the console).
    modelPill.className = 'pill ' + (llm.assistant_configured ? 'ok' : 'warn');
    modelPill.textContent = llm.assistant_configured
      ? 'model: ' + (llm.assistant_model || prov)
      : 'model: mock (no LLM configured)';
    renderMeetingQueue(d.meeting_queue, true);
  }
  const refreshStatus = () => hub.refreshNow('status');
  document.getElementById('refreshStatusBtn').onclick = refreshStatus;
  hub.register('status', fetchStatus);
  // One extra /status read when the depth could have just changed (a panel that
  // just opened, a meeting that just freed its slot) instead of a second poll
  // loop. refreshNow records its own failure in the hub, hence the guard.
  const refreshQueueDepth = () => refreshStatus().catch(() => {});

  async function testLlm() {
    const btn = document.getElementById('testLlmBtn');
    const result = document.getElementById('llmTestResult');
    btn.disabled = true;
    result.textContent = 'testing...';
    hub.busy('llm', 'testing provider');
    try {
      const r = await fetch('/llm/test', { method: 'POST' });
      const d = await r.json();
      result.innerHTML = d.ok
        ? '<span style="color:#34d399;">&#x2705; ' + d.provider + ' ok</span>'
        : '<span style="color:#fb7185;">&#x274C; ' + (d.error || 'failed') + '</span>';
      if (d.ok) hub.ok('llm');
      else hub.report('llm', 'warn', 'LLM provider unhealthy: ' + (d.error || 'failed'));
    } catch (err) {
      result.innerHTML = '<span style="color:#fb7185;">&#x274C; ' + err.message + '</span>';
      hub.fail('llm', '/llm/test: ' + err.message);
    } finally {
      btn.disabled = false;
    }
  }
  document.getElementById('testLlmBtn').onclick = testLlm;

  function hasLiveMic() {
    const isLocal = window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1';
    return Boolean((window.isSecureContext || isLocal) && navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);
  }

  function setAuthPill(state, text) {
    authStatus.className = 'pill auth ' + state;
    authStatus.textContent = text;
  }

  function showAuthResult(score, accepted, deviceLabel) {
    authResult.classList.remove('hidden');
    authScore.textContent = (score * 100).toFixed(0) + '%';
    authAccepted.textContent = accepted ? 'ACCEPTED' : 'REJECTED';
    authAccepted.className = accepted ? 'auth-accepted pass' : 'auth-accepted fail';
    const devEl = document.getElementById('authDevice');
    if (devEl) {
      devEl.textContent = deviceLabel ? 'via ' + deviceLabel : '';
      devEl.style.display = deviceLabel ? '' : 'none';
    }
  }

  function renderAuthCandidates(data) {
    const el = document.getElementById('authCandidates');
    if (!el) return;
    const candidates = data && Array.isArray(data.voiceprint_candidates) ? data.voiceprint_candidates : [];
    if (!candidates.length) {
      el.textContent = '';
      return;
    }
    const fallback = data.fallback_used ? (data.fallback_reason || 'historical_fallback') : 'active_head';
    const items = candidates.slice(0, 3).map(c => {
      const label = (c.candidate_type === 'sample' ? 'sample' : 'version') + ' ' + (c.device_id || c.version_id || c.candidate_id || '?');
      return label + ' ' + (c.score * 100).toFixed(0) + '%';
    });
    el.textContent = 'fallback: ' + fallback + ' | options: ' + items.join(' • ');
  }

  const knownWorkers = [
    { node_id: 'x1-370', display_name: 'x1-370', role: 'primary reasoning / local llm', note: 'best for complex reasoning, local voice prep, and agent orchestration' },
    { node_id: 'xwing', display_name: 'xwing', role: 'fast iteration / local llm', note: 'best for quick turnarounds and lighter execution loops' },
    { node_id: 'deathstar', display_name: 'deathstar-XPS-8920', role: 'vram-fit inference / ingest worker', note: 'best for local inference and ingestion-heavy jobs' },
    { node_id: 'macbook-air', display_name: 'Scott’s MacBook Air', role: 'prefill / Sophia response prep', note: 'best for quick iteration and response drafting' },
  ];

  async function renderExecutionTrace(ack) {
    if (!executionTrace) return;
    const lines = [];

    // Step 1: Voice auth
    if (lastAuthResult) {
      lines.push('1) Sophia voice-agent: voiceprint auth ' + (lastAuthResult.accepted ? 'accepted' : 'rejected') +
        ' at ' + ((lastAuthResult.score || 0) * 100).toFixed(0) + '%');
      lines.push('   \u2022 match source: ' + (lastAuthResult.match_source || 'active_head') +
        (lastAuthResult.fallback_used ? ' (fallback)' : ''));
    } else {
      lines.push('1) Sophia voice-agent: waiting for a verified voice clip');
    }

    // Step 2: Dispatch
    if (ack) {
      lines.push('2) AssistX API: ' + (ack.sent ? 'accepted dispatch' : 'dispatch failed') +
        (ack.event_id ? ' event_id=' + ack.event_id : ''));
      if (ack.correlation_id) lines.push('   \u2022 trace: /dispatch/trace/' + ack.correlation_id);
      if (ack.task_id) lines.push('   \u2022 task_id: ' + ack.task_id);
      if (ack.intent_id) lines.push('   \u2022 intent_id: ' + ack.intent_id);
    } else {
      lines.push('2) AssistX API: no dispatch yet');
    }

    executionTrace.innerHTML = lines.filter(Boolean).map(line => '<div>' + line + '</div>').join('');

    // If we have a correlation_id, fetch the real trace
    if (ack && ack.correlation_id && ack.sent) {
      try {
        const trace = await hub.fetchJSON('/dispatch/trace/' + ack.correlation_id, { scope: 'trace' });
        if (trace.events && trace.events.length > 0) {
          const traceLines = ['<div style="margin-top:6px;color:#94a3b8;">--- Trace Events ---</div>'];
          traceLines.push('<div>3) Trace state: ' + (trace.current_state || 'unknown') + '</div>');
          for (const evt of trace.events) {
            const ts = evt.ts ? new Date(evt.ts).toLocaleTimeString() : '';
            traceLines.push('<div>   \u2022 ' + evt.event_type + (ts ? ' at ' + ts : '') + '</div>');
          }
          executionTrace.innerHTML += traceLines.join('');
        } else if (trace.error) {
          executionTrace.innerHTML += '<div style="color:#f87171;">   Trace error: ' + trace.error + '</div>';
        }
      } catch (e) {
        // Recorded by the hub (state pill + debug log) and echoed here.
        executionTrace.innerHTML += '<div style="color:#f87171;">   Trace unavailable: ' + e.message + '</div>';
      }
    }
  }

  async function verifyVoice(mode = 'manual') {
    const audioSrc = selectedFile || blob;
    if (!audioSrc) { return; }
    const form = new FormData();
    form.append('audio', audioSrc, audioSrc.name || 'capture.webm');
    form.append('user_id', userId.value || 'default');
    form.append('session_id', sessionId.value || 'mobile');
    // The device identity binds the server's trusted row to THIS browser, so
    // /session/status can be asked about the same key later. Without it the
    // server keys the row with an empty device_id and every read says
    // `not_found` for a device it actually trusts.
    if (trust) {
      form.append('device_id', trust.identity().device_id);
      form.append('device_fingerprint', trust.identity().device_fingerprint);
    }
    verifyBtn.disabled = true;
    saveStatus.textContent = mode === 'auto' ? 'Auto-verifying voice...' : 'Verifying voice...';
    setAuthPill('enrolling', 'checking...');
    hub.busy('voice', 'verifying voice clip');
    try {
      const res = await fetch('/auth/verify', { method: 'POST', body: form });
      const data = await res.json();
      if (!res.ok) {
        const err = new Error(data.detail || 'Verify failed');
        err.status = res.status;
        throw err;
      }

      lastScore = data.score;
      lastAccepted = data.accepted;
      lastAuthResult = {
        userId: userId.value,
        score: data.score,
        accepted: data.accepted,
        device_id: data.device_id,
        voiceprint_version_id: data.voiceprint_version_id,
        voiceprint_group_key: data.voiceprint_group_key,
        voiceprint_scope: data.voiceprint_scope,
        match_source: data.match_source,
        fallback_used: data.fallback_used,
      };
      updateDispatchActions();

      const matchedDevice = data.device_id && data.device_id !== 'default' ? ' [' + data.device_id + ']' : '';
      showAuthResult(data.score, data.accepted, matchedDevice);
      renderAuthCandidates(data);
      renderExecutionTrace(null);

      const fallbackMsg = data.fallback_used ? ' — fallback ' + (data.fallback_reason || 'historical candidate search') : '';
      const msg = data.accepted
        ? 'Voice verified ✓ score=' + data.score.toFixed(4) + matchedDevice + fallbackMsg
        : 'Voice rejected ✗ score=' + data.score.toFixed(4) + fallbackMsg + ' — admin can append this reviewed clip below';
      saveStatus.textContent = msg;
      // A rejected clip is a real degraded state, not a silent no-op.
      if (data.accepted) hub.ok('voice');
      else hub.report('voice', 'warn', 'voice rejected at score ' + data.score.toFixed(3));

      // Every verify refreshes the trusted session on both sides: the answer's
      // trusted_session block is the server's own record (so the mirror is right
      // even if the read-back below cannot land), then /session/status confirms
      // it. A rejection is a loss of trust, not a no-op — applyVerifyResult
      // turns trusted:false into reason `rejected`.
      if (trust) { trust.applyVerifyResult(data.trusted_session); renderTrust(await trust.refresh()); }

      if (data.accepted && autoDispatchToggle.checked) {
        saveStatus.textContent = msg + ' — dispatching to AssistX...';
        const result = await autoDispatch('voice_auth',
          'Voice auth: user=' + userId.value + ' score=' + (data.score * 100).toFixed(0) + '%',
          { score: data.score, accepted: data.accepted, userId: userId.value, device_id: data.device_id }
        );
        saveStatus.textContent = msg + (result.sent ? ' — dispatched ✓' : ' — dispatch failed');
      }
    } catch (err) {
      setAuthPill('fail', 'error');
      saveStatus.textContent = 'Verify error: ' + err.message;
      // 401/403 means the server wants an identity we do not have.
      if (err && (err.status === 401 || err.status === 403)) hub.authNeeded('voice', err.message);
      else hub.fail('voice', '/auth/verify: ' + err.message);
    } finally {
      verifyBtn.disabled = !(blob || selectedFile);
    }
  }

  function enableFallback(message) {
    fallback.classList.add('active');
    startBtn.disabled = true;
    stopBtn.disabled = true;
    if (message) statusEl.textContent = message;
  }

  function updateActionButtons() {
    const hasAudio = Boolean(blob || selectedFile || wavBlob);
    saveBtn.disabled = !hasAudio && !transcriptEl.value.trim();
    voiceprintBtn.disabled = !hasAudio;
  }

  function makeRecognition() {
    const Ctor = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Ctor) return null;
    const rec = new Ctor();
    rec.continuous = true;
    rec.interimResults = true;
    rec.lang = 'en-US';
    rec.onresult = (event) => {
      let finalText = '';
      let interim = '';
      for (let i = 0; i < event.results.length; i++) {
        const text = event.results[i][0].transcript;
        if (event.results[i].isFinal) finalText += text + ' ';
        else interim += text;
      }
      transcriptEl.value = (finalText + interim).trim();
      updateActionButtons();
    };
    rec.onerror = () => { statusEl.textContent = 'Browser transcription paused; audio is still recording.'; };
    return rec;
  }

  function startMeter(inputStream) {
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    const source = audioCtx.createMediaStreamSource(inputStream);
    analyser = audioCtx.createAnalyser();
    analyser.fftSize = 256;
    source.connect(analyser);
    const data = new Uint8Array(analyser.frequencyBinCount);
    const tick = () => {
      analyser.getByteFrequencyData(data);
      const avg = data.reduce((a, b) => a + b, 0) / data.length;
      levelEl.style.width = Math.min(100, avg * 1.6) + '%';
      raf = requestAnimationFrame(tick);
    };
    tick();
  }

  function startWavCapture(inputStream) {
    if (!audioCtx) return;
    wavBuffers = [];
    wavBlob = null;
    wavSampleRate = audioCtx.sampleRate;
    wavSource = audioCtx.createMediaStreamSource(inputStream);
    wavProcessor = audioCtx.createScriptProcessor(4096, 1, 1);
    wavGain = audioCtx.createGain();
    wavGain.gain.value = 0;
    wavProcessor.onaudioprocess = (event) => {
      const input = event.inputBuffer.getChannelData(0);
      wavBuffers.push(new Float32Array(input));
    };
    wavSource.connect(wavProcessor);
    wavProcessor.connect(wavGain);
    wavGain.connect(audioCtx.destination);
  }

  function stopWavCapture() {
    try { wavProcessor && wavProcessor.disconnect(); } catch {}
    try { wavSource && wavSource.disconnect(); } catch {}
    try { wavGain && wavGain.disconnect(); } catch {}
    wavProcessor = null;
    wavSource = null;
    wavGain = null;
    if (wavBuffers.length && wavSampleRate) wavBlob = encodeWav(wavBuffers, wavSampleRate);
  }

  function encodeWav(buffers, sampleRate) {
    const length = buffers.reduce((total, buf) => total + buf.length, 0);
    const samples = new Float32Array(length);
    let offset = 0;
    buffers.forEach(buf => { samples.set(buf, offset); offset += buf.length; });
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    function writeString(pos, value) {
      for (let i = 0; i < value.length; i++) view.setUint8(pos + i, value.charCodeAt(i));
    }
    writeString(0, 'RIFF');
    view.setUint32(4, 36 + samples.length * 2, true);
    writeString(8, 'WAVE');
    writeString(12, 'fmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeString(36, 'data');
    view.setUint32(40, samples.length * 2, true);
    let pos = 44;
    for (let i = 0; i < samples.length; i++, pos += 2) {
      const s = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(pos, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return new Blob([view], { type: 'audio/wav' });
  }

  async function start() {
    chunks = [];
    blob = null;
    selectedFile = null;
    wavBlob = null;
    lastScore = null;
    lastAccepted = null;
    lastAuthResult = null;
    updateDispatchActions();
    updateActionButtons();
    saveStatus.textContent = '';
    if (!hasLiveMic()) {
      enableFallback('Live microphone recording needs HTTPS on iOS Safari. Use the audio file picker below to record or upload.');
      return;
    }
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    startMeter(stream);
    startWavCapture(stream);
    recorder = new MediaRecorder(stream);
    recorder.ondataavailable = (ev) => { if (ev.data.size) chunks.push(ev.data); };
    recorder.onstop = () => {
      blob = new Blob(chunks, { type: recorder.mimeType || 'audio/webm' });
      preview.src = URL.createObjectURL(blob);
      preview.hidden = false;
      updateActionButtons();
      verifyBtn.disabled = false;
      statusEl.textContent = 'Recording stopped. Auto-verifying voice...';
      verifyVoice('auto');
    };
    recognition = makeRecognition();
    try { recognition && recognition.start(); } catch {}
    recorder.start();
    startedAt = Date.now();
    startBtn.disabled = true;
    stopBtn.disabled = false;
    statusEl.textContent = 'Recording...';
  }

  function stop() {
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    if (recognition) { try { recognition.stop(); } catch {} }
    stopWavCapture();
    if (stream) stream.getTracks().forEach(t => t.stop());
    if (raf) cancelAnimationFrame(raf);
    if (audioCtx) audioCtx.close();
    levelEl.style.width = '0%';
    startBtn.disabled = false;
    stopBtn.disabled = true;
    updateActionButtons();
    statusEl.textContent = 'Recording stopped. Review transcript, then save or append to voiceprint.';
  }

  async function save() {
    const form = new FormData();
    if (selectedFile) form.append('audio', selectedFile, selectedFile.name || 'ios-capture');
    else if (blob) form.append('audio', blob, 'capture.webm');
    form.append('transcript', transcriptEl.value || '');
    form.append('user_id', userId.value || 'default');
    form.append('session_id', sessionId.value || 'mobile');
    form.append('duration_ms', String(startedAt ? Date.now() - startedAt : 0));
    const context = await collectContext();
    form.append('device_id', context.device_id || '');
    form.append('device_fingerprint', context.device_fingerprint || '');
    form.append('client_context', JSON.stringify(context));
    form.append('activity_context', activityContext.value || '');
    if (context.location_lat != null) form.append('location_lat', String(context.location_lat));
    if (context.location_lng != null) form.append('location_lng', String(context.location_lng));
    if (context.location_accuracy_m != null) form.append('location_accuracy_m', String(context.location_accuracy_m));
    saveStatus.textContent = 'Saving...';
    hub.busy('capture', 'saving capture');
    const res = await fetch('/capture', { method: 'POST', body: form });
    const data = await res.json();
    latest.textContent = JSON.stringify(data, null, 2);
    if (!res.ok) {
      const err = new Error(data.detail || 'Capture failed');
      err.status = res.status;
      throw err;
    }
    const count = parseInt(localStorage.getItem('sophia_capture_count') || '0') + 1;
    localStorage.setItem('sophia_capture_count', String(count));
    captureCount.textContent = count + ' capture' + (count !== 1 ? 's' : '') + ' saved';
    saveStatus.textContent = data.graph_saved ? 'Saved to sidecar and Neo4j.' : 'Saved locally; graph not written.';
    hub.ok('capture');
  }

  async function appendVoiceprint() {
    const key = adminKey.value || '';
    if (!key.trim()) throw new Error('Admin enrollment key is required.');
    const form = new FormData();
    if (selectedFile) form.append('audio', selectedFile, selectedFile.name || 'owner-admin-upload.wav');
    else if (wavBlob) form.append('audio', wavBlob, 'owner-admin-recording.wav');
    else if (blob) form.append('audio', blob, 'owner-admin-recording.webm');
    else throw new Error('Record or upload an audio clip first.');
    form.append('user_id', userId.value || 'scott');
    form.append('session_id', sessionId.value || 'mobile');
    form.append('admin_key', key);
    form.append('transcript', transcriptEl.value || '');
    form.append('activity_context', activityContext.value || '');
    const context = cachedContext || await collectContext();
    form.append('device_id', context.device_id || '');
    form.append('device_fingerprint', context.device_fingerprint || '');
    form.append('client_context', JSON.stringify(context));
    voiceprintStatus.textContent = 'Appending voiceprint sample...';
    hub.busy('voiceprint', 'appending owner clip');
    const res = await fetch('/voiceprints/owner-override-enroll', { method: 'POST', body: form });
    const data = await res.json();
    latest.textContent = JSON.stringify(data, null, 2);
    if (!res.ok) {
      const err = new Error(data.detail || 'Voiceprint append failed');
      err.status = res.status;
      throw err;
    }
    hub.ok('voiceprint');
    voiceprintStatus.textContent = 'Owner voiceprint updated. Re-checking this clip...';
    loadSpeakers();
    await verifyVoice('auto');
    voiceprintStatus.textContent = 'Owner voiceprint updated. Use a separate held-out clip for final confidence.';
  }

  // Button handlers keep their inline label, and every failure is also recorded
  // in the shared state + debug log instead of only a local status line.
  startBtn.onclick = () => start().catch(err => {
    const why = err && err.message ? err.message : 'browser blocked live capture';
    enableFallback('Microphone unavailable here: ' + why);
    hub.report('microphone', 'warn', why);
  });
  stopBtn.onclick = stop;
  saveBtn.onclick = () => save().catch(err => {
    saveStatus.textContent = 'Save error: ' + err.message;
    hub.fail('capture', '/capture: ' + err.message);
  });
  voiceprintBtn.onclick = () => appendVoiceprint().catch(err => {
    voiceprintStatus.textContent = err.message;
    hub.fail('voiceprint', '/voiceprints/owner-override-enroll: ' + err.message);
  });
  verifyBtn.onclick = () => verifyVoice('manual');
  transcriptEl.oninput = updateActionButtons;
  audioFile.onchange = () => {
    selectedFile = audioFile.files && audioFile.files[0] ? audioFile.files[0] : null;
    blob = null;
    wavBlob = null;
    lastScore = null;
    lastAccepted = null;
    lastAuthResult = null;
    updateDispatchActions();
    if (selectedFile) {
      preview.src = URL.createObjectURL(selectedFile);
      preview.hidden = false;
      updateActionButtons();
      verifyBtn.disabled = false;
      authResult.classList.add('hidden');
      startedAt = Date.now();
      statusEl.textContent = 'Audio selected. Auto-verifying voice...';
      verifyVoice('auto');
    }
  };
  clearKeyBtn.onclick = () => {
    adminKey.value = '';
    voiceprintStatus.textContent = '';
  };
  clearBtn.onclick = () => {
    transcriptEl.value = '';
    activityContext.value = '';
    preview.hidden = true;
    blob = null;
    selectedFile = null;
    wavBlob = null;
    lastScore = null;
    lastAccepted = null;
    lastAuthResult = null;
    updateDispatchActions();
    audioFile.value = '';
    updateActionButtons();
    verifyBtn.disabled = true;
    authResult.classList.add('hidden');
    latest.textContent = '{}';
  };

  function switchMode(mode, opts = {}) {
    if (!['agent', 'meeting', 'dispatch'].includes(mode)) mode = 'agent';
    const panels = { agent: agentMode, meeting: meetingMode, dispatch: dispatchMode };
    const buttons = { agent: agentModeBtn, meeting: meetingModeBtn, dispatch: dispatchModeBtn };
    Object.entries(panels).forEach(([name, el]) => {
      el.hidden = name !== mode;
    });
    Object.entries(buttons).forEach(([name, btn]) => {
      const active = name === mode;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    if (opts.persist !== false && location.hash !== '#' + mode) {
      history.replaceState(null, '', '#' + mode);
    }
    if (mode === 'meeting') {
      loadMeetingHistory();
      // Re-attach to a task started before a refresh or a server restart.
      resumeMeetingTask();
      // Show the current queue depth straight away rather than whatever the last
      // poll happened to leave on the line.
      refreshQueueDepth();
    } else if (mode === 'dispatch') {
      refreshDispatchStatus();
    }
  }
  agentModeBtn.onclick = () => switchMode('agent');
  meetingModeBtn.onclick = () => switchMode('meeting');
  dispatchModeBtn.onclick = () => switchMode('dispatch');
  window.addEventListener('hashchange', () => switchMode(location.hash.slice(1), { persist: false }));

  meetingFile.onchange = () => {
    meetingStatus.textContent = meetingFile.files && meetingFile.files[0]
      ? 'Ready to process: ' + meetingFile.files[0].name
      : 'Upload an audio file to process.';
    meetingResults.style.display = 'none';
    syncMeetingSubmitAffordance();
  };

  function meetingDoneLine(data) {
    return 'Done. ' + (data.segments || []).length + ' segments, ' + data.num_speakers + ' speaker(s).';
  }

  function renderMeetingResult(data) {
    meetingProgress.style.width = '100%';
    lastMeetingResult = data;
    updateDispatchActions();
    const graphBadge = data.graph_saved ? '&#x1F5C4; graph saved' : (data.graph_error ? '&#x26A0; graph error' : '');
    meetingStatus.textContent = meetingDoneLine(data);
    meetingMeta.innerHTML = '<span>' + data.duration_s + 's audio</span><span>' + data.num_speakers + ' speaker(s)</span><span>' + (data.segments || []).length + ' segments</span>' + (graphBadge ? '<span>' + graphBadge + '</span>' : '');
    renderTimeline(data);
    meetingResults.style.display = '';
  }

  function renderLiveSegments(segments) {
    meetingResults.style.display = '';
    meetingMeta.innerHTML = '<span>live</span><span>' + segments.length + ' segment(s) so far</span>';
    meetingTranscript.innerHTML = segments.map(s =>
      '<div class="meeting-segment"><div class="speaker-label">' + (s.speaker_label || 'Speaker ?')
      + ' <span class="seg-time">' + (s.start || 0).toFixed(1) + 's - ' + (s.end || 0).toFixed(1) + 's</span></div><div>'
      + (s.transcript || (s.status === 'skipped' ? '(too short)' : '(pending)')) + '</div></div>'
    ).join('');
  }

  // Streams one meeting task over the per-task websocket. Falls back to
  // 1.5s polling of /meeting/status/{task_id} if the socket cannot be
  // established (proxies that drop upgrades, etc). Resolves with the task
  // record; throws on task error.
  // The task id is remembered so a refresh (or a reconnect to a restarted server)
  // re-attaches to the same durable task instead of stranding it as "Processing".
  const MEETING_TASK_KEY = 'sophia_meeting_task_id';
  const meetingTaskActive = (s) => s === 'queued' || s === 'processing';
  function storedMeetingTask() {
    try { return localStorage.getItem(MEETING_TASK_KEY) || ''; } catch (e) { return ''; }
  }
  function rememberMeetingTask(id) {
    try { localStorage.setItem(MEETING_TASK_KEY, id); } catch (e) {}
  }
  function forgetMeetingTask() {
    try { localStorage.removeItem(MEETING_TASK_KEY); } catch (e) {}
  }
  function watchMeetingTask(taskId) {
    return new Promise((resolve, reject) => {
      let settled = false;
      const live = [];
      let ws = null;
      let pollTimer = null;
      const finish = (rec) => {
        if (settled) return;
        settled = true;
        if (pollTimer) clearTimeout(pollTimer);
        if (ws) { try { ws.close(); } catch (e) {} }
        if (rec && rec.status === 'completed' && rec.result) { resolve(rec); }
        // Every other settled status (error, failed, interrupted) is terminal.
        // A cancelled task is terminal too, but it is not a failure — the flag
        // rides along so the caller can say "cancelled", not "Error".
        else if (rec && rec.status && !meetingTaskActive(rec.status)) {
          const err = new Error(rec.error || ('Meeting ' + rec.status));
          err.cancelled = rec.cancel_requested === true || rec.step === 'cancelled';
          reject(err);
        }
        else { reject(new Error('watch ended before task finished')); }
      };
      const startPolling = () => {
        if (settled || pollTimer) return;
        hub.report('meeting', 'warn', 'live stream unavailable; polling task status');
        const tick = async () => {
          if (settled) return;
          try {
            const t = await hub.fetchJSON('/meeting/status/' + taskId, { scope: 'meeting' });
            if (!t.status || !meetingTaskActive(t.status)) { finish(t); return; }
            // The poll is one of the cancel's settling paths, so it carries the same
            // "a cancel is in flight" guard the websocket frames do.
            if (t.cancel_requested && !meetingCancelling) {
              meetingCancelling = true;
              meetingStatus.textContent = 'Cancelling - stops at the next checkpoint.';
            }
            if (!meetingCancelling) {
              meetingProgress.style.width = Math.max(5, t.progress_pct || 0) + '%';
              meetingStatus.textContent = t.step || 'Processing...';
            }
          } catch (e) {
            if (settled) return;
            hub.report('meeting', 'error', '/meeting/status/' + taskId + ': ' + e.message);
            settled = true;
            reject(e);
            return;
          }
          pollTimer = setTimeout(tick, 1500);
        };
        pollTimer = setTimeout(tick, 1500);
      };
      try {
        ws = new WebSocket((location.protocol === 'https:' ? 'wss' : 'ws') + '://' + location.host + '/meeting/ws/' + taskId);
      } catch (e) { startPolling(); return; }
      ws.onmessage = (evt) => {
        let msg;
        try { msg = JSON.parse(evt.data); } catch (e) { return; }
        const p = msg.payload || {};
        if (msg.type === 'ping') return;
        if (msg.type === 'meeting_segment') {
          live.push(p);
          meetingStatus.textContent = 'transcribing segment ' + p.index + '/' + p.total;
          renderLiveSegments(live);
          return;
        }
        if (msg.type === 'meeting_speakers') {
          meetingStatus.textContent = p.num_speakers + ' speaker(s) detected';
          return;
        }
        if (msg.type !== 'meeting_progress') return;
        // A cancel already in flight is visible on the button; the frame must not
        // overwrite it with the step the task was on when the cancel was asked for.
        if (!p.cancelled && !meetingCancelling) {
          meetingProgress.style.width = Math.max(5, p.pct || 0) + '%';
          meetingStatus.textContent = p.step === 'transcribing' && p.total
            ? 'transcribing segment ' + p.segment + '/' + p.total
            : (p.step || 'Processing...');
        }
        // `cancelled` is a third terminal step (the task did not fail; the user
        // stopped it) and closes the stream exactly like done/error do.
        if (p.step === 'done' || p.step === 'error' || p.cancelled || (p.status && !meetingTaskActive(p.status))) {
          hub.fetchJSON('/meeting/status/' + taskId, { scope: 'meeting' }).then(finish).catch(() => startPolling());
        }
      };
      ws.onerror = () => { if (!settled) { hub.note('warn', 'meeting', 'websocket error; falling back to status polling'); startPolling(); } };
      ws.onclose = () => { if (!settled) { hub.note('warn', 'meeting', 'websocket closed before the task finished; falling back to status polling'); startPolling(); } };
    });
  }

  // A cancel is not a failure: the meeting stopped because the user asked it to, and
  // "Error:" would blame the server for a deliberate act. The task is forgotten
  // either way — it will never progress again.
  function showMeetingCancelled(msg) {
    forgetMeetingTask();
    meetingStatus.textContent = 'Cancelled. ' + (msg || 'The meeting stopped and its staged upload was discarded.');
    meetingProgress.style.width = '0%';
    meetingCancelling = false;
    renderMeetingCancel(null);
    hub.report('meeting', 'warn', 'meeting cancelled');
  }
  // Cancel is offered only while a task this page is watching is still live, and
  // is disabled while the request is in flight so a double click cannot fire two.
  function renderMeetingCancel(record) {
    if (!cancelMeetingBtn) return;
    const taskId = meetingTaskWatching;
    const live = !!taskId && !!record
      && record.task_id === taskId
      && meetingTaskActive(record.status)
      && record.cancel_requested !== true;
    // One concept, so the flag and the disabled state cannot disagree: the control
    // is an active offer only while the task is live *and* no cancel is in flight.
    const offerable = live && !meetingCancelling;
    cancelMeetingBtn.hidden = !taskId;
    cancelMeetingBtn.disabled = !offerable;
    cancelMeetingBtn.textContent = meetingCancelling ? 'Cancelling...' : 'Cancel Meeting';
    cancelMeetingBtn.setAttribute('data-cancellable', offerable ? 'true' : 'false');
  }
  async function cancelMeetingTask() {
    const taskId = meetingTaskWatching;
    if (!taskId || meetingCancelling) return;
    meetingCancelling = true;
    renderMeetingCancel({ task_id: taskId, status: 'processing' });
    meetingStatus.textContent = 'Cancelling...';
    let res, body = {};
    try {
      res = await fetch('/meeting/cancel', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task_id: taskId }),
      });
      body = await res.json().catch(() => ({}));
    } catch (err) {
      meetingCancelling = false;
      meetingStatus.textContent = 'Could not reach the server to cancel: ' + (err.message || err);
      hub.fail('meeting', '/meeting/cancel: ' + (err.message || err));
      renderMeetingCancel({ task_id: taskId, status: 'processing' });
      return;
    }
    if (res.status === 404) {
      // Retention pruned it (or it never existed): nothing left to watch. The
      // panel settles here rather than waiting for a terminal frame that will
      // never come — the server deliberately holds the socket of an unknown id
      // open, so the watch is abandoned and the next upload starts a new one.
      forgetMeetingTask();
      meetingCancelling = false;
      meetingTaskWatching = null;
      meetingProgress.style.width = '0%';
      meetingStatus.textContent = 'That meeting is no longer on the server - nothing to cancel.';
      renderMeetingCancel(null);
      hub.report('meeting', 'warn', 'cancel target already gone');
      return;
    }
    if (res.status === 409) {
      // Already terminal: settle from the record the answer carries rather than
      // waiting for a terminal frame that may already have been published.
      meetingCancelling = false;
      const rec = body.task;
      meetingTaskWatching = null;
      renderMeetingCancel(null);
      if (rec && rec.status === 'completed' && rec.result) { renderMeetingResult(rec.result); }
      else showMeetingCancelled(rec ? (rec.error || ('Meeting already ' + rec.status)) : 'Meeting already finished');
      refreshQueueDepth();
      return;
    }
    if (!res.ok) {
      meetingCancelling = false;
      meetingStatus.textContent = 'Cancel failed: ' + (body.detail || ('HTTP ' + res.status));
      hub.fail('meeting', '/meeting/cancel: HTTP ' + res.status);
      renderMeetingCancel({ task_id: taskId, status: 'processing' });
      return;
    }
    // 200 (a queued meeting, already settled) or 202 (running, stops at its next
    // checkpoint). Either way the watch stays the single owner of the outcome: the
    // WS terminal frame - or the 1.5s status poll - settles the panel, which is
    // also why the button stays disabled until then.
    meetingStatus.textContent = body.settled
      ? 'Cancelled. The queued meeting was dropped and its upload discarded.'
      : 'Cancelling - the meeting stops at its next checkpoint (a stage already running finishes first).';
    hub.report('meeting', 'busy', 'cancel requested');
    refreshQueueDepth();
  }
  if (cancelMeetingBtn) cancelMeetingBtn.onclick = cancelMeetingTask;

  // Single owner of a running task: used by a fresh upload and by refresh
  // recovery so a task is never watched twice.
  async function followMeetingTask(taskId) {
    if (meetingTaskWatching === taskId) return;
    meetingTaskWatching = taskId;
    renderMeetingCancel({ task_id: taskId, status: 'processing' });
    hub.busy('meeting', 'meeting task running');
    try {
      const rec = await watchMeetingTask(taskId);
      renderMeetingResult(rec.result);
      if (autoDispatchToggle.checked && rec.result.transcript) {
        meetingStatus.textContent = 'Done. Dispatching to AssistX...';
        const dispatchMeta = {
          duration_s: rec.result.duration_s,
          num_speakers: rec.result.num_speakers,
          meeting_id: rec.result.meeting_id,
          graph_saved: rec.result.graph_saved,
        };
        const dispatchResult = await autoDispatch('meeting_transcript', rec.result.transcript.slice(0, 500), dispatchMeta);
        if (dispatchResult.sent) {
          meetingMeta.innerHTML += '<span>&#x1F4E4; dispatched</span>';
        }
      }
      meetingStatus.textContent = meetingDoneLine(rec.result);
      hub.ok('meeting');
    } catch (err) {
      if (err && err.cancelled) showMeetingCancelled(err.message);
      else {
        forgetMeetingTask();
        meetingStatus.textContent = 'Error: ' + err.message;
        meetingProgress.style.width = '0%';
        hub.fail('meeting', err.message);
      }
    } finally {
      meetingTaskWatching = null;
      meetingCancelling = false;
      renderMeetingCancel(null);
      syncMeetingSubmitAffordance();
      // The slot this meeting held is back: re-read the depth so the queue line
      // stops claiming the server is full.
      refreshQueueDepth();
    }
  }

  // Re-attaches to the last remembered task (browser refresh, or reconnecting to
  // a server that restarted and reconciled the task). The re-attach fetch uses
  // the shared backoff, and a failed re-attach is reported — previously it
  // returned silently and left the panel stuck on "Loading history...".
  async function resumeMeetingTask() {
    const taskId = storedMeetingTask();
    if (!taskId || meetingTaskWatching === taskId) return;
    let t;
    try {
      t = await hub.retry(
        'meeting resume',
        () => hub.fetchJSON('/meeting/status/' + taskId, { scope: 'meeting' }),
        { label: 're-attach meeting task ' + taskId.slice(0, 8), maxAttempts: 4 }
      );
    } catch (err) {
      if (err && err.status === 404) { forgetMeetingTask(); return; }   // pruned by retention
      if (err && err.status === 410) { forgetMeetingTask(); return; }   // expired task
      meetingStatus.textContent = 'Could not re-attach to the previous meeting task: ' + err.message;
      return;
    }
    if (!t || !t.status) { forgetMeetingTask(); return; }
    if (meetingTaskActive(t.status)) {
      meetingProgress.style.width = Math.max(5, t.progress_pct || 0) + '%';
      meetingStatus.textContent = 'Reconnected to in-progress meeting...';
      await followMeetingTask(taskId);
      return;
    }
    forgetMeetingTask();
    if (t.status === 'completed' && t.result) { renderMeetingResult(t.result); hub.ok('meeting'); return; }
    // A task cancelled before this page reloaded is settled, not failed.
    if (t.cancel_requested === true || t.step === 'cancelled') { showMeetingCancelled(t.error); return; }
    meetingStatus.textContent = 'Error: ' + (t.error || ('meeting ' + t.status));
    meetingProgress.style.width = '0%';
    hub.fail('meeting', t.error || ('meeting ' + t.status));
  }

  async function processMeeting() {
    const file = meetingFile.files && meetingFile.files[0];
    if (!file) return;
    meetingSubmitting = true; syncMeetingSubmitAffordance();
    meetingProgress.style.width = '5%';
    meetingStatus.textContent = 'Uploading...';
    meetingResults.style.display = 'none';
    const form = new FormData();
    form.append('audio', file, file.name || 'meeting.webm');
    form.append('summarize', 'true');
    const maxSpk = document.getElementById('meetingMaxSpeakers').value;
    if (maxSpk) form.append('max_speakers', maxSpk);
    try {
      const res = await fetch('/meeting/process', { method: 'POST', body: form });
      const init = await res.json();
      if (res.status === 429) {
        // Admission control, not a broken upload (P1.2): the bounded queue shed
        // the request, so nothing was staged and no task row exists. The
        // remembered task is deliberately left alone — a meeting this page is
        // already watching must not be forgotten because *another* upload was
        // refused — and the depth in the 429 body updates the queue line.
        renderMeetingQueue(init);
        meetingProgress.style.width = '0%';
        meetingStatus.textContent = meetingBusyNotice(init, res);
        hub.report('meeting', 'busy', meetingBusySeconds(init, res) > 0
          ? 'server busy; retry in ' + meetingBusySeconds(init, res) + 's'
          : 'server busy; retry shortly');
        // Re-read /status so the queue line agrees with the server (the hub has
        // already recorded its own failure if this cannot land).
        refreshStatus().catch(() => {});
        return;
      }
      if (!res.ok) {
        const err = new Error(init.detail || 'Upload failed');
        err.status = res.status;
        throw err;
      }
      forgetMeetingTask();
      rememberMeetingTask(init.task_id);
      meetingStatus.textContent = 'Processing...';
      hub.busy('meeting', 'meeting uploaded; processing');
      await followMeetingTask(init.task_id);
    } catch (err) {
      forgetMeetingTask();
      meetingStatus.textContent = 'Error: ' + err.message;
      meetingProgress.style.width = '0%';
      hub.fail('meeting', '/meeting/process: ' + err.message);
    } finally {
      meetingSubmitting = false;
      syncMeetingSubmitAffordance();
    }
  }

  const SPEAKER_COLORS = ['#7dd3fc','#34d399','#fbbf24','#fb7185','#a78bfa','#f472b6','#fb923c','#4ade80'];
  let meetingFilterSpeaker = null;

  function renderTimeline(data) {
    const dur = data.duration_s || 1;
    const segments = data.segments || [];
    const tl = document.getElementById('speakerTimeline');
    tl.innerHTML = segments.map(s => {
      const w = Math.max(2, ((s.end - s.start) / dur) * 100);
      const color = SPEAKER_COLORS[(s.speaker + 1) % SPEAKER_COLORS.length];
      return '<div class="tl-seg" style="width:' + w + '%;background:' + color + ';" title="' + (s.name || 'Spk ' + (s.speaker+1)) + ' ' + s.start.toFixed(1) + 's-' + s.end.toFixed(1) + 's"></div>';
    }).join('');

    const names = [...new Set(segments.map(s => s.name || 'Speaker ' + (s.speaker + 1)))];
    const filter = document.getElementById('speakerFilter');
    filter.innerHTML = '<button class="active" data-spk="">All</button>' + names.map(n => {
      const seg = segments.find(s => (s.name || 'Speaker ' + (s.speaker + 1)) === n);
      const idx = seg ? (seg.speaker + 1) % SPEAKER_COLORS.length : 0;
      return '<button data-spk="' + n.replace(/"/g,'&quot;') + '" style="border-color:' + SPEAKER_COLORS[idx] + ';">' + n + '</button>';
    }).join('');
    filter.querySelectorAll('button').forEach(btn => {
      btn.onclick = () => {
        meetingFilterSpeaker = btn.dataset.spk || null;
        filter.querySelectorAll('button').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        renderSegments(data);
      };
    });
    meetingFilterSpeaker = null;
    renderSegments(data);
  }

  function renderSegments(data) {
    const segments = data.segments || [];
    const html = segments.map(s => {
      const name = s.name || 'Speaker ' + (s.speaker + 1);
      const match = meetingFilterSpeaker && name !== meetingFilterSpeaker;
      const time = s.start.toFixed(1) + 's - ' + s.end.toFixed(1) + 's';
      const color = SPEAKER_COLORS[(s.speaker + 1) % SPEAKER_COLORS.length];
      const clusterConf = s.cluster_confidence ? 'c:' + (s.cluster_confidence*100).toFixed(0) + '%' : '';
      const verifConf = s.confidence ? 'v:' + (s.confidence*100).toFixed(0) + '%' : '';
      const confs = [clusterConf, verifConf].filter(Boolean).join(' ');
      return '<div class="meeting-segment' + (match ? ' filtered-out' : '') + '" style="border-left-color:' + color + ';"><div class="speaker-label">' + name + ' <span class="seg-time">' + time + (confs ? ' (' + confs + ')' : '') + '</span></div><div>' + (s.transcript || '(no speech)') + '</div></div>';
    }).join('');
    meetingTranscript.innerHTML = html;
    if (data.summary) {
      meetingSummary.style.display = '';
      summaryText.textContent = data.summary;
    } else {
      meetingSummary.style.display = 'none';
    }
  }
  processMeetingBtn.onclick = processMeeting;

  async function fetchMeetingHistory() {
    meetingHistoryStatus.textContent = 'Loading history...';
    try {
      const data = await hub.fetchJSON('/meeting/history?limit=20', { scope: 'meeting' });
      if (data.error) {
        meetingHistoryStatus.textContent = 'Error: ' + data.error;
        hub.report('meeting', 'warn', '/meeting/history: ' + data.error);
        return;
      }
      if (!data.meetings || data.meetings.length === 0) {
        meetingHistoryList.innerHTML = '<div style="color:#64748b;font-size:13px;padding:8px;">No meetings yet.</div>';
        meetingHistoryStatus.textContent = '';
        hub.ok('meeting');
        return;
      }
      meetingHistoryList.innerHTML = data.meetings.map(m => {
        const date = m.created_at ? new Date(m.created_at).toLocaleDateString() : '?';
        const label = '[' + date + '] ' + m.duration_s + 's, ' + m.num_speakers + ' spk, ' + m.segment_count + ' segs';
        return '<div class="meeting-segment meeting-history-item" data-id="' + String(m.id || '').replace(/"/g, '&quot;') + '" style="cursor:pointer;font-size:12px;position:relative;">'
          + '<div class="speaker-label">' + label + (m.has_summary ? ' &#x1F4DD;' : '') + '</div>'
          + '<div>' + (m.transcript || '(no transcript)') + '</div>'
          + '<span class="del-meeting" data-id="' + m.id + '" style="position:absolute;top:4px;right:6px;cursor:pointer;color:#fb7185;font-size:15px;line-height:1;" title="Delete meeting">&times;</span></div>';
      }).join('');
      meetingHistoryList.querySelectorAll('.meeting-history-item').forEach(el => {
        el.onclick = () => loadMeetingDetail(el.dataset.id);
      });
      meetingHistoryList.querySelectorAll('.del-meeting').forEach(el => {
        el.onclick = async (ev) => {
          ev.stopPropagation();
          if (!confirm('Delete this meeting from Neo4j?')) return;
          try {
            const r = await fetch('/meeting/history/' + encodeURIComponent(el.dataset.id), { method: 'DELETE' });
            if (r.ok) loadMeetingHistory();
            else hub.fail('meeting', 'delete meeting failed with HTTP ' + r.status);
          } catch (e) {
            hub.fail('meeting', 'delete meeting: ' + e.message);
          }
        };
      });
      meetingHistoryStatus.textContent = data.meetings.length + ' meetings';
      hub.ok('meeting');
    } catch (err) {
      // Recorded by the hub; the panel line keeps the inline explanation.
      meetingHistoryStatus.textContent = 'Error loading history: ' + err.message;
    }
  }
  const loadMeetingHistory = () => hub.refreshNow('meeting');
  // Only poll the history endpoint while the meeting panel is on screen.
  hub.register('meeting', async () => { if (panelVisible(meetingMode)) await fetchMeetingHistory(); });

  window.loadMeetingDetail = async function(meetingId) {
    meetingHistoryStatus.textContent = 'Loading meeting...';
    try {
      const data = await hub.fetchJSON('/meeting/history/' + encodeURIComponent(meetingId), { scope: 'meeting' });
      if (data.error) {
        meetingHistoryStatus.textContent = 'Error: ' + data.error;
        hub.report('meeting', 'warn', 'load meeting: ' + data.error);
        return;
      }
      meetingMeta.innerHTML = '<span>' + data.duration_s + 's audio</span><span>' + data.num_speakers + ' speaker(s)</span><span>' + (data.segments || []).length + ' segments</span>';
      meetingTranscript.innerHTML = (data.segments || []).map(s => {
        const name = s.speaker || 'Speaker ?';
        const time = (s.start || 0).toFixed(1) + 's - ' + (s.end || 0).toFixed(1) + 's';
        return '<div class="meeting-segment"><div class="speaker-label">' + name + ' <span class="seg-time">' + time + '</span></div><div>' + (s.transcript || '(no speech)') + '</div></div>';
      }).join('');
      if (data.summary) {
        meetingSummary.style.display = '';
        summaryText.textContent = data.summary;
      } else {
        meetingSummary.style.display = 'none';
      }
      lastMeetingResult = data;
      updateDispatchActions();
      meetingResults.style.display = '';
      meetingHistoryStatus.textContent = 'Loaded meeting from history.';
      switchMode('meeting');
    } catch (err) {
      meetingHistoryStatus.textContent = 'Error: ' + err.message;
    }
  };

  async function fetchSpeakers() {
    try {
      const data = await hub.fetchJSON('/voiceprints/status', { scope: 'speakers' });
      if (data.error) {
        speakerList.innerHTML = '<div style="color:#fb7185;font-size:13px;">Error: ' + data.error + '</div>';
        hub.report('speakers', 'warn', '/voiceprints/status: ' + data.error);
        return;
      }
      if (!data.users || data.users.length === 0) {
        speakerList.innerHTML = '<div style="color:#64748b;font-size:13px;">No enrolled speakers. Record and verify your voice, then Enroll.</div>';
        return;
      }
      speakerList.innerHTML = data.users.map(u => {
        const devs = u.devices && u.devices.length
          ? ' <div style="margin-top:4px;font-size:11px;color:#64748b;">devices: ' + u.devices.map(d =>
              '<span style="display:inline-flex;align-items:center;gap:2px;margin-right:6px;">' + d +
              ' <span class="del-device" data-user="' + u.user_id + '" data-device="' + d + '" style="cursor:pointer;color:#fb7185;font-size:13px;line-height:1;" title="Delete device">&times;</span></span>'
            ).join('') + '</div>'
          : '';
        return '<div class="meeting-segment" style="font-size:13px;"><span class="speaker-label">' + u.user_id + '</span>'
          + ' <span style="color:#94a3b8;">' + u.sample_count + ' samples</span>'
          + ' <span style="color:#64748b;font-size:11px;">threshold: ' + u.threshold + '</span>'
          + devs + '</div>';
      }).join('');
      speakerList.querySelectorAll('.del-device').forEach(el => {
        el.onclick = async () => {
          if (!confirm('Delete device "' + el.dataset.device + '" for ' + el.dataset.user + '?')) return;
          try {
            const r = await fetch('/voiceprints/device/' + encodeURIComponent(el.dataset.user) + '/' + encodeURIComponent(el.dataset.device), { method: 'DELETE' });
            if (r.ok) loadSpeakers();
            else hub.fail('speakers', 'delete device failed with HTTP ' + r.status);
          } catch (e) {
            hub.fail('speakers', 'delete device: ' + e.message);
          }
        };
      });
    } catch (err) {
      // The hub already logged it and flipped the shared state pill.
      speakerList.innerHTML = '<div style="color:#fb7185;font-size:13px;">Error: ' + err.message + '</div>';
    }
  }
  const loadSpeakers = () => hub.refreshNow('speakers');
  hub.register('speakers', fetchSpeakers);

  downloadTranscriptBtn.onclick = () => {
    if (!lastMeetingResult) return;
    const text = 'Meeting Transcript\\n' + '='.repeat(40) + '\\n\\n'
      + 'Duration: ' + (lastMeetingResult.duration_s || '?') + 's\\n'
      + 'Speakers: ' + (lastMeetingResult.num_speakers || '?') + '\\n\\n'
      + (lastMeetingResult.transcript || '') + '\\n\\n'
      + (lastMeetingResult.summary ? 'Summary:\\n' + lastMeetingResult.summary : '');
    const blob = new Blob([text], { type: 'text/plain' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'meeting_' + (lastMeetingResult.meeting_id || Date.now()) + '.txt';
    a.click();
    URL.revokeObjectURL(url);
  };

  refreshSpeakersBtn.onclick = loadSpeakers;

  async function fetchDispatchStatus() {
    assistxPill.textContent = 'assistx: checking...';
    assistxPill.style.borderColor = '#555';
    assistxPill.style.color = '#9aa7b6';
    try {
      // Probes AssistX with a signed event, so only poll it while the dispatch
      // panel is visible.
      const data = await hub.fetchJSON('/dispatch/status', { scope: 'assistx' });
      if (data.assistx_reachable) {
        const probe = data.assistx_webhook_ok ? '' : ' (webhook ' + (data.assistx_webhook_status ?? 'n/a') + ')';
        assistxPill.textContent = 'assistx: connected' + probe + ' (' + data.dispatched_count + ' sent)';
        assistxPill.style.borderColor = '#34d399';
        assistxPill.style.color = '#6ee7b7';
        if (!data.assistx_webhook_ok) hub.report('assistx', 'warn', 'assistx reachable but webhook ' + (data.assistx_webhook_status ?? 'n/a'));
        else hub.ok('assistx');
      } else {
        assistxPill.textContent = 'assistx: unreachable';
        assistxPill.style.borderColor = '#fb7185';
        assistxPill.style.color = '#fda4af';
        hub.report('assistx', 'warn', 'assistx unreachable' + (data.assistx_webhook_error ? ': ' + data.assistx_webhook_error : ''));
      }
      renderExecutionTrace(data.last_dispatch || null);
    } catch (err) {
      // Hub already recorded it; the pill still gets a local explanation.
      assistxPill.textContent = 'assistx: error';
      assistxPill.style.borderColor = '#fb7185';
      assistxPill.style.color = '#fda4af';
    }
  }
  async function refreshDispatchStatus() {
    if (!panelVisible(dispatchMode)) return;
    await fetchDispatchStatus();
  }
  hub.register('assistx', refreshDispatchStatus);

  async function sendDispatch() {
    const payload = {
      event_type: dispatchEventType.value,
      text: dispatchText.value,
      metadata: {},
      auto_dispatch: dispatchAuto.value === 'true',
      target_url: dispatchUrl.value,
      target_token: dispatchToken.value,
    };
    try {
      const meta = JSON.parse(dispatchMeta.value || '{}');
      if (typeof meta === 'object' && !Array.isArray(meta)) payload.metadata = meta;
    } catch (e) {
      // Say so instead of silently dispatching without the metadata.
      hub.report('dispatch', 'warn', 'metadata is not valid JSON; dispatching without it');
    }
    dispatchSendBtn.disabled = true;
    dispatchSendBtn.textContent = 'Sending...';
    try {
      const res = await fetch('/dispatch/to-assistx', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      const entry = document.createElement('div');
      const statusClass = data.sent ? 'sent' : 'failed';
      entry.className = 'dispatch-entry ' + statusClass;
      const time = new Date().toLocaleTimeString();
      entry.innerHTML = '<div><span class="de-type">' + payload.event_type + '</span><span class="de-time">' + time + '</span></div>'
        + '<div class="de-status">' + (data.sent ? '&#10003; Sent' : '&#10007; Failed') + '</div>'
        + (data.error ? '<div class="de-error">' + data.error + '</div>' : '')
        + (payload.text ? '<div style="color:#94a3b8;font-size:11px;">' + payload.text.slice(0, 80) + '</div>' : '');
      dispatchLog.prepend(entry);
      while (dispatchLog.children.length > 50) dispatchLog.removeChild(dispatchLog.lastChild);
      refreshDispatchStatus();
      renderExecutionTrace(data);
    } catch (err) {
      const entry = document.createElement('div');
      entry.className = 'dispatch-entry failed';
      entry.innerHTML = '<div><span class="de-type">' + payload.event_type + '</span><span class="de-time">' + new Date().toLocaleTimeString() + '</span></div>'
        + '<div class="de-error">Network error: ' + err.message + '</div>';
      dispatchLog.prepend(entry);
      hub.fail('dispatch', '/dispatch/to-assistx: ' + err.message);
    } finally {
      dispatchSendBtn.disabled = false;
      dispatchSendBtn.textContent = 'Send to AssistX';
    }
  }
  dispatchSendBtn.onclick = sendDispatch;

  function loadDispatchConfig() {
    try {
      const saved = localStorage.getItem('sophia_dispatch_config');
      if (saved) {
        const cfg = JSON.parse(saved);
        if (cfg.url) dispatchUrl.value = cfg.url;
        if (cfg.token) dispatchToken.value = cfg.token;
        autoDispatchToggle.checked = cfg.auto_dispatch === true;
        updateAutoPill();
      }
    } catch (e) {
      hub.report('dispatch', 'warn', 'stored dispatch config unreadable; using defaults');
    }
  }

  function saveDispatchConfig() {
    const cfg = {
      url: dispatchUrl.value,
      token: dispatchToken.value,
      auto_dispatch: autoDispatchToggle.checked,
    };
    localStorage.setItem('sophia_dispatch_config', JSON.stringify(cfg));
    saveDispatchConfigBtn.textContent = 'Saved!';
    setTimeout(() => { saveDispatchConfigBtn.textContent = 'Save Config'; }, 2000);
  }
  saveDispatchConfigBtn.onclick = saveDispatchConfig;

  function updateAutoPill() {
    if (autoDispatchToggle.checked) {
      autoDispatchPill.style.display = '';
      autoDispatchPill.textContent = 'auto: on';
      autoDispatchPill.style.borderColor = '#34d399';
      autoDispatchPill.style.color = '#6ee7b7';
    } else {
      autoDispatchPill.style.display = 'none';
    }
  }
  autoDispatchToggle.onchange = updateAutoPill;

  function getDispatchConfig() {
    return {
      target_url: dispatchUrl.value,
      target_token: dispatchToken.value,
      auto_dispatch: autoDispatchToggle.checked,
    };
  }

  async function autoDispatch(eventType, text, metadata) {
    const cfg = getDispatchConfig();
    if (!cfg.auto_dispatch) return { sent: false, skipped: 'auto_dispatch_off' };
    const payload = { event_type: eventType, text, metadata, ...cfg };
    try {
      const res = await fetch('/dispatch/to-assistx', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      const entry = document.createElement('div');
      entry.className = 'dispatch-entry ' + (data.sent ? 'sent' : 'failed');
      entry.innerHTML = '<div><span class="de-type">auto: ' + eventType + '</span><span class="de-time">' + new Date().toLocaleTimeString() + '</span></div>'
        + '<div class="de-status">' + (data.sent ? '&#10003; Auto-sent' : '&#10007; Failed') + '</div>'
        + (data.error ? '<div class="de-error">' + data.error + '</div>' : '')
        + (text ? '<div style="color:#94a3b8;font-size:11px;">' + text.slice(0, 80) + '</div>' : '');
      dispatchLog.prepend(entry);
      while (dispatchLog.children.length > 50) dispatchLog.removeChild(dispatchLog.lastChild);
      refreshDispatchStatus();
      renderExecutionTrace(data);
      return data;
    } catch (err) {
      // A swallowed network error here used to look exactly like "auto-dispatch off".
      hub.fail('dispatch', 'auto-dispatch ' + eventType + ': ' + err.message);
      return { sent: false, error: err.message };
    }
  }
  loadDispatchConfig();

  function populateAndSwitchToDispatch(eventType, text, meta) {
    dispatchEventType.value = eventType;
    dispatchText.value = text;
    dispatchMeta.value = JSON.stringify(meta || {}, null, 2);
    switchMode('dispatch');
  }

  dispatchAuthBtn.onclick = () => {
    if (!lastAuthResult || !lastAuthResult.accepted) return;
    populateAndSwitchToDispatch('voice_auth',
      'Voice auth: user=' + lastAuthResult.userId + ' score=' + (lastAuthResult.score * 100).toFixed(0) + '%',
      { score: lastAuthResult.score, accepted: lastAuthResult.accepted, userId: lastAuthResult.userId }
    );
  };

  dispatchMeetingBtn.onclick = () => {
    if (!lastMeetingResult) return;
    const meta = {
      duration_s: lastMeetingResult.duration_s,
      num_speakers: lastMeetingResult.num_speakers,
      meeting_id: lastMeetingResult.meeting_id,
      graph_saved: lastMeetingResult.graph_saved,
    };
    const text = lastMeetingResult.transcript ? lastMeetingResult.transcript.slice(0, 500) : 'Meeting processed: ' + lastMeetingResult.duration_s + 's';
    populateAndSwitchToDispatch('meeting_transcript', text, meta);
  };

  if (!hasLiveMic()) {
    enableFallback(window.isSecureContext
      ? 'Live recording is not available in this browser. Use the upload fallback.'
      : 'Live recording needs HTTPS on iOS Safari. Use the upload fallback, or open the HTTPS endpoint when enabled.');
  }
  switchMode(location.hash.slice(1) || 'agent', { persist: false });
  const savedCount = parseInt(localStorage.getItem('sophia_capture_count') || '0');
  if (savedCount > 0) captureCount.textContent = savedCount + ' capture' + (savedCount !== 1 ? 's' : '') + ' saved';
  updateActionButtons();
  updateDispatchActions();
  // The single refreshTopStatus() loop that drives every top status icon
  // (state, net, model, graph, assistx) plus the debug/event panel. Manual
  // buttons still call hub.refreshNow(scope) for the same refreshers.
  //
  // Trust is settled from the SERVER first (P0.1): /session/status is the
  // verdict and the localStorage mirror is read only when it cannot answer, so
  // nothing is painted from a cache before the server has had its say. The
  // module's own timer afterwards only repaints the countdown.
  const startStatusLoops = () => {
    if (trust) trust.start();   // countdown repaint only; it never fetches
    // the ONE refresh loop, trust included
    hub.start(REFRESH_MS);
  };
  if (trust) trust.refresh().then(startStatusLoops, startStatusLoops);
  else startStatusLoops();
})();
</script>
</body>
</html>
"""


def _enqueue_capture_outbox(capture_id, user_id, transcript, audio_path, content_type, duration_ms, context) -> bool:
    """Queue a failed Neo4j capture write for the reconciliation supervisor to
    replay when the graph is reachable again.

    Returns whether the capture is *durably queued*. That boolean is the only
    thing that separates a queued capture from a lost one: ``graph_pending`` must
    be set from it, never from "we tried to enqueue", or the response would claim
    a retry is coming for a write that exists nowhere.
    """
    outbox = _graph_outbox
    if outbox is None:
        logger.warning("no graph outbox available; capture %s is local-only", capture_id)
        return False
    try:
        outbox.enqueue(
            kind="capture",
            idempotency_key=f"server:{capture_id}",
            payload={
                "user_id": user_id,
                "capture_id": capture_id,
                "transcript": transcript,
                "audio_path": audio_path,
                "content_type": content_type,
                "duration_ms": duration_ms,
                "metadata": {"session_id": (context or {}).get("session_id")},
                "context": context or {},
            },
        )
    except Exception as exc:
        logger.warning("failed to enqueue capture to graph outbox: %s", exc)
        return False
    return True


def _require_owner_override(config: AppConfig, user_id: str, admin_key: str | None) -> None:
    if user_id != config.auth.owner_user_id:
        raise HTTPException(status_code=403, detail="Owner override can only enroll the configured owner user.")
    if not config.auth.owner_override_enabled:
        raise HTTPException(status_code=403, detail="Owner override enrollment is disabled on this deployment.")
    expected = config.auth.owner_override_token
    if not expected:
        raise HTTPException(status_code=503, detail="Admin enrollment key is not configured on this deployment.")
    if not admin_key or not hmac.compare_digest(str(admin_key), str(expected)):
        raise HTTPException(status_code=403, detail="Invalid admin enrollment key.")


def _tmp_dir(config: AppConfig) -> Path:
    tmp_dir = Path(config.paths.artifacts_dir) / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir


def _capture_root(config: AppConfig) -> Path:
    return Path(config.paths.capture_dir or (Path(config.paths.artifacts_dir) / "captures"))


def _trusted_session_ttl_ms(config: AppConfig) -> int:
    minutes = max(0.0, float(getattr(config.auth, "trusted_session_ttl_minutes", 10.0)))
    return int(minutes * 60 * 1000)


def _trusted_sessions_enabled(config: AppConfig) -> bool:
    return bool(getattr(config.auth, "trusted_session_enabled", True))


async def _request_payload(request: Request) -> dict[str, Any]:
    """Read a small control request from JSON, form or query, in that order.

    ``/session/clear`` is called from a form, a JSON fetch and curl, and none of
    those callers should have to care which one the server prefers.
    """
    try:
        body = await request.json()
        if isinstance(body, dict) and body:
            return {str(k): v for k, v in body.items()}
    except Exception:
        pass
    try:
        form = await request.form()
        if form:
            return {str(k): v for k, v in form.items()}
    except Exception:
        pass
    return {str(k): v for k, v in request.query_params.items()}


def _record_trusted_session(
    store: TrustedSessionStore,
    payload: dict[str, Any],
    *,
    user_id: str,
    session_id: str,
    device_id: str = "",
    device_fingerprint: str = "",
    enabled: bool = True,
) -> dict[str, Any]:
    """Fold one ``/auth/verify`` result into the trusted-session store (P0.1).

    Accepted -> upsert, which keeps ``created_at_ms`` and pushes ``expires_at_ms``
    out, so an explicit re-verify *refreshes* trust instead of adding a row.
    Rejected -> the row for that identity is deleted: a failed verification must
    not leave the server still trusting the device the user just failed to
    authenticate with.

    ``device_id`` prefers the client-supplied identifier (that is what the
    browser will query ``/session/status`` with) and falls back to the matched
    voiceprint's device.
    """
    uid = (user_id or "").strip() or "default"
    sid = (session_id or "").strip() or "mobile"
    dev = (device_id or "").strip() or str(payload.get("device_id") or "").strip()
    fingerprint = (device_fingerprint or "").strip()
    accepted = bool(payload.get("accepted"))
    try:
        if not enabled:
            return {"trusted": False, "action": "disabled", "user_id": uid, "session_id": sid, "device_id": dev}
        if accepted:
            session, action = store.upsert_with_status(
                user_id=uid,
                session_id=sid,
                device_id=dev,
                device_fingerprint=fingerprint,
                score=float(payload.get("score") or 0.0),
                accepted=True,
                match_source=str(payload.get("match_source") or ""),
                voiceprint_version_id=str(payload.get("voiceprint_version_id") or ""),
            )
            return {
                "trusted": True,
                "action": action,
                "session_key": session.session_key,
                "expires_at_ms": session.expires_at_ms,
                "expires_in_ms": session.remaining_ms(),
                "ttl_ms": store.ttl_ms,
                "device_id": session.device_id,
                "user_id": session.user_id,
                "session_id": session.session_id,
            }
        cleared = store.clear(
            user_id=uid,
            session_id=sid,
            device_id=dev,
            device_fingerprint=fingerprint,
        )
        return {
            "trusted": False,
            "action": "cleared" if cleared else "unchanged",
            "expires_at_ms": 0,
            "expires_in_ms": 0,
            "ttl_ms": store.ttl_ms,
            "device_id": dev,
            "user_id": uid,
            "session_id": sid,
        }
    except Exception as exc:
        # Trusted sessions are an optimisation over the verify result, never a
        # precondition for it: a broken store must not fail an accepted verify.
        logger.warning("could not record trusted session for %s/%s: %s", uid, sid, exc)
        return {"trusted": False, "action": "error", "error": f"{type(exc).__name__}: {exc}"}


async def _save_upload_for_audio_processing(
    config: AppConfig,
    upload: UploadFile,
    prefix: str,
    policy: UploadPolicy,
    *,
    default_suffix: str = ".webm",
) -> Path:
    """Stream one upload into the artifacts tmp dir under ``policy``.

    Applies the shared guardrails (extension, content type, byte cap) before
    anything downstream touches the bytes; the payload is written in chunks so
    a large upload never sits fully in memory.
    """
    dest_dir = _tmp_dir(config)
    suffix = upload_dest_path(dest_dir, f"{prefix}_{uuid.uuid4().hex}", upload, default_suffix=default_suffix)
    await stream_upload_to_path(upload, suffix, policy, default_suffix=default_suffix)
    return suffix


def _ensure_wav_for_processing(config: AppConfig, path: Path) -> Path:
    """Return a 16 kHz wav for ``path``, converting only when allowed.

    A wav is used as-is. Any other container needs ffmpeg, so it is refused up
    front with an actionable error when ``runtime.audio_conversion_enabled`` is
    false — the same gate ``/readyz`` reports, instead of a raw "ffmpeg is not
    installed" surfacing from a subprocess.
    """
    if path.suffix.lower() == ".wav":
        return path
    _require_audio_conversion(config)
    # Derive the wav name from the full stem: a ".16k" style intermediate must
    # not collide with its own source file when ffmpeg rewrites it.
    wav_path = path.with_name(f"{path.stem}_16k.wav")
    return convert_audio_to_wav(path, wav_path)


def audio_conversion_enabled(config: AppConfig) -> bool:
    return bool(getattr(config.runtime, "audio_conversion_enabled", True))


# One actionable sentence for every "we will not run ffmpeg" answer: what is
# wrong, and the two ways out of it.
AUDIO_CONVERSION_DISABLED_DETAIL = (
    "audio conversion is disabled on this server (SOPHIA_AUDIO_CONVERSION_ENABLED=false), "
    "so only .wav uploads can be processed; upload wav audio, or enable conversion "
    "and install ffmpeg in the image"
)


def _require_audio_conversion(config: AppConfig) -> None:
    """503 when a request needs ffmpeg that this deployment does not run.

    503 (not 422) because nothing about the upload is wrong — the server cannot
    decode it in this configuration, and ``/readyz`` says the same thing.
    """
    if audio_conversion_enabled(config):
        return
    raise HTTPException(status_code=503, detail=AUDIO_CONVERSION_DISABLED_DETAIL)


def _cleanup_paths(*paths: Path) -> None:
    for path in paths:
        try:
            if path.exists():
                path.unlink(missing_ok=True)
        except Exception:
            pass


class MeetingTaskManager:
    """Thin facade over the durable SQLite-backed MeetingTaskStore.

    Kept for backward compatibility with call sites that used the old
    in-memory dict API (create/update/get). State now survives restart via the
    SQLite store (LLD §3.1 W-10) and is bounded by a TTL plus a max retained
    count so completed meetings cannot pile up forever.
    """

    def __init__(
        self,
        store: MeetingTaskStore | None = None,
        *,
        ttl_ms: int = DEFAULT_MEETING_TASK_TTL_MS,
        max_retained: int = DEFAULT_MEETING_TASK_MAX_RETAINED,
    ):
        if store is None:
            # Fallback path used only when no shared DB is wired in (e.g. some
            # unit tests). Uses a throwaway per-process SQLite file so parallel
            # tests never observe each other's tasks.
            import tempfile

            from ..util.db import Database

            fallback = Path(tempfile.gettempdir()) / f"sophia_meeting_tasks_{os.getpid()}_{uuid.uuid4().hex}.sqlite"
            db = Database(fallback)
            store = MeetingTaskStore(db, ttl_ms=ttl_ms, max_retained=max_retained)
        self._store = store

    def create(self, task_id: str, *, input_path: str | Path | None = None) -> None:
        self._store.create(task_id, input_path=input_path)

    def update(self, task_id: str, status: str, step: str, pct: int, result: Any = None, error: str | None = None) -> None:
        self._store.update(task_id, status, step, pct, result=result, error=error)

    def get(self, task_id: str) -> dict[str, Any] | None:
        return self._store.get(task_id)

    def request_cancel(self, task_id: str) -> tuple[dict[str, Any] | None, bool]:
        return self._store.request_cancel(task_id)

    def is_cancel_requested(self, task_id: str) -> bool:
        return self._store.is_cancel_requested(task_id)

    def settle_cancelled(self, task_id: str, *, pct: int | None = None) -> dict[str, Any] | None:
        return self._store.settle_cancelled(task_id, pct=pct)

    def recover(self) -> dict[str, Any]:
        return self._store.recover()

    def prune(self) -> dict[str, int]:
        return self._store.prune()

    def summary(self) -> dict[str, Any]:
        return self._store.summary()


class MeetingQueueFull(RuntimeError):
    """No admission slot left: the caller must shed the request, not queue it.

    Carries the depth snapshot taken at rejection time so the route can answer
    429 without recomputing (and so the numbers in the body are the numbers that
    caused the rejection).
    """

    def __init__(self, snapshot: dict[str, Any]) -> None:
        super().__init__(MEETING_QUEUE_FULL_DETAIL.format(**snapshot))
        self.snapshot = dict(snapshot)
        self.retry_after_seconds = int(snapshot["retry_after_seconds"])


@dataclass(frozen=True)
class _QueuedMeeting:
    """An admitted meeting job that has not been given a worker slot yet."""

    task_id: str
    factory: Callable[[], Coroutine[Any, Any, None]]
    loop: asyncio.AbstractEventLoop
    loop_thread: int


@dataclass
class MeetingJobQueue:
    """Bounded admission control for meeting processing (reliability plan P1.2).

    Meeting processing is the only expensive job in the box — diarization plus
    per-segment whisper, all CPU, no GPU — and ``/meeting/process`` used to fire
    an ``asyncio.create_task`` per request. A burst of uploads therefore meant an
    unbounded number of jobs each holding a full decoded clip in RAM, which on a
    CPU-only 2-thread container ends in the OOM killer rather than in a slower
    meeting.

    The contract is admission control, not a scheduler:

    * at most ``max_concurrency`` meetings run at once;
    * at most ``max_queue`` more may wait (they hold only their staged upload);
    * anything past that is rejected — the route turns that into 429 with
      ``Retry-After`` and deletes the staged bytes. Work is never silently queued.

    Counting is deliberately synchronous and guarded by a ``threading.Lock`` so the
    bound holds across event loops and threads (a test portal, a uvicorn worker
    that drives its own loop, a caller admitting from a background thread). Task
    *creation* still happens on the submitting loop, which is why each entry
    remembers the loop it was submitted from.

    Slots cannot leak: :meth:`submit` wraps the job so the slot is returned from a
    ``finally``, which covers success, a pipeline error, a cancellation, and a
    worker crash that takes the whole process with it (in which case the next
    process starts with an empty counter and the existing restart recovery settles
    the abandoned record — see :meth:`MeetingTaskStore.recover`).
    """

    max_concurrency: int = DEFAULT_MEETING_MAX_CONCURRENCY
    max_queue: int = DEFAULT_MEETING_MAX_QUEUE
    retry_after_seconds: int = DEFAULT_MEETING_QUEUE_RETRY_AFTER_SECONDS
    durable_active: Callable[[], int] | None = None
    on_job_failure: Callable[[str, BaseException], None] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _inflight: set[str] = field(default_factory=set, repr=False)
    _pending: deque[_QueuedMeeting] = field(default_factory=deque, repr=False)
    _workers: dict[str, asyncio.Task[None]] = field(default_factory=dict, repr=False)
    _started: int = 0
    _rejected: int = 0

    def __post_init__(self) -> None:
        # Clamped rather than validated: a typo'd env var must not stop the voice
        # agent from booting, and "one at a time, nobody waiting" is a safe floor.
        self.max_concurrency = max(1, int(self.max_concurrency))
        self.max_queue = max(0, int(self.max_queue))
        self.retry_after_seconds = max(1, int(round(float(self.retry_after_seconds))))

    @property
    def capacity(self) -> int:
        """Total meetings this process will accept before shedding load."""
        return self.max_concurrency + self.max_queue

    # -- admission ---------------------------------------------------------

    def durable_active_count(self) -> int:
        """Meetings another process considers active, from the shared store.

        Best-effort by design: it is a cross-process guard, not the primary
        bound (the in-process counters are). A probe failure falls open so a
        database hiccup cannot wedge meeting uploads.
        """
        probe = self.durable_active
        if probe is None:
            return 0
        try:
            return max(0, int(probe()))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("meeting queue depth probe failed; admitting locally: %s", exc)
            return 0

    def _accepting_locked(self) -> bool:
        if len(self._inflight) + len(self._pending) >= self.capacity:
            return False
        # Sibling worker processes share the task table, so this also caps the
        # fleet-wide total. It is racy by one admission per process, which is why
        # multi-worker deployments should divide the budget (see docs).
        return self.durable_active_count() < self.capacity

    def saturated(self) -> bool:
        """Whether the next submission would be shed. Cheap enough for the
        pre-upload check that keeps a rejected request from being staged at all."""
        with self._lock:
            return not self._accepting_locked()

    def record_shed(self) -> None:
        """Count a request refused by the pre-upload check.

        Separate from :meth:`submit` because that check runs before any bytes are
        staged; without this, ``rejected`` would only ever count uploads that had
        already been written to disk.
        """
        with self._lock:
            self._rejected += 1

    def submit(
        self, task_id: str, factory: Callable[[], Coroutine[Any, Any, None]]
    ) -> str:
        """Admit ``task_id`` and run its job now, or queue it for a free slot.

        Returns ``"running"`` when a worker slot was free, ``"queued"`` when the
        job waits for one. Raises :class:`MeetingQueueFull` when neither is
        possible; the caller owns the staged upload in that case and must delete
        it rather than leaving a task nobody will run.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:  # pragma: no cover - submit is always awaited on a loop
            raise MeetingQueueFull(self.snapshot()) from exc
        entry = _QueuedMeeting(task_id, factory, loop, threading.get_ident())
        with self._lock:
            duplicate = task_id in self._inflight or any(
                pending.task_id == task_id for pending in self._pending
            )
            if duplicate or not self._accepting_locked():
                self._rejected += 1
                raise MeetingQueueFull(self._snapshot_locked())
            if len(self._inflight) < self.max_concurrency:
                # A running job holds the slot; the waiting room does not.
                self._inflight.add(task_id)
                self._started += 1
                started = True
            else:
                self._pending.append(entry)
                started = False
        if started:
            self._spawn(entry)
        return "running" if started else "queued"

    # -- release -----------------------------------------------------------

    def release(self, task_id: str) -> None:
        """Return a slot and start the next queued job, oldest first.

        Idempotent, so a cancelled job whose ``finally`` runs after an explicit
        release cannot free somebody else's slot.
        """
        promote: _QueuedMeeting | None = None
        with self._lock:
            self._inflight.discard(task_id)
            self._workers.pop(task_id, None)
            if self._pending and len(self._inflight) < self.max_concurrency:
                promote = self._pending.popleft()
                self._inflight.add(promote.task_id)
                self._started += 1
        if promote is not None:
            self._spawn(promote)

    def _spawn(self, entry: _QueuedMeeting) -> None:
        loop = entry.loop
        if loop.is_closed():
            logger.warning(
                "meeting %s dropped: its event loop is closed; startup recovery will "
                "reconcile the record",
                entry.task_id,
            )
            self.release(entry.task_id)
            return
        try:
            if threading.get_ident() == entry.loop_thread:
                self._launch(entry)
            else:
                # Released from another thread (an off-loop caller, a test): hand
                # the task creation to the loop that owns the job.
                loop.call_soon_threadsafe(self._launch, entry)
        except RuntimeError as exc:  # pragma: no cover - loop stopped between checks
            logger.warning("could not start meeting %s: %s", entry.task_id, exc)
            self.release(entry.task_id)

    # -- cancellation -------------------------------------------------------

    def cancel(self, task_id: str) -> str:
        """Act on a user-facing cancel request for one task.

        Returns one of:

        * ``"queued"`` — the task was still in the waiting room and has now been
          dropped. It held no worker slot, so this frees *queue* depth only; the
          caller settles the record and deletes the staged upload.
        * ``"running"`` — a worker owns it. The durable cancel flag is what stops
          the pipeline, at its next checkpoint; the slot comes back from the job's
          own ``finally`` as usual. Deliberately *not* an ``asyncio.Task.cancel()``:
          that would unwind the coroutine mid-``await asyncio.to_thread(...)`` while
          the worker thread kept running, so a half-finished stage could still write
          to Neo4j (or to the staged file this process is about to delete) behind a
          record that already claims the meeting was cancelled.
        * ``"foreign"`` — this process owns nothing for that id. Nothing is
          released and nothing is deleted here: another worker process (or a
          previous one) is responsible, and it will honour the durable flag at its
          next checkpoint. ``release`` is deliberately not called — it would free
          whatever slot is currently running instead of the cancelled one.

        Idempotent and safe under concurrency: cancelling twice reports the same
        outcome and never releases a slot twice.
        """
        with self._lock:
            for index, pending in enumerate(self._pending):
                if pending.task_id == task_id:
                    del self._pending[index]
                    return "queued"
            if task_id in self._inflight:
                return "running"
            return "foreign"

    def _launch(self, entry: _QueuedMeeting) -> None:
        with self._lock:
            if entry.task_id in self._workers:
                return
            self._workers[entry.task_id] = entry.loop.create_task(self._run(entry))

    async def _run(self, entry: _QueuedMeeting) -> None:
        try:
            await entry.factory()
        except asyncio.CancelledError:
            # The slot is still freed below. The record stays non-terminal, which
            # is correct: startup recovery reconciles it to `interrupted` and
            # deletes the staged upload rather than pretending it finished.
            raise
        except Exception as exc:
            logger.exception("meeting task %s crashed", entry.task_id)
            if self.on_job_failure is not None:
                try:
                    self.on_job_failure(entry.task_id, exc)
                except Exception:  # pragma: no cover - defensive
                    logger.exception("could not record failure for meeting %s", entry.task_id)
        finally:
            self.release(entry.task_id)

    async def aclose(self, *, timeout: float = 5.0) -> dict[str, int]:
        """Cancel running jobs and drop queued ones at shutdown.

        A cancelled job frees its slot; a job that never started never took one.
        Neither is reported as finished: their records stay non-terminal and the
        next process's recovery marks them `interrupted`.
        """
        with self._lock:
            workers = list(self._workers.values())
            dropped = [pending.task_id for pending in self._pending]
            self._pending.clear()
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.wait(workers, timeout=timeout)
        return {"cancelled": len(workers), "dropped": len(dropped)}

    # -- observability -----------------------------------------------------

    def _snapshot_locked(self) -> dict[str, Any]:
        in_flight = len(self._inflight)
        queued = len(self._pending)
        accepting = self._accepting_locked()
        return {
            "max_concurrency": self.max_concurrency,
            "max_queue": self.max_queue,
            "capacity": self.capacity,
            "in_flight": in_flight,
            "queued": queued,
            "durable_active": self.durable_active_count(),
            "accepting": accepting,
            "saturated": not accepting,
            "retry_after_seconds": self.retry_after_seconds,
            "started": self._started,
            "rejected": self._rejected,
        }

    def snapshot(self) -> dict[str, Any]:
        """Current depth plus the configured limits, for `/status`, `/readyz`,
        `/meeting/tasks`, and the body of a 429."""
        with self._lock:
            return self._snapshot_locked()


def _meeting_queue_full_response(snapshot: dict[str, Any]) -> JSONResponse:
    """429 for a saturated queue: shed the request, do not pretend to queue it.

    Same envelope as the rate limiter's rejection so clients have one shape to
    handle, with `Retry-After` telling them when a slot might be free again.
    """
    retry_after = int(snapshot["retry_after_seconds"])
    return JSONResponse(
        status_code=429,
        content={
            "ok": False,
            "error": MEETING_QUEUE_FULL_ERROR,
            "detail": MEETING_QUEUE_FULL_DETAIL.format(**snapshot),
            "retry_after_seconds": retry_after,
            "in_flight": int(snapshot["in_flight"]),
            "max_concurrency": int(snapshot["max_concurrency"]),
            "queued": int(snapshot["queued"]),
            "max_queue": int(snapshot["max_queue"]),
        },
        headers={
            "Retry-After": str(retry_after),
            "X-Meeting-Queue-In-Flight": str(snapshot["in_flight"]),
            "X-Meeting-Queue-Queued": str(snapshot["queued"]),
        },
    )


def _meeting_queue_readiness_check(queue: MeetingJobQueue) -> dict[str, Any]:
    """Informational readiness entry for the bounded meeting queue.

    Always ``ok``: ``/readyz`` gates the container healthcheck, and a process that
    is correctly refusing extra meetings is healthy — the 429 at the route is the
    honest signal. Saturation is reported as depth plus a reason, never as a gate.
    """
    snapshot = queue.snapshot()
    return {
        "ok": True,
        "blocking": False,
        "informational": True,
        "max_concurrency": snapshot["max_concurrency"],
        "max_queue": snapshot["max_queue"],
        "in_flight": snapshot["in_flight"],
        "queued": snapshot["queued"],
        "accepting": snapshot["accepting"],
        "reason": None
        if snapshot["accepting"]
        else "meeting queue is full; /meeting/process answers 429 until a slot frees",
        "note": "backpressure only: a saturated queue never makes the process unready",
    }


def _publish_meeting_cancelled(bus: EventBus, task_id: str, record: dict[str, Any] | None) -> None:
    """Terminal ``meeting_progress`` frame for a cancelled meeting.

    Published on the bus so a ``/meeting/ws/{task_id}`` subscriber settles the same
    way it would for a failure, and so a client that attaches *after* the cancel
    still finds the record (the websocket then synthesises the frame from it).
    """
    bus.publish(
        "meeting_progress",
        {
            "task_id": task_id,
            "step": MEETING_CANCELLED_STEP,
            "status": "interrupted",
            "pct": int((record or {}).get("progress_pct") or 0),
            "cancelled": True,
            "error": MEETING_CANCELLED_ERROR,
        },
    )


def _meeting_cancel_response(
    status_code: int,
    task_id: str,
    *,
    ok: bool,
    detail: str,
    error: str | None = None,
    cancelled: bool = False,
    settled: bool = False,
    record: dict[str, Any] | None = None,
) -> JSONResponse:
    """Body for every ``/meeting/cancel`` answer.

    The settled record rides along so a client that asked to cancel learns the
    outcome from the same response instead of immediately polling again — which
    matters for the 409 case, where the current status is the whole answer.
    """
    body: dict[str, Any] = {
        "ok": ok,
        "task_id": task_id,
        "cancelled": cancelled,
        "settled": settled,
        "detail": detail,
    }
    if error is not None:
        body["error"] = error
    elif ok:
        body["error"] = MEETING_CANCEL_ACKNOWLEDGED
    if record is not None:
        body["task"] = record
        body["status"] = record.get("status")
        body["step"] = record.get("step")
    return JSONResponse(status_code=status_code, content=body)


def _meeting_speaker_label(seg: dict) -> str:
    name = seg.get("name")
    if name:
        return str(name)
    spk = int(seg.get("speaker", -1))
    return f"Speaker {spk + 1}" if spk >= 0 else "?"


def _meeting_speakers_event(task_id: str, segments: list[dict]) -> dict[str, Any]:
    """Payload for the ``meeting_speakers`` event: labels known pre-transcription."""
    labels = [
        {
            "speaker": int(s.get("speaker", -1)),
            "speaker_label": _meeting_speaker_label(s),
            "start": s.get("start"),
            "end": s.get("end"),
            "cluster_confidence": s.get("cluster_confidence"),
        }
        for s in segments
    ]
    return {
        "task_id": task_id,
        "total": len(labels),
        "num_speakers": len({s["speaker"] for s in labels if s["speaker"] >= 0}),
        "segments": labels,
    }


def _meeting_segment_event(
    task_id: str,
    seg: dict,
    index: int,
    total: int,
    label: str,
    text: str,
    pct: int,
    *,
    status: str,
) -> dict[str, Any]:
    """Payload for the per-segment ``meeting_segment`` stream event."""
    return {
        "task_id": task_id,
        "index": index,
        "total": total,
        "start": seg.get("start"),
        "end": seg.get("end"),
        "speaker": int(seg.get("speaker", -1)),
        "speaker_label": label,
        "cluster_confidence": seg.get("cluster_confidence"),
        "transcript": text,
        "status": status,
        "pct": pct,
    }


def _convert_audio_to_wav(in_path: Path, wav_path: Path) -> None:
    """Decode an arbitrary uploaded container into 16 kHz mono PCM16 WAV.

    Module-level (rather than inlined) so tests can stub the ffmpeg subprocess
    without shelling out. Raises ``AudioConversionError`` with sanitized stderr
    on failure, which the caller records in the task payload and the log.
    """
    convert_audio_to_wav(in_path, wav_path)


class MeetingCancelled(Exception):
    """Raised at a pipeline checkpoint when the task was cancel-requested.

    Internal control flow for ``POST /meeting/cancel``: the pipeline is *not*
    interrupted mid-``asyncio.to_thread`` (a Python thread cannot be), so the
    cancel takes effect here — before the next slow step — and the caller
    settles the record through the same terminal conventions as restart
    recovery.
    """


def _meeting_checkpoint(meeting_tasks: MeetingTaskManager, task_id: str) -> None:
    """Stop a meeting here if it has been asked to stop.

    Reads the durable flag rather than an in-process one so a cancel reaches a
    worker running in a *sibling* process (multi-worker deployments share the
    task table). Best-effort: a store read failure must not kill a meeting that
    is otherwise fine, so it falls through to the next stage.
    """
    try:
        requested = meeting_tasks.is_cancel_requested(task_id)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("meeting %s cancel checkpoint failed to read state: %s", task_id, exc)
        return
    if requested:
        raise MeetingCancelled(MEETING_CANCELLED_ERROR)


async def _process_meeting_background(
    config: AppConfig,
    bus: EventBus,
    meeting_tasks: MeetingTaskManager,
    manager: SessionManager,
    intent_provider: Any | None,
    task_id: str,
    input_path: Path,
    summarize: bool,
    max_speakers: int | None,
) -> None:
    """Process one meeting upload, publishing progress + segment events.

    The upload is consumed from ``input_path``, which the request handler has
    already streamed to disk under the shared upload policy — nothing large is
    held in memory, and the staged file is removed on every exit path.

    Every slow step (ffmpeg, diarization, per-segment transcription,
    summarization, Neo4j write) runs in a worker thread via ``asyncio.to_thread``
    so the event loop stays free: that is what makes the WebSocket subscribers
    registered on ``bus`` (see ``/meeting/ws/{task_id}``) receive progress while
    the task is still running instead of all at once when it finishes. Event
    publishing itself always happens on the loop thread.

    Cancellation (``POST /meeting/cancel``) is cooperative: :func:`_meeting_checkpoint`
    raises :class:`MeetingCancelled` before every slow step, and the flag it reads is
    durable, so the request works against a worker in *another* process too. The
    honest boundary is the same one the queue documents — a thread already inside
    ``asyncio.to_thread`` is not interrupted, it finishes its stage and the
    cancellation takes effect at the checkpoint after it. A stage that has already
    written to the graph is not rolled back.
    """
    in_path = Path(input_path)
    wav_path = in_path.with_name(f"{in_path.stem}_16k.wav")
    try:
        _meeting_checkpoint(meeting_tasks, task_id)
        if not in_path.exists():
            raise RuntimeError(f"staged upload for task {task_id} is missing ({in_path.name})")
        meeting_tasks.update(task_id, "processing", "converting audio", 5)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "converting", "pct": 5})
        _meeting_checkpoint(meeting_tasks, task_id)
        if audio_conversion_enabled(config):
            try:
                await asyncio.to_thread(_convert_audio_to_wav, in_path, wav_path)
            except AudioConversionError as exc:
                logger.warning("meeting %s ffmpeg conversion failed: %s", task_id, exc.stderr or exc)
                raise
            decode_path = wav_path
        else:
            # Conversion is off: wav uploads are decoded in process rather than
            # shelling out to ffmpeg, and anything else is refused by name. The
            # route already rejected those with a 503; this is the guard for a
            # task queued before the setting changed.
            if in_path.suffix.lower() != ".wav":
                raise AudioConversionError(AUDIO_CONVERSION_DISABLED_DETAIL)
            decode_path = in_path
        _meeting_checkpoint(meeting_tasks, task_id)
        samples, sr = await asyncio.to_thread(read_wav, decode_path)
        duration_s = enforce_audio_duration(MEETING_AUDIO_POLICY, samples, sr, status_code=422)

        _meeting_checkpoint(meeting_tasks, task_id)
        meeting_tasks.update(task_id, "processing", "diarizing speakers", 20)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "diarizing", "pct": 20})
        segments = await asyncio.to_thread(diarize, samples, sr, max_speakers=max_speakers)
        # Speaker labels are known as soon as clustering finishes; publish them
        # before transcription so live clients can render the speaker timeline.
        bus.publish("meeting_speakers", _meeting_speakers_event(task_id, segments))

        _meeting_checkpoint(meeting_tasks, task_id)
        meeting_tasks.update(task_id, "processing", "identifying speakers", 35)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "identifying", "pct": 35})
        registry = VoiceprintRegistry(Path(config.paths.artifacts_dir) / "results.sqlite")
        enrolled = {}
        for uid in ["scott", "default"]:
            rec = registry.get(uid)
            if rec:
                enrolled[uid] = rec
        if enrolled:
            embedder = SpeakerEmbedder()
            segments = await asyncio.to_thread(
                identify_speakers, segments, enrolled, embedder, sr, samples
            )
            bus.publish("meeting_speakers", _meeting_speakers_event(task_id, segments))

        n_segs = len(segments)
        full_transcript_parts = []
        for idx, seg in enumerate(segments):
            # Per-segment: this is the checkpoint that makes cancelling a long
            # meeting actually useful. The granularity is one segment of whisper,
            # which is the smallest unit the pipeline publishes anyway.
            _meeting_checkpoint(meeting_tasks, task_id)
            start_samp = int(seg["start"] * sr)
            end_samp = int(seg["end"] * sr)
            chunk = samples[start_samp:end_samp]
            label = _meeting_speaker_label(seg)
            pct = 40 + int(50 * (idx / n_segs)) if n_segs else 40
            if len(chunk) < int(sr * 0.3):
                seg["transcript"] = ""
                bus.publish("meeting_segment", _meeting_segment_event(
                    task_id, seg, idx, n_segs, label, "", pct, status="skipped",
                ))
                continue
            meeting_tasks.update(task_id, "processing", f"transcribing segment {idx+1}/{n_segs}", pct)
            bus.publish("meeting_progress", {"task_id": task_id, "step": "transcribing", "pct": pct, "segment": idx + 1, "total": n_segs})
            text = await asyncio.to_thread(refine_transcript, chunk, sr, config.stt)
            seg["transcript"] = text
            full_transcript_parts.append(f"[{label}]: {text}")
            bus.publish("meeting_segment", _meeting_segment_event(
                task_id, seg, idx, n_segs, label, text, pct, status="done",
            ))

        summary = None
        if summarize and full_transcript_parts:
            _meeting_checkpoint(meeting_tasks, task_id)
            meeting_tasks.update(task_id, "processing", "summarizing", 92)
            bus.publish("meeting_progress", {"task_id": task_id, "step": "summarizing", "pct": 92})
            meeting_text = "\n".join(full_transcript_parts)
            prompt = (
                "Summarize this meeting transcript. Extract:\n"
                "- Key decisions made\n"
                "- Action items with owner if mentioned\n"
                "- Main discussion topics\n\n"
                f"Transcript:\n{meeting_text}"
            )
            try:
                if intent_provider:
                    summary = (await asyncio.to_thread(
                        lambda: intent_provider.complete(prompt).content.strip(),
                    ))
                else:
                    summary = await asyncio.to_thread(manager.pipeline.ralph.run, prompt)
            except Exception:
                summary = None

        meeting_id = uuid.uuid4().hex
        full_transcript = "\n".join(full_transcript_parts)
        graph_saved = False
        graph_pending = False
        graph_error = None
        if config.neo4j.password:
            _meeting_checkpoint(meeting_tasks, task_id)
            meeting_tasks.update(task_id, "processing", "saving to graph", 95)
            bus.publish("meeting_progress", {"task_id": task_id, "step": "saving", "pct": 95})
            try:
                from ..auth.neo4j_ingest import save_meeting_to_neo4j
                await asyncio.to_thread(
                    save_meeting_to_neo4j,
                    config.neo4j.uri,
                    config.neo4j.user,
                    config.neo4j.password,
                    meeting_id=meeting_id,
                    transcript=full_transcript,
                    segments=segments,
                    duration_s=duration_s,
                    num_speakers=len(set(s["speaker"] for s in segments if s["speaker"] >= 0)),
                    summary=summary,
                    database=config.neo4j.database,
                )
                graph_saved = True
            except Exception as exc:
                graph_error = f"{type(exc).__name__}: {exc}"
                # W-11: survive a Neo4j outage — enqueue the completed meeting to
                # the graph outbox so a replay worker can finish the write.
                try:
                    _graph_outbox.enqueue(
                        kind="meeting",
                        idempotency_key=f"meeting:{meeting_id}",
                        payload={
                            "meeting_id": meeting_id,
                            "transcript": full_transcript,
                            "segments": segments,
                            "duration_s": duration_s,
                            "num_speakers": len(set(s["speaker"] for s in segments if s["speaker"] >= 0)),
                            "summary": summary,
                        },
                        error=graph_error,
                    )
                    graph_pending = True
                    graph_error = f"{graph_error} (queued to graph outbox)"
                except Exception as oe:  # pragma: no cover - defensive
                    logger.error("failed to enqueue meeting to graph outbox: %s", oe)

        num_speakers = len(set(s["speaker"] for s in segments if s["speaker"] >= 0))
        result = {
            "ok": True,
            "meeting_id": meeting_id,
            "duration_s": round(duration_s, 1),
            "num_speakers": num_speakers,
            "segments": segments,
            "transcript": full_transcript,
            "summary": summary,
            "graph_saved": graph_saved,
            "graph_pending": graph_pending,
            "graph_error": graph_error,
        }
        meeting_tasks.update(task_id, "completed", "done", 100, result=result)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "done", "pct": 100})
    except MeetingCancelled:
        # Cooperative cancellation at a checkpoint. Settled through the store so the
        # record, the staged file and the terminal event all say the same thing, and
        # so the stage that was in flight when the cancel arrived is reported as the
        # point it stopped at rather than as progress that never happened.
        record = meeting_tasks.settle_cancelled(task_id)
        bus.publish(
            "meeting_progress",
            {
                "task_id": task_id,
                "step": MEETING_CANCELLED_STEP,
                "status": "interrupted",
                "pct": int((record or {}).get("progress_pct") or 0),
                "cancelled": True,
                "error": MEETING_CANCELLED_ERROR,
            },
        )
    except HTTPException as exc:
        # A user-correctable rejection (too short, too long) that only becomes
        # visible after ffmpeg has decoded the file. Surfaced verbatim so the UI
        # can tell "your clip is unusable" apart from "the pipeline broke".
        error_msg = str(exc.detail)
        meeting_tasks.update(task_id, "error", "failed", 0, error=error_msg)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "error", "error": error_msg})
    except AudioConversionError as exc:
        error_msg = f"{exc}"
        if exc.stderr:
            error_msg = f"{error_msg}: {exc.stderr}"
        logger.warning("meeting %s decode failed: %s", task_id, exc.stderr or exc)
        meeting_tasks.update(task_id, "error", "failed", 0, error=error_msg)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "error", "error": error_msg})
    except Exception as exc:
        error_msg = f"{type(exc).__name__}: {exc}"
        meeting_tasks.update(task_id, "error", "failed", 0, error=error_msg)
        bus.publish("meeting_progress", {"task_id": task_id, "step": "error", "error": error_msg})
    finally:
        _cleanup_paths(in_path, wav_path)


async def _background_extract(assistant, conversation: str, session_id: str, user_id: str, bus) -> None:
    """Extract tasks from a conversation and ingest them to AssistX without
    blocking the chat response. Runs the (slow) LLM + dispatch calls in a
    thread executor and publishes results on the event bus for the console."""
    loop = asyncio.get_running_loop()
    try:
        tasks = await loop.run_in_executor(None, assistant.extract_tasks, conversation)
        if not tasks:
            return
        bus.publish("tasks_extracted", {"tasks": tasks, "session_id": session_id})
        results = await loop.run_in_executor(
            None,
            lambda: assistant.ingest_tasks(
                tasks,
                session_id=session_id,
                actor={"user_id": user_id, "device_id": None},
            ),
        )
        bus.publish("tasks_ingested", {"results": results, "session_id": session_id})
    except Exception as exc:
        bus.publish(
            "task_extraction_error",
            {"error": f"{type(exc).__name__}: {exc}", "session_id": session_id},
        )


def create_app(config: AppConfig) -> FastAPI:
    app = FastAPI(title="Sophia Voice Agent", version="0.1.0")
    # Installed first so it runs innermost: a 413 from the pre-check is still
    # answered through the request-hardening and rate-limit middleware.
    # §5: reject an oversized body from its Content-Length before multipart
    # parsing spools it to disk. The per-route policy still caps the file.
    install_upload_size_guard(app, UPLOAD_ROUTE_POLICIES)
    # P1.2 follow-up: cancelling is a POST like `/meeting/process`, so it gets its
    # own rule here, beside the meeting queue it protects, rather than an unbounded
    # route. Generous next to the upload rule (6/300s) because a cancel is cheap —
    # no bytes staged, no pipeline started — and a user pressing "Cancel" twice, or
    # a UI retry loop, must never be the thing that trips the limiter. It exists to
    # stop a scripted client hammering the durable task table, not to ration users.
    rate_limiter = install_rate_limiter(app)
    rate_limiter.rules = (*rate_limiter.rules, MEETING_CANCEL_RATE_LIMIT)
    install_request_hardening(app)
    bus = EventBus()
    manager = SessionManager(
        config,
        Path(config.paths.artifacts_dir),
        event_callback=lambda event_type, payload: bus.publish(event_type, payload),
    )
    protocol = build_protocol_adapter(config.server.protocol)
    app.state.config = config
    app.state.manager = manager
    app.state.events = bus
    app.state.assistant = Assistant(config)
    from ..server.graph_outbox import OUTBOX_DB_NAME, GraphOutbox
    from ..server.reconciliation_supervisor import ReconciliationSupervisor
    from ..util.db import Database
    from .meeting_task_store import MeetingTaskStore

    app.state.task_db = Database(Path(config.paths.artifacts_dir) / "results.sqlite")
    app.state.assistant.db = app.state.task_db
    app.state.graph_outbox = GraphOutbox(Path(config.paths.artifacts_dir) / OUTBOX_DB_NAME)
    global _graph_outbox
    _graph_outbox = app.state.graph_outbox
    # W-10: meeting task progress is persisted to SQLite (task_state, not memory).
    # Retention is bounded by a TTL and a max retained count, and any task left
    # in a non-terminal state by a previous process is reconciled here so the UI
    # sees a terminal answer after a restart instead of an eternal "processing".
    app.state.meeting_tasks = MeetingTaskManager(
        MeetingTaskStore(
            app.state.task_db,
            ttl_ms=int(config.runtime.meeting_task_ttl_hours * 60 * 60 * 1000),
            max_retained=int(config.runtime.meeting_task_max_retained),
            staged_root=_tmp_dir(config),
        )
    )
    meeting_tasks = app.state.meeting_tasks
    app.state.meeting_task_recovery = meeting_tasks.recover()
    # P1.2: bounded worker queue. Recovery runs first on purpose — it settles the
    # records a dead process left `queued`/`processing`, so those abandoned
    # meetings cannot keep consuming admission budget (the queue counts the shared
    # task table as well as its own counters, which is what makes the bound hold
    # across worker processes).
    app.state.meeting_queue = MeetingJobQueue(
        max_concurrency=config.runtime.meeting_max_concurrency,
        max_queue=config.runtime.meeting_max_queue,
        retry_after_seconds=config.runtime.meeting_queue_retry_after_seconds,
        durable_active=lambda: int(meeting_tasks.summary()["counts"]["active"]),
        on_job_failure=lambda task_id, exc: meeting_tasks.update(
            task_id, "error", "failed", 0, error=f"{type(exc).__name__}: {exc}"
        ),
    )
    meeting_queue = app.state.meeting_queue
    app.state.registry = VoiceprintRegistry(Path(config.paths.artifacts_dir) / "results.sqlite", config)
    # P0.1: trusted voice sessions live server-side, in their own SQLite file
    # next to the other artifacts. This is the source of truth the browser cache
    # mirrors, so it is built at construction (not on startup) and swept of
    # expired rows immediately: a restart must not resurrect trust that has
    # already timed out while the process was down.
    app.state.trusted_sessions = TrustedSessionStore(
        Path(config.paths.artifacts_dir) / "trusted_sessions.sqlite",
        ttl_ms=_trusted_session_ttl_ms(config),
    )
    app.state.trusted_sessions_pruned = app.state.trusted_sessions.prune_expired()
    if app.state.trusted_sessions_pruned:
        logger.info("pruned %d expired trusted session(s) at startup", app.state.trusted_sessions_pruned)

    from .relay.api import create_relay_router
    from .relay.broker import RelayBroker
    from .relay.store import RelayStore
    from .relay.worker import RelayTurnWorker

    app.state.relay_store = RelayStore(Path(config.paths.artifacts_dir) / "relay.sqlite")
    app.state.relay_broker = RelayBroker(
        app.state.relay_store,
        event_hook=lambda event_type, payload: (bus.publish(event_type, payload), None)[1],
    )
    app.state.relay_worker = RelayTurnWorker(app.state.relay_broker, manager)
    app.include_router(create_relay_router(app.state.relay_broker, bus, app.state.relay_worker))

    @app.on_event("startup")
    async def _start_relay_worker() -> None:
        app.state.relay_worker.start()

    @app.on_event("shutdown")
    async def _stop_relay_worker() -> None:
        await app.state.relay_worker.stop()

    @app.on_event("shutdown")
    async def _stop_meeting_workers() -> None:
        # Free every slot on the way out instead of leaving the counters (and the
        # worker threads behind `asyncio.to_thread`) to a process teardown.
        report = await app.state.meeting_queue.aclose()
        if report["cancelled"] or report["dropped"]:
            logger.info(
                "meeting queue shutdown: %d running job(s) cancelled, %d queued job(s) dropped",
                report["cancelled"],
                report["dropped"],
            )

    app.state.supervisor = ReconciliationSupervisor(
        config,
        task_db=app.state.task_db,
        graph_outbox=app.state.graph_outbox,
        registry=app.state.registry,
    )

    import logging

    _logger = logging.getLogger("sophia.voice_agent")
    if not (os.getenv("SOPHIA_SESSION_SECRET") or os.getenv("SOPHIA_OWNER_OVERRIDE_TOKEN")):
        _logger.warning(
            "SOPHIA_SESSION_SECRET is not set; using an insecure default session secret. "
            "Set SOPHIA_SESSION_SECRET (and SOPHIA_APP_PASSWORD) before exposing this service."
        )
    if not (os.getenv("SOPHIA_APP_PASSWORD") or os.getenv("SOPHIA_OWNER_OVERRIDE_TOKEN")):
        _logger.warning(
            "SOPHIA_APP_PASSWORD is not set; using the default console password 'sophia'. "
            "Set SOPHIA_APP_PASSWORD before exposing this service."
        )
    intent_provider = None
    if config.llm.intent_provider in {"openai", "hermes"} and config.llm.intent_base_url:
        intent_provider = OpenAICompatProvider(
            config.llm.intent_base_url,
            config.llm.intent_api_key or config.llm.api_key,
            config.llm.intent_model,
        )

    def _detect_intent(transcript: str):
        if not intent_provider:
            return detect_voice_intent(transcript)
        prompt = (
            "Classify this voice transcript. "
            "Return only compact JSON with keys: intent, confidence, transcript. "
            "intent must be one of dictation, command, question, chat. "
            "Respond with valid JSON only.\n\n"
            f"Transcript: {transcript}"
        )
        try:
            content = intent_provider.complete(prompt).content.strip()
            start = content.find("{")
            end = content.rfind("}")
            if start >= 0 and end >= start:
                content = content[start : end + 1]
            return intent_from_model_payload(transcript, json.loads(content))
        except Exception:
            return detect_voice_intent(transcript)

    def _float_or_none(value: str | None) -> float | None:
        if value in {None, ""}:
            return None
        try:
            return float(value)
        except ValueError:
            return None

    def _capture_context(
        request: Request,
        *,
        client_context: str,
        device_id: str,
        device_fingerprint: str,
        location_lat: str,
        location_lng: str,
        location_accuracy_m: str,
        activity_context: str,
        detected,
    ) -> dict[str, Any]:
        try:
            parsed = json.loads(client_context) if client_context else {}
        except json.JSONDecodeError:
            parsed = {"raw_client_context": client_context}
        if not isinstance(parsed, dict):
            parsed = {"raw_client_context": parsed}
        headers = request.headers
        context = {
            **parsed,
            "device_id": device_id or parsed.get("device_id") or "",
            "device_fingerprint": device_fingerprint or parsed.get("device_fingerprint") or "",
            "client_ip": headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else ""),
            "user_agent": headers.get("user-agent", parsed.get("user_agent", "")),
            "language": headers.get("accept-language", parsed.get("language", "")),
            "timezone": parsed.get("timezone", ""),
            "platform": parsed.get("platform", ""),
            "location_lat": _float_or_none(location_lat) if location_lat else parsed.get("location_lat"),
            "location_lng": _float_or_none(location_lng) if location_lng else parsed.get("location_lng"),
            "location_accuracy_m": _float_or_none(location_accuracy_m)
            if location_accuracy_m
            else parsed.get("location_accuracy_m"),
            "activity_context": activity_context or parsed.get("activity_context", ""),
            "intent": detected.name if detected else "",
            "intent_confidence": detected.confidence if detected else None,
            "intent_source": detected.source if detected else "",
        }
        return context

    def _graph_policy() -> GraphWritePolicy:
        """The write policy this deployment enforces (connect/transaction/ceiling)."""
        return GraphWritePolicy.from_config(config.neo4j)

    def _graph_endpoint(kind: str) -> tuple[str, str, str, str | None]:
        """Circuit-breaker key for graph work reached from a request path.

        Deliberately the same shape as the ingest and voiceprint modules'
        ``(kind, uri, user, database)`` key: one outage then opens *one* breaker
        for every writer instead of one per call site, and ``kind`` keeps reads and
        writes on separate breakers so a graph that answers ``MATCH``es but rejects
        writes still gets captures through.
        """
        return (kind, config.neo4j.uri, config.neo4j.user, config.neo4j.database)

    async def _log_voice_ui_event_to_neo4j(event_type: str, payload: dict[str, Any]) -> bool:
        """Record one UI voice event in the graph, bounded by the write policy.

        Same contract as before — ``True`` only when the graph really has the
        event — but bounded three ways it was not:

        1. the driver carries the policy's connect/transaction timeouts instead of
           the driver's 30 s default;
        2. the whole call runs under the request ceiling on a daemon thread, and
           off the event loop, so a blackholed graph cannot stall verify/enroll for
           longer than the ceiling or freeze every other request meanwhile;
        3. the write result is consumed explicitly. An unconsumed auto-commit
           result is only drained best-effort by ``Session.close()``, and that drain
           swallows its own errors — which is how a write that failed during close
           used to be reported as logged.
        """
        if not config.neo4j.password:
            return False
        policy = _graph_policy()
        event_id = payload.get("event_id") or uuid.uuid4().hex

        def write_event() -> None:
            driver = graph_driver(config.neo4j.uri, config.neo4j.user, config.neo4j.password, policy=policy)
            try:
                with driver.session(database=config.neo4j.database) as sess:
                    sess.run(
                        graph_query(
                            """
                    CREATE (e:SophiaVoiceUiEvent {
                      id: $id,
                      event_type: $event_type,
                      user_id: $user_id,
                      session_id: $session_id,
                      accepted: $accepted,
                      score: $score,
                      source: $source,
                      ts_ms: $ts_ms,
                      payload_json: $payload_json
                    })
                    """,
                            policy=policy,
                        ),
                        id=event_id,
                        event_type=event_type,
                        user_id=payload.get("user_id"),
                        session_id=payload.get("session_id"),
                        accepted=payload.get("accepted"),
                        score=payload.get("score"),
                        source=payload.get("source"),
                        ts_ms=payload.get("ts_ms") or now_ms(),
                        payload_json=json.dumps(payload, default=str),
                    ).consume()
            finally:
                driver.close()

        outcome = await asyncio.to_thread(
            guarded_graph_call,
            _graph_endpoint("write"),
            write_event,
            policy=policy,
            label=f"voice ui event {event_type}",
        )
        if not outcome.ok:
            bus.publish("neo4j_voice_ui_event_error", {"event_type": event_type, "error": outcome.error})
        return outcome.ok

    def _voiceprint_registry() -> VoiceprintRegistry:
        return VoiceprintRegistry(Path(config.paths.artifacts_dir) / "results.sqlite", config)

    def _neo4j_write_status() -> dict[str, Any]:
        return graph_write_status(config)

    def _trusted_session_summary(state: Any) -> dict[str, Any]:
        """Trusted-session counters for ``/status``, never fatal to the probe."""
        try:
            return state.trusted_sessions.summary()
        except Exception as exc:  # pragma: no cover - diagnostics only
            logger.warning("trusted session summary failed: %s", exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    @app.get("/", response_class=HTMLResponse)
    async def homepage() -> HTMLResponse:
        # Single responsive SPA: one UI for every device class. The legacy
        # capture/meeting/dispatch page is still available at /legacy.
        return HTMLResponse(
            load_template("index.html"),
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/desktop", response_class=HTMLResponse)
    @app.get("/m", response_class=HTMLResponse)
    @app.get("/mobile", response_class=HTMLResponse)
    async def unified_homepage() -> HTMLResponse:
        return HTMLResponse(
            load_template("index.html"),
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/tommy", response_class=HTMLResponse)
    async def tommy_relay_page() -> HTMLResponse:
        return HTMLResponse(
            """<!doctype html><html><head><title>Tommy Telescope Relay</title></head>
<body><main><h1>Tommy Telescope Relay</h1>
<p>Attach this telescope/browser as an audio device for the durable Tommy session.</p>
<p>WebSocket stream endpoint: <code>/relay/sessions/tommy/stream</code></p>
<label>Device ID <input id=device value="browser-telescope"></label>
<button id=register>Register</button><button id=attach>Attach Tommy</button><button id=mic>Start mic</button>
<pre id=log></pre>
<script>
const sessionId = 'tommy';
const streamEndpoint = `/relay/sessions/${sessionId}/stream`;
let deviceToken = localStorage.tommyRelayDeviceToken || '';
let leaseToken = localStorage.tommyRelayLeaseToken || '';
let ws = null;
let recorder = null;
let seq = 0;
function log(x){ document.querySelector('#log').textContent += JSON.stringify(x, null, 2) + '\n'; }
async function blobToBase64(blob){
  const buf = await blob.arrayBuffer();
  let binary = '';
  for (const b of new Uint8Array(buf)) binary += String.fromCharCode(b);
  return btoa(binary);
}
document.querySelector('#register').onclick = async () => {
  const device_id = document.querySelector('#device').value;
  const body = await fetch('/relay/devices/register', {method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify({device_id, capabilities:['browser_audio','mic'], platform:'browser'})}).then(r=>r.json());
  if (body.device_token) localStorage.tommyRelayDeviceToken = deviceToken = body.device_token;
  log(body);
};
document.querySelector('#attach').onclick = async () => {
  const device_id = document.querySelector('#device').value;
  const body = await fetch('/relay/sessions/tommy/attach', {method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify({device_id, device_token:deviceToken})}).then(r=>r.json());
  if (body.lease_token) localStorage.tommyRelayLeaseToken = leaseToken = body.lease_token;
  log({...body, stream: streamEndpoint});
};
document.querySelector('#mic').onclick = async () => {
  const device_id = document.querySelector('#device').value;
  if (!deviceToken || !leaseToken) { log({ok:false, error:'register and attach first'}); return; }
  const media = await navigator.mediaDevices.getUserMedia({audio:true});
  if (window.RTCPeerConnection) {
    const pc = new RTCPeerConnection();
    media.getTracks().forEach(track => pc.addTrack(track, media));
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    const rtc = await fetch('/relay/sessions/tommy/webrtc/offer', {method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify({device_id, device_token:deviceToken, lease_token:leaseToken, sdp:offer.sdp, type:offer.type})}).then(r=>r.json());
    log({webrtc: rtc});
  }
  const wsUrl = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${streamEndpoint}`;
  ws = new WebSocket(wsUrl);
  ws.onmessage = ev => log(JSON.parse(ev.data));
  ws.onopen = () => {
    ws.send(JSON.stringify({type:'authenticate', device_id, device_token:deviceToken, lease_token:leaseToken, session_id:sessionId, seq}));
    recorder = new MediaRecorder(media);
    recorder.ondataavailable = async ev => {
      if (!ev.data.size || ws.readyState !== WebSocket.OPEN) return;
      ws.send(JSON.stringify({type:'audio_chunk', device_id, device_token:deviceToken, lease_token:leaseToken, seq:seq++, encoding:recorder.mimeType || 'webm/opus', payload_b64:await blobToBase64(ev.data), byte_count:ev.data.size}));
    };
    recorder.start(1000);
    log({ok:true, message:'microphone streaming over authenticated websocket fallback while WebRTC signaling is available', streamEndpoint});
  };
};
</script></main></body></html>""",
            headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"},
        )

    @app.get("/sw.js", response_class=Response)
    async def service_worker() -> Response:
        # Served from root scope so the PWA can control the whole origin.
        sw_path = Path(__file__).parent / "static" / "sw.js"
        body = sw_path.read_text(encoding="utf-8") if sw_path.exists() else ""
        return Response(
            body,
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/legacy", response_class=HTMLResponse)
    async def legacy_homepage() -> HTMLResponse:
        return HTMLResponse(
            CAPTURE_PAGE,
            headers={
                "Cache-Control": "no-store, max-age=0",
                "Pragma": "no-cache",
            },
        )

    def _cookie_secure(request: Request, cfg: AppConfig) -> bool:
        # Explicit config wins; otherwise infer from the inbound scheme (correct
        # behind a TLS-terminating reverse proxy only when it forwards the scheme).
        if cfg.auth.session_cookie_secure is not None:
            return cfg.auth.session_cookie_secure
        return request.url.scheme == "https"

    @app.get("/auth/session")
    async def auth_session(request: Request) -> dict[str, Any]:
        token = request.cookies.get(SESSION_COOKIE)
        authed = verify_session_token(token)
        return {
            "authenticated": authed,
            "user_id": config.auth.owner_user_id if authed else None,
        }

    @app.post("/auth/login")
    async def auth_login(request: Request, req: AuthLoginRequest) -> Response:
        token = auth_login_check(req.passphrase)
        if not token:
            raise HTTPException(status_code=401, detail="Invalid passphrase")
        user_id = config.auth.owner_user_id
        resp = JSONResponse({"ok": True, "authenticated": True, "user_id": user_id})
        resp.set_cookie(
            SESSION_COOKIE,
            token,
            httponly=True,
            samesite=config.auth.session_cookie_samesite,
            max_age=SESSION_TTL_SECONDS,
            secure=_cookie_secure(request, config),
        )
        return resp

    @app.post("/auth/logout")
    async def auth_logout(request: Request) -> Response:
        resp = JSONResponse({"ok": True, "authenticated": False})
        resp.delete_cookie(
            SESSION_COOKIE,
            path="/",
            samesite=config.auth.session_cookie_samesite,
            secure=_cookie_secure(request, config),
        )
        return resp

    @app.post("/auth/voice-login")
    async def auth_voice_login(
        request: Request,
        audio: UploadFile = File(...),
        user_id: str = Form(default="default"),
        session_id: str = Form(default="console"),
    ) -> Response:
        src_path = await _save_upload_for_audio_processing(config, audio, "voice-login", VERIFY_AUDIO_POLICY)
        wav_path = src_path
        try:
            wav_path = _ensure_wav_for_processing(config, src_path)
            samples, sr = read_wav(str(wav_path))
            enforce_audio_duration(VERIFY_AUDIO_POLICY, samples, sr)
            payload = verify_audio_segment(config, session_id, user_id, samples, sr)
            payload["source"] = "ui_voice_login"
            payload["neo4j_logged"] = await _log_voice_ui_event_to_neo4j("voice_auth_verified", payload)
            bus.publish("ui_voice_auth_verified", payload)
            if not payload.get("accepted"):
                if not payload.get("voiceprint_version_id"):
                    reason = "no_voiceprint_enrolled"
                else:
                    reason = payload.get("fallback_reason") or "voice_mismatch"
                payload["reason"] = reason
                payload["needs_enrollment"] = reason == "no_voiceprint_enrolled"
                return JSONResponse(
                    {"ok": True, "authenticated": False, "reason": reason, **payload},
                    status_code=401,
                )
            token = create_session_token()
            user_id_out = config.auth.owner_user_id
            resp = JSONResponse(
                {"ok": True, "authenticated": True, "user_id": user_id_out, "reason": "voice_match", **payload}
            )
            resp.set_cookie(
                SESSION_COOKIE,
                token,
                httponly=True,
                samesite=config.auth.session_cookie_samesite,
                max_age=SESSION_TTL_SECONDS,
                secure=_cookie_secure(request, config),
            )
            return resp
        except HTTPException:
            raise
        except AudioConversionError as exc:
            logger.warning("voice-login upload could not be decoded: %s", exc.stderr or exc)
            raise HTTPException(status_code=422, detail=f"Unreadable audio: {exc}") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        finally:
            _cleanup_paths(src_path, wav_path if wav_path != src_path else Path("__missing__"))

    @app.post("/auth/register")
    async def auth_register(request: Request) -> dict[str, Any]:
        """W-14: unknown-speaker registration entry point.

        Creates a pending, unverified speaker profile (auth_state =
        registered_user_unverified). An optional enrollment token gates the
        registration when SOPHIA_ENROLLMENT_TOKEN is configured.
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        user_id = (body or {}).get("user_id") or (await request.query_params).get("user_id")
        if not user_id:
            raise HTTPException(status_code=400, detail="user_id is required")
        token = (body or {}).get("enrollment_token")
        device_id = (body or {}).get("device_id")
        try:
            result = register_unknown_speaker(
                config, user_id=user_id, enrollment_token=token, device_id=device_id
            )
        except EnrollmentError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return result

    @app.post("/api/chat/stream")
    async def chat_stream(request: Request, payload: ChatRequest):
        require_session(request)
        assistant = request.app.state.assistant
        messages = payload.messages or [{"role": "user", "content": "hello"}]
        user_id = config.auth.owner_user_id
        session_id = payload.session_id or "console"
        conversation = "\n".join(
            f"{m.get('role', '?')}: {m.get('content', '')}"
            for m in messages
            if m.get("role") in {"user", "assistant"}
        )
        # Extract + ingest in the background so the (often slow) LLM call never
        # blocks the streamed answer. Results arrive at the console via /events.
        try:
            asyncio.create_task(_background_extract(assistant, conversation, session_id, user_id, bus))
        except Exception:
            pass

        def event_gen():
            full: list = []
            try:
                for delta in assistant.stream_reply(messages, context=payload.context):
                    full.append(delta)
                    yield "data: " + json.dumps({"type": "token", "text": delta}) + "\n\n"
            except Exception as exc:
                yield "data: " + json.dumps({"type": "error", "error": f"stream failed: {type(exc).__name__}: {exc}"}) + "\n\n"
                return
            endpoint = getattr(assistant, "_last_chat_endpoint", None)
            if endpoint:
                yield "data: " + json.dumps({"type": "meta", "endpoint": endpoint}) + "\n\n"
            yield "data: " + json.dumps({"type": "done"}) + "\n\n"

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "service": "sophia-voice-agent"}

    @app.get("/readyz")
    async def readyz() -> Response:
        # Readiness gates the container healthcheck: only core local work
        # (filesystem, registry DB, protocol, model config) can fail it. Graph
        # and optional engines are reported as degraded signals instead.
        report = build_readiness_report(config)
        # P1.2: the bounded meeting queue is reported, never gated. A process that
        # is correctly shedding extra meetings is healthy; `/meeting/process`
        # answering 429 is the honest signal.
        report["checks"]["meeting_queue"] = _meeting_queue_readiness_check(meeting_queue)
        return JSONResponse(
            status_code=200 if report["ok"] else 503,
            content=report,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return {
            "service": "sophia-voice-agent",
            "protocol": config.server.protocol,
            "sessions": sorted(manager.sessions.keys()),
            "stt": {
                "model_size": config.stt.model_size,
                "compute_type": config.stt.compute_type,
                "cpu_threads": config.stt.cpu_threads,
                "refine_enabled": config.stt.refine_enabled,
            },
            "llm": {
                "provider": config.llm.provider,
                "model": config.llm.model,
                "intent_provider": config.llm.intent_provider,
                "intent_model": config.llm.intent_model,
                "intent_draft_enabled": bool(intent_provider),
                "assistant_configured": app.state.assistant.configured,
                "assistant_model": app.state.assistant.model_label,
                "fleet_discovery": app.state.assistant.discoverer is not None,
                "fleet": app.state.assistant.discoverer.snapshot() if app.state.assistant.discoverer else None,
                "last_chat_endpoint": getattr(app.state.assistant, "_last_chat_endpoint", None),
                "last_task_endpoint": getattr(app.state.assistant, "_last_task_endpoint", None),
            },
            "tts": {"backend": config.tts.backend},
            "memory_graph": _neo4j_write_status(),
            "voiceprint_override": {
                "owner_user_id": config.auth.owner_user_id,
                "enabled": config.auth.owner_override_enabled,
                "key_configured": bool(config.auth.owner_override_token),
                "min_seconds": config.auth.owner_append_min_seconds,
                "max_seconds": config.auth.owner_append_max_seconds,
            },
            "artifacts_dir": config.paths.artifacts_dir,
            "voiceprint_db": str(Path(config.paths.artifacts_dir) / "results.sqlite"),
            "trusted_session_db": str(Path(config.paths.artifacts_dir) / "trusted_sessions.sqlite"),
            "trusted_sessions": {
                "enabled": _trusted_sessions_enabled(config),
                **_trusted_session_summary(app.state),
            },
            "capture_dir": config.paths.capture_dir or str(Path(config.paths.artifacts_dir) / "captures"),
            # P1.2: the admission bound and its current depth, so a burst of
            # uploads is diagnosable without reading logs.
            "meeting_queue": meeting_queue.snapshot(),
        }

    @app.get("/memory-graph/status")
    async def memory_graph_status() -> dict[str, Any]:
        return _neo4j_write_status()

    @app.post("/auth/verify")
    async def auth_verify(
        audio: UploadFile = File(...),
        user_id: str = Form(default="default"),
        session_id: str = Form(default="mobile"),
        device_id: str = Form(default=""),
        device_fingerprint: str = Form(default=""),
    ) -> dict[str, Any]:
        src_path = await _save_upload_for_audio_processing(config, audio, "verify", VERIFY_AUDIO_POLICY)
        wav_path = src_path
        try:
            wav_path = _ensure_wav_for_processing(config, src_path)
            samples, sr = read_wav(str(wav_path))
            enforce_audio_duration(VERIFY_AUDIO_POLICY, samples, sr)
            payload = verify_audio_segment(config, session_id, user_id, samples, sr)
            payload["source"] = "ui_auto_verify"
            payload["neo4j_logged"] = await _log_voice_ui_event_to_neo4j("voice_auth_verified", payload)
            # P0.1: the accepted verification is recorded server-side before the
            # answer goes out, so the response can hand the client the exact
            # session (and expiry) the server now trusts.
            payload["trusted_session"] = _record_trusted_session(
                app.state.trusted_sessions,
                payload,
                user_id=user_id,
                session_id=session_id,
                device_id=device_id,
                device_fingerprint=device_fingerprint,
                enabled=_trusted_sessions_enabled(config),
            )
            bus.publish("ui_voice_auth_verified", payload)
            return {"ok": True, **payload}
        except HTTPException:
            raise
        except AudioConversionError as exc:
            logger.warning("verify upload could not be decoded: %s", exc.stderr or exc)
            raise HTTPException(status_code=422, detail=f"Unreadable audio: {exc}") from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        finally:
            _cleanup_paths(src_path, wav_path if wav_path != src_path else Path("__missing__"))

    @app.get("/session/status")
    async def session_status(
        user_id: str = "default",
        session_id: str = "mobile",
        device_id: str = "",
        device_fingerprint: str = "",
    ) -> dict[str, Any]:
        """Server-side answer to "is this device trusted right now?" (P0.1).

        The browser may render its cached session optimistically, but this is
        what decides: an expired session is reported as untrusted *and* deleted,
        so a stale local cache cannot outlive the server's verdict. Always 200 —
        "not trusted" is a normal answer, not an error.
        """
        store = app.state.trusted_sessions
        uid = (user_id or "").strip() or "default"
        sid = (session_id or "").strip() or "mobile"
        if not _trusted_sessions_enabled(config):
            status = TrustedSessionStatus(None, "disabled", store.now_ms())
        else:
            # A client with no stable device id still gets the truth: fall back
            # to the newest valid session for the (user, session) pair.
            status = store.status(
                user_id=uid,
                session_id=sid,
                device_id=device_id,
                device_fingerprint=device_fingerprint,
                any_device=not (device_id.strip() or device_fingerprint.strip()),
            )
        body = {
            "ok": True,
            "source": "server",
            "enabled": _trusted_sessions_enabled(config),
            "user_id": uid,
            "session_id": sid,
            "device_id": (device_id or "").strip(),
            "device_fingerprint": (device_fingerprint or "").strip(),
            **status.to_dict(ttl_ms=store.ttl_ms),
        }
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @app.post("/session/clear")
    async def session_clear(request: Request) -> dict[str, Any]:
        """Forget trusted sessions server-side (``Forget trusted session``).

        Accepts JSON, form or query parameters. With a device identity it clears
        exactly that session; without one it clears every device bound to the
        (user, session) pair; ``all=true`` clears the whole user.
        """
        store = app.state.trusted_sessions
        body = await _request_payload(request)
        uid = str(body.get("user_id") or "default").strip() or "default"
        sid = str(body.get("session_id") or "mobile").strip() or "mobile"
        dev = str(body.get("device_id") or "").strip()
        fingerprint = str(body.get("device_fingerprint") or "").strip()
        raw_all = body.get("all")
        clear_all = raw_all is True or str(raw_all or "").strip().lower() in {"1", "true", "yes", "on"}
        enabled = _trusted_sessions_enabled(config)
        if not enabled:
            cleared_count = 0
            scope = "disabled"
        elif clear_all:
            cleared_count = store.clear_user(user_id=uid)
            scope = "user"
        elif dev or fingerprint:
            cleared_count = 1 if store.clear(
                user_id=uid, session_id=sid, device_id=dev, device_fingerprint=fingerprint
            ) else 0
            scope = "device"
        else:
            cleared_count = store.clear_session(user_id=uid, session_id=sid)
            scope = "session"
        if cleared_count:
            bus.publish(
                "trusted_session_cleared",
                {"user_id": uid, "session_id": sid, "device_id": dev, "scope": scope, "ts_ms": now_ms()},
            )
        return {
            "ok": True,
            "enabled": enabled,
            "cleared": cleared_count > 0,
            "cleared_count": cleared_count,
            "scope": scope,
            "user_id": uid,
            "session_id": sid,
            "device_id": dev,
            "device_fingerprint": fingerprint,
            "server_time_ms": store.now_ms(),
        }

    @app.post("/voiceprints/enroll")
    async def voiceprints_enroll(
        audio: UploadFile = File(...),
        user_id: str = Form(default="default"),
        force: bool = Form(default=False),
        device_id: str = Form(default=""),
        enrollment_token: str = Form(default=""),
    ) -> dict[str, Any]:
        expected_enroll = config.auth.enrollment_token
        if expected_enroll:
            if not enrollment_token or not hmac.compare_digest(str(enrollment_token), str(expected_enroll)):
                raise HTTPException(status_code=401, detail="Invalid or missing enrollment token.")
        enroll_dir = _capture_root(config) / "voiceprint_enroll"
        enroll_dir.mkdir(parents=True, exist_ok=True)
        dest = upload_dest_path(enroll_dir, uuid.uuid4().hex, audio, default_suffix=".webm")
        src_path = dest
        wav_path = src_path
        try:
            await stream_upload_to_path(audio, dest, VOICEPRINT_AUDIO_POLICY, default_suffix=".webm")
            wav_path = _ensure_wav_for_processing(config, src_path)
            # Enrollment itself enforces duration; decoding first lets an
            # unreadable upload fail as a 422 instead of a 500 from ffmpeg.
            samples, sr = read_wav(str(wav_path))
            enforce_audio_duration(VOICEPRINT_AUDIO_POLICY, samples, sr)
            result = enroll_from_files(
                config,
                user_id,
                [str(wav_path)],
                append=force,
                source="ui_voice_enroll" if not force else "ui_force_voice_enroll",
                device_id=device_id.strip() or None,
            )
        except HTTPException:
            _cleanup_paths(src_path, wav_path)
            raise
        except EnrollmentError as exc:
            _cleanup_paths(src_path, wav_path)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AudioConversionError as exc:
            _cleanup_paths(src_path, wav_path)
            logger.warning("voiceprint enroll upload could not be decoded: %s", exc.stderr or exc)
            raise HTTPException(status_code=422, detail=f"Unreadable audio: {exc}") from exc
        except Exception as exc:
            _cleanup_paths(src_path, wav_path)
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        if wav_path != src_path:
            _cleanup_paths(src_path)
        payload = {
            "event_id": uuid.uuid4().hex,
            "user_id": user_id,
            "device_id": device_id.strip() or None,
            "source": "ui_voice_enroll",
            "force": force,
            "audio_path": str(wav_path),
            "ts_ms": now_ms(),
            **result,
        }
        payload["neo4j_logged"] = await _log_voice_ui_event_to_neo4j("voiceprint_enrolled", payload)
        bus.publish("ui_voiceprint_enrolled", payload)
        return {"ok": True, **payload}

    @app.post("/llm/test")
    async def llm_test() -> dict[str, Any]:
        try:
            prov = intent_provider or manager.pipeline.ralph.provider
            resp = prov.complete("Say exactly: LLM_OK")
            ok = "LLM_OK" in (resp.content or "")
            return {"ok": ok, "response": (resp.content or "")[:200], "provider": type(prov).__name__}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "provider": type(intent_provider or manager.pipeline.ralph.provider).__name__}

    @app.get("/events")
    async def events(after_id: int = 0, session_id: str | None = None) -> dict[str, Any]:
        records = bus.snapshot(after_id=after_id, session_id=session_id)
        return {"events": [event_to_dict(event) for event in records]}

    @app.post("/intent")
    async def intent(req: IntentRequest) -> dict[str, Any]:
        detected = _detect_intent(req.transcript)
        return {
            "intent": detected.name,
            "confidence": detected.confidence,
            "source": detected.source,
            "transcript": detected.transcript,
            "hermes_prompt": detected.hermes_prompt,
        }

    @app.post("/voice-chat")
    async def voice_chat(req: VoiceChatRequest) -> dict[str, Any]:
        detected = _detect_intent(req.transcript)
        voice_input = (
            f"Voice input detected. Intent: {detected.name} (confidence {detected.confidence:.2f}).\n"
            f"Transcript: {detected.transcript}"
        )
        intent_payload = {
            "session_id": req.session_id,
            "user_id": req.user_id,
            "intent": detected.name,
            "confidence": detected.confidence,
            "source": detected.source,
            "transcript": detected.transcript,
            "voice_intent": voice_input,
        }
        bus.publish("intent_detected", intent_payload)
        answer = manager.pipeline.ralph.run(voice_input)
        output_payload = {"session_id": req.session_id, "user_id": req.user_id, "text": answer}
        bus.publish("llm_output", output_payload)
        return {
            "intent": detected.name,
            "confidence": detected.confidence,
            "source": detected.source,
            "transcript": detected.transcript,
            "response": answer,
        }

    @app.post("/capture")
    async def capture(
        request: Request,
        audio: UploadFile | None = File(default=None),
        transcript: str = Form(default=""),
        user_id: str = Form(default="default"),
        session_id: str = Form(default="mobile"),
        duration_ms: int = Form(default=0),
        device_id: str = Form(default=""),
        device_fingerprint: str = Form(default=""),
        client_context: str = Form(default=""),
        location_lat: str = Form(default=""),
        location_lng: str = Form(default=""),
        location_accuracy_m: str = Form(default=""),
        activity_context: str = Form(default=""),
        client_capture_id: str = Form(default=""),
    ) -> dict[str, Any]:
        capture_id = (client_capture_id.strip() if client_capture_id and client_capture_id.strip() else uuid.uuid4().hex)
        captures_dir = _capture_root(config)
        captures_dir.mkdir(parents=True, exist_ok=True)
        content_type = audio.content_type if audio else "text/plain"
        audio_path = ""
        byte_count = 0
        if audio is not None:
            dest = upload_dest_path(captures_dir, capture_id, audio, default_suffix=".webm")
            byte_count = await stream_upload_to_path(audio, dest, CAPTURE_AUDIO_POLICY, default_suffix=".webm")
            audio_path = str(dest)
        transcript_text = " ".join(transcript.strip().split())
        transcribed_via = None
        if not transcript_text and audio is not None and audio_path:
            # The ffmpeg intermediate is a temp file: it is removed on every
            # exit path — failed decode, duration rejection, or a transcription
            # error. Only the stored capture itself survives.
            wav_path = Path(audio_path)
            try:
                wav_path = _ensure_wav_for_processing(config, Path(audio_path))
                samples, sr = read_wav(str(wav_path))
                # Capture transcription is best-effort, so an over-long clip is
                # skipped rather than rejected — but never silently: the limit
                # is what keeps a 500 MB "memo" from stalling the request.
                enforce_audio_duration(CAPTURE_AUDIO_POLICY, samples, sr)
                text = await asyncio.to_thread(refine_transcript, samples, sr, config.stt)
                text = " ".join((text or "").strip().split())
                if text and text.lower() != "hello world":
                    transcript_text = text
                    transcribed_via = "faster_whisper"
            except Exception as exc:  # transcription is best-effort; never block the capture
                # AudioConversionError.stderr is already sanitized, so the decode
                # cause survives into the debug log instead of a bare message.
                detail = exc.stderr if isinstance(exc, AudioConversionError) and exc.stderr else exc
                logger.warning("capture transcription skipped: %s", detail)
            finally:
                if wav_path != Path(audio_path):
                    _cleanup_paths(wav_path)
        detected = _detect_intent(transcript_text) if transcript_text else None
        context = _capture_context(
            request,
            client_context=client_context,
            device_id=device_id,
            device_fingerprint=device_fingerprint,
            location_lat=location_lat,
            location_lng=location_lng,
            location_accuracy_m=location_accuracy_m,
            activity_context=activity_context,
            detected=detected,
        )
        graph_saved = False
        graph_error = None
        # True only when the outbox really holds the capture. A queued write and a
        # lost write look identical from the graph's point of view, so the response
        # has to be told apart from the enqueue's own verdict, not from "we tried".
        graph_pending = False
        if config.neo4j.password:
            try:
                # Off the event loop: the write is bounded by the policy's request
                # ceiling, and running it inline here stalled every other request
                # for as long as the graph took to answer.
                await asyncio.to_thread(
                    save_capture_to_neo4j,
                    config.neo4j.uri,
                    config.neo4j.user,
                    config.neo4j.password,
                    user_id=user_id,
                    capture_id=capture_id,
                    transcript=transcript_text,
                    audio_path=audio_path,
                    content_type=content_type,
                    database=config.neo4j.database,
                    duration_ms=duration_ms,
                    metadata={"session_id": session_id, "bytes": byte_count},
                    context=context,
                )
                graph_saved = True
            except RuntimeError as exc:
                # Includes GraphWriteTimeout: a write that lost the race with the
                # ceiling is a write that did not happen.
                graph_error = str(exc)
                graph_pending = _enqueue_capture_outbox(capture_id, user_id, transcript_text, audio_path, content_type, duration_ms, context)
            except Exception as exc:
                graph_error = f"{type(exc).__name__}: {exc}"
                graph_pending = _enqueue_capture_outbox(capture_id, user_id, transcript_text, audio_path, content_type, duration_ms, context)
        payload = {
            "capture_id": capture_id,
            "session_id": session_id,
            "user_id": user_id,
            "audio_path": audio_path,
            "bytes": byte_count,
            "content_type": content_type,
            "duration_ms": duration_ms,
            "transcript": transcript_text,
            "intent": detected.name if detected else None,
            "confidence": detected.confidence if detected else None,
            "intent_source": detected.source if detected else None,
            "transcribed_via": transcribed_via,
            "device_id": context.get("device_id"),
            "device_fingerprint": context.get("device_fingerprint"),
            "location": {
                "lat": context.get("location_lat"),
                "lng": context.get("location_lng"),
                "accuracy_m": context.get("location_accuracy_m"),
            },
            # One contract for every graph write a client can observe: `graph_saved`
            # for the badge, `graph_pending` for "this will be retried",
            # `graph_state` for the value to switch on. `graph_saved: true` now
            # means the graph committed the write, not merely that we sent it.
            **graph_save_signal(
                saved=graph_saved,
                error=graph_error,
                queued=graph_pending,
                configured=bool(config.neo4j.password),
            ),
            "ts_ms": now_ms(),
        }
        bus.publish("mobile_capture_saved", payload)
        return {"ok": True, **payload}

    @app.get("/captures")
    async def list_captures(request: Request, limit: int = 50, user_id: str = "") -> dict[str, Any]:
        require_session(request)
        if not config.neo4j.password:
            return {"ok": False, "error": "Neo4j password not configured", "captures": []}
        try:
            captures = await asyncio.to_thread(
                list_recent_captures,
                config.neo4j.uri,
                config.neo4j.user,
                config.neo4j.password,
                database=config.neo4j.database,
                limit=limit,
                user_id=user_id or None,
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc), "captures": []}
        return {"ok": True, "captures": captures}

    @app.post("/voiceprints/owner-override-enroll")
    async def owner_override_enroll(
        request: Request,
        audio: UploadFile = File(...),
        user_id: str = Form(default="scott"),
        session_id: str = Form(default="mobile"),
        admin_key: str = Form(default=""),
        transcript: str = Form(default=""),
        device_id: str = Form(default=""),
        device_fingerprint: str = Form(default=""),
        client_context: str = Form(default=""),
        activity_context: str = Form(default=""),
    ) -> dict[str, Any]:
        _require_owner_override(config, user_id, admin_key)
        capture_id = uuid.uuid4().hex
        override_dir = _capture_root(config) / "voiceprint_override"
        override_dir.mkdir(parents=True, exist_ok=True)
        audio_file = upload_dest_path(override_dir, capture_id, audio, default_suffix=".wav")
        byte_count = await stream_upload_to_path(audio, audio_file, VOICEPRINT_AUDIO_POLICY, default_suffix=".wav")
        wav_path = audio_file
        detected = _detect_intent(transcript) if transcript.strip() else None
        context = _capture_context(
            request,
            client_context=client_context,
            device_id=device_id,
            device_fingerprint=device_fingerprint,
            location_lat="",
            location_lng="",
            location_accuracy_m="",
            activity_context=activity_context,
            detected=detected,
        )
        try:
            wav_path = _ensure_wav_for_processing(config, audio_file)
            samples, sr = read_wav(str(wav_path))
            enforce_audio_duration(VOICEPRINT_AUDIO_POLICY, samples, sr)
            result = enroll_from_files(
                config,
                user_id,
                [str(wav_path)],
                append=True,
                source="ui_owner_override",
                min_seconds=config.auth.owner_append_min_seconds,
                max_seconds=config.auth.owner_append_max_seconds,
            )
        except HTTPException:
            _cleanup_paths(audio_file, wav_path)
            raise
        except EnrollmentError as exc:
            _cleanup_paths(audio_file, wav_path)
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except AudioConversionError as exc:
            _cleanup_paths(audio_file, wav_path)
            logger.warning("owner-override upload could not be decoded: %s", exc.stderr or exc)
            raise HTTPException(status_code=422, detail=f"Unreadable audio: {exc}") from exc
        except Exception as exc:
            _cleanup_paths(audio_file, wav_path)
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        payload = {
            "session_id": session_id,
            "user_id": user_id,
            "capture_id": capture_id,
            "audio_path": str(wav_path),
            "bytes": byte_count,
            "content_type": audio.content_type,
            "device_id": context.get("device_id"),
            "device_fingerprint": context.get("device_fingerprint"),
            "source": "ui_owner_override",
            "ts_ms": now_ms(),
            **result,
        }
        bus.publish("voiceprint_owner_override_enrolled", payload)
        return {"ok": True, **payload}

    @app.get("/voiceprints/linkage")
    async def voiceprints_linkage() -> dict[str, Any]:
        owner = config.auth.owner_user_id
        try:
            registry = _voiceprint_registry()
            rec = registry.get(owner)
            embedding = (rec or {}).get("embedding") or []
            graph = registry.graph
            linked = []
            if graph:
                linked = graph.get_identity_linkage(owner)
            return {
                "owner_user_id": owner,
                "has_embedding": bool(embedding),
                "embedding_dim": len(embedding) if isinstance(embedding, list) else 0,
                "linked_speakers": linked,
                "link_enabled": config.auth.global_speaker_link_enabled,
                "link_threshold": config.auth.global_speaker_link_threshold,
            }
        except Exception as exc:
            return {
                "owner_user_id": owner,
                "linked_speakers": [],
                "error": f"{type(exc).__name__}: {exc}",
                "link_enabled": config.auth.global_speaker_link_enabled,
            }

    @app.post("/voiceprints/link-speakers")
    async def voiceprints_link_speakers(
        request: Request,
        user_id: str = Form(default="scott"),
        admin_key: str = Form(default=""),
    ) -> dict[str, Any]:
        require_session(request)
        _require_owner_override(config, user_id, admin_key)
        registry = _voiceprint_registry()
        rec = registry.get(user_id)
        embedding = (rec or {}).get("embedding")
        if not embedding or not isinstance(embedding, list) or not embedding:
            raise HTTPException(status_code=400, detail="No voiceprint embedding found for user; enroll first.")
        graph = registry.graph
        if not graph:
            raise HTTPException(status_code=400, detail="Neo4j not configured; cannot link to global speakers.")
        try:
            linkage = graph.link_identity_to_global_speakers(
                user_id, embedding, match_threshold=config.auth.global_speaker_link_threshold
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        return {"ok": True, "user_id": user_id, "speaker_linkage": linkage}

    @app.post("/voiceprints/backfill-global-speakers")
    async def voiceprints_backfill_global_speakers(
        request: Request,
        admin_key: str = Form(default=""),
        match_threshold: float = Form(default=0.85),
    ) -> dict[str, Any]:
        require_session(request)
        _require_owner_override(config, config.auth.owner_user_id, admin_key)
        registry = _voiceprint_registry()
        if not registry.graph:
            raise HTTPException(status_code=400, detail="Neo4j not configured; cannot backfill global speakers.")
        try:
            return {"ok": True, **registry.backfill_global_speaker_embeddings(match_threshold=match_threshold)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc

    @app.post("/voiceprints/reconcile")
    async def voiceprints_reconcile(
        request: Request,
        admin_key: str = Form(default=""),
        force: bool = Form(default=False),
    ) -> dict[str, Any]:
        require_session(request)
        _require_owner_override(config, config.auth.owner_user_id, admin_key)
        registry = _voiceprint_registry()
        if not registry.graph:
            raise HTTPException(status_code=400, detail="Neo4j not configured; cannot reconcile.")
        try:
            return {"ok": True, **registry.reconcile_to_neo4j(force=force)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc

    @app.get("/voiceprints/reconcile/status")
    async def voiceprints_reconcile_status(request: Request, admin_key: str = "") -> dict[str, Any]:
        require_session(request)
        _require_owner_override(config, config.auth.owner_user_id, admin_key)
        registry = _voiceprint_registry()
        if not registry.graph:
            return {
                "ok": False,
                "error": "Neo4j not configured; cannot compute drift status.",
                "check_only": True,
            }
        try:
            return {"ok": True, **registry.reconcile_to_neo4j(check_only=True)}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc

    @app.post("/voiceprints/train-neo4j")
    async def train_voiceprint_from_neo4j(request: Request, req: Neo4jEnrollRequest) -> dict[str, Any]:
        require_session(request)
        uri = req.neo4j_uri or config.neo4j.uri
        user = req.neo4j_user or config.neo4j.user
        password = req.neo4j_pass or config.neo4j.password
        database = req.neo4j_database or config.neo4j.database
        speaker_name = req.speaker_name or config.neo4j.default_speaker_name
        if not password:
            raise HTTPException(
                status_code=400,
                detail="Neo4j credentials required. Set NEO4J_PASSWORD or include neo4j_pass.",
            )
        try:
            files = collect_audio_paths_from_neo4j(
                uri,
                user,
                password,
                speaker_node_id=req.speaker_node_id,
                speaker_name=speaker_name,
                database=database,
                limit=req.limit,
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        if not files:
            raise HTTPException(status_code=404, detail="No audio paths found in Neo4j")
        enroll_from_files(config, req.user_id, files)
        payload = {"user_id": req.user_id, "sample_count": len(files), "source": "neo4j"}
        bus.publish("voiceprint_trained", payload)
        return {"ok": True, **payload}

    @app.post("/meeting/process")
    async def meeting_process(
        audio: UploadFile | None = File(default=None),
        summarize: bool = Form(default=True),
        max_speakers: int | None = Form(default=None),
    ) -> Any:
        """Queue a meeting upload for bounded background processing.

        The payload is streamed to disk under the shared upload policy *before*
        the task is created, so a rejected upload never leaves a task row and
        never has to fit in memory. The returned ``task_id`` is durable: the UI
        can poll ``/meeting/status/{task_id}`` after a refresh, including across
        a server restart.

        P1.2 admission control: meeting processing is the expensive job on this
        box, so the worker queue is bounded in both depth and width. A full queue
        is shed with 429 + ``Retry-After`` — checked once before the body is
        copied (nothing is staged for a request that will be refused) and again
        after, because a 500 MB upload can take long enough for the queue to fill
        behind it. Neither path creates a task row or keeps the staged bytes.
        """
        if audio is None:
            raise HTTPException(status_code=400, detail="audio file is required")
        # Fail fast: the file is about to be parsed by the framework and copied
        # into the staging directory, and a saturated queue cannot run it.
        if meeting_queue.saturated():
            snapshot = meeting_queue.snapshot()
            meeting_queue.record_shed()
            logger.info("meeting upload rejected: worker queue saturated (%s)", snapshot)
            return _meeting_queue_full_response(snapshot)
        task_id = uuid.uuid4().hex
        staged = upload_dest_path(
            _tmp_dir(config), f"meeting_{task_id}_upload", audio, default_suffix=".webm"
        )
        # Checked on the staged path after the shared policy, so a bad file still
        # gets its own 4xx: with conversion disabled a container upload cannot be
        # decoded, and saying so here beats queueing a task that fails later.
        await stream_upload_to_path(audio, staged, MEETING_AUDIO_POLICY, default_suffix=".webm")
        if staged.suffix.lower() != ".wav":
            try:
                _require_audio_conversion(config)
            except HTTPException:
                _cleanup_paths(staged)
                raise

        def _job() -> Coroutine[Any, Any, None]:
            return _process_meeting_background(
                config, bus, meeting_tasks, manager, intent_provider,
                task_id, staged, summarize, max_speakers,
            )

        try:
            state = meeting_queue.submit(task_id, _job)
        except MeetingQueueFull as exc:
            # Saturated while this upload was streaming in: drop the staged bytes
            # and refuse the request. No task row is created, because a task
            # nobody will ever run is exactly the "eternal processing" state the
            # durability work removed.
            _cleanup_paths(staged)
            logger.info("meeting %s rejected after upload: worker queue saturated", task_id)
            return _meeting_queue_full_response(exc.snapshot)
        except Exception as exc:  # pragma: no cover - only if the loop refuses work
            _cleanup_paths(staged)
            logger.exception("could not schedule meeting task %s", task_id)
            raise HTTPException(status_code=503, detail="Could not queue meeting processing") from exc
        # Admitted first, recorded second: the slot is already held, so the row
        # cannot be pruned as "not active" and the worker cannot outrun its own
        # record (`update` upserts, so even that would be safe).
        meeting_tasks.create(task_id, input_path=str(staged))
        return {
            "ok": True,
            "task_id": task_id,
            # The durable record starts as `queued`; `state` says whether a worker
            # slot was free or the job is waiting for one.
            "status": "queued",
            "state": state,
            "status_url": f"/meeting/status/{task_id}",
            "queue": {
                "max_concurrency": meeting_queue.max_concurrency,
                "max_queue": meeting_queue.max_queue,
                "in_flight": meeting_queue.snapshot()["in_flight"],
            },
        }

    @app.get("/meeting/status/{task_id}")
    async def meeting_status(task_id: str) -> dict[str, Any]:
        t = meeting_tasks.get(task_id)
        if t is None:
            raise HTTPException(status_code=404, detail="Task not found or expired")
        return t

    @app.post("/meeting/cancel")
    async def meeting_cancel(payload: MeetingCancelRequest) -> Any:
        """Cancel a queued or running meeting job.

        Shape: ``POST /meeting/cancel`` with ``{"task_id": "..."}``, matching the
        other action-style meeting routes (``POST /meeting/process``,
        ``POST /graph/outbox/replay``). It is not ``DELETE /meeting/status/{id}``:
        cancelling does not delete the record — the task row is what carries the
        outcome back to a reloaded browser, and deleting it would turn a settled
        task into a 404 the UI cannot explain.

        Status codes:

        * **200** — accepted and already settled: the task was still queued, so it
          was dropped from the waiting room, its staged upload deleted, and the
          record moved to terminal state before this answer was written.
        * **202** — accepted and *not yet* settled. A running pipeline stops at
          its next checkpoint; a task owned by another worker process will stop
          when that process reaches one. This answer means "asked", never
          "stopped" — the record in the body still says ``processing``.
        * **404** — no live task with that id (never existed, or aged out of the
          TTL). Nothing was written, released or deleted.
        * **409** — the task is already terminal, so there is nothing to cancel.
          The settled record rides along, so a client can settle its panel from
          this response instead of guessing.
        * **429** — the shared rate limiter's envelope, same as every other POST.

        Honesty about the boundary: a stage already running inside
        ``asyncio.to_thread`` is *not* interrupted — Python cannot interrupt a
        thread. The flag is durable, so it is honoured at the next checkpoint (one
        segment of transcription, or the next stage boundary) rather than instantly.
        A stage that had already written to the graph is not rolled back.
        """
        task_id = str(payload.task_id or "").strip()
        if not task_id:
            raise HTTPException(status_code=400, detail="task_id is required")
        # Marked first: the flag is what stops the pipeline wherever it actually is,
        # including in a sibling worker process that owns this task and has never
        # heard of the queue object in this process.
        record, requested_now = meeting_tasks.request_cancel(task_id)
        if record is None:
            return _meeting_cancel_response(
                404,
                task_id,
                ok=False,
                error=MEETING_CANCEL_UNKNOWN,
                detail=f"no live meeting task {task_id}: it never existed or has expired",
            )
        if record["status"] not in MEETING_ACTIVE_STATUSES:
            return _meeting_cancel_response(
                409,
                task_id,
                ok=False,
                error=MEETING_CANCEL_NOT_CANCELLABLE,
                detail=f"meeting task is already {record['status']}; nothing to cancel",
                record=record,
            )
        if not requested_now:
            # A second cancel (double click, a retry, two tabs). Idempotent rather
            # than an error: the outcome the caller wants — this task stops — is
            # already on its way, so 202 with the record, not a 409.
            return _meeting_cancel_response(
                202,
                task_id,
                ok=True,
                cancelled=True,
                detail="cancel already requested for this meeting",
                record=record,
            )

        outcome = meeting_queue.cancel(task_id)
        if outcome == "queued":
            # Dropped from the waiting room: it never held a worker slot, so the
            # queue depth is the only thing that changes. Settle it here and now —
            # nothing else will ever run for this id — and the staged upload goes
            # with it, inside this server's own staging root.
            settled = meeting_tasks.settle_cancelled(task_id)
            _publish_meeting_cancelled(bus, task_id, settled)
            logger.info("meeting %s cancelled while queued; dropped from the waiting room", task_id)
            return _meeting_cancel_response(
                200,
                task_id,
                ok=True,
                cancelled=True,
                detail="queued meeting dropped and its staged upload deleted",
                record=settled or record,
                settled=True,
            )
        if outcome == "running":
            logger.info("meeting %s cancel requested; stopping at the next checkpoint", task_id)
            return _meeting_cancel_response(
                202,
                task_id,
                ok=True,
                cancelled=True,
                detail=(
                    "cancel recorded; the pipeline stops at its next checkpoint "
                    "(a stage already running in a worker thread finishes first)"
                ),
                record=record,
            )
        # Foreign: an active record this process does not own (another worker, or a
        # stale row that startup recovery has not reached). The flag is durable, so
        # the owning process stops at its next checkpoint; nothing is released here,
        # because releasing would free a slot this process did not take.
        logger.info("meeting %s cancel recorded by a non-owner process", task_id)
        return _meeting_cancel_response(
            202,
            task_id,
            ok=True,
            cancelled=True,
            detail=(
                "cancel recorded durably; the process running this meeting stops "
                "at its next checkpoint"
            ),
            record=record,
        )

    @app.get("/meeting/tasks")
    async def meeting_tasks_summary() -> dict[str, Any]:
        """Retention + admission view: how many records are live/active/expired,
        and how full the bounded worker queue is right now."""
        return {**meeting_tasks.summary(), "queue": meeting_queue.snapshot()}

    @app.get("/meeting/history")
    async def meeting_history(limit: int = 20) -> dict[str, Any]:
        if not config.neo4j.password:
            return {"meetings": [], "error": "Neo4j not configured", "graph_read_state": "not_configured"}
        policy = _graph_policy()

        def fetch_meetings() -> list[dict[str, Any]]:
            driver = graph_driver(config.neo4j.uri, config.neo4j.user, config.neo4j.password, policy=policy)
            try:
                meetings: list[dict[str, Any]] = []
                with driver.session(database=config.neo4j.database) as sess:
                    result = sess.run(
                        graph_query(
                            "MATCH (m:Meeting) "
                            "OPTIONAL MATCH (m)-[:HAS_SEGMENT]->(seg:MeetingSegment) "
                            "WITH m, count(seg) AS seg_count "
                            "RETURN m.id AS id, m.duration_s AS duration_s, m.num_speakers AS num_speakers, "
                            "m.transcript AS transcript, m.summary AS summary, m.created_at AS created_at, seg_count "
                            "ORDER BY m.created_at DESC LIMIT $limit",
                            policy=policy,
                        ),
                        limit=limit,
                    )
                    for rec in result:
                        meetings.append({
                            "id": rec["id"],
                            "duration_s": rec.get("duration_s"),
                            "num_speakers": rec.get("num_speakers"),
                            "transcript": (rec.get("transcript") or "")[:200],
                            "has_summary": bool(rec.get("summary")),
                            "segment_count": rec.get("seg_count", 0),
                            "created_at": str(rec.get("created_at") or ""),
                        })
                    # Consume explicitly: iterating a live result leaves a tail the
                    # driver would only drain — error-swallowing — at session close.
                    result.consume()
                return meetings
            finally:
                driver.close()

        outcome = await asyncio.to_thread(
            guarded_graph_call,
            _graph_endpoint("read"),
            fetch_meetings,
            policy=policy,
            label="meeting history",
        )
        if not outcome.ok:
            return {"meetings": [], "error": outcome.error, "graph_read_state": outcome.status}
        return {"meetings": outcome.value or [], "graph_read_state": outcome.status}

    @app.get("/meeting/history/{meeting_id}")
    async def meeting_detail(meeting_id: str) -> dict[str, Any]:
        if not config.neo4j.password:
            return {"error": "Neo4j not configured", "graph_read_state": "not_configured"}
        policy = _graph_policy()

        def fetch_meeting() -> Any:
            driver = graph_driver(config.neo4j.uri, config.neo4j.user, config.neo4j.password, policy=policy)
            try:
                with driver.session(database=config.neo4j.database) as sess:
                    result = sess.run(
                        graph_query(
                            "MATCH (m:Meeting {id: $id}) "
                            "OPTIONAL MATCH (m)-[:HAS_SEGMENT]->(seg:MeetingSegment) "
                            "WITH m, seg ORDER BY seg.segment_idx "
                            "RETURN m.id AS id, m.duration_s AS duration_s, m.num_speakers AS num_speakers, "
                            "m.transcript AS transcript, m.summary AS summary, m.created_at AS created_at, "
                            "collect({idx: seg.segment_idx, start: seg.start_s, end: seg.end_s, "
                            "speaker: seg.speaker, transcript: seg.transcript, confidence: seg.confidence}) AS segments",
                            policy=policy,
                        ),
                        id=meeting_id,
                    )
                    rec = result.single()
                    result.consume()
                    return rec
            finally:
                driver.close()

        outcome = await asyncio.to_thread(
            guarded_graph_call,
            _graph_endpoint("read"),
            fetch_meeting,
            policy=policy,
            label=f"meeting detail {meeting_id}",
        )
        if not outcome.ok:
            return {"error": outcome.error, "graph_read_state": outcome.status}
        rec = outcome.value
        if not rec:
            return {"error": "Meeting not found", "graph_read_state": outcome.status}
        return {
            "id": rec["id"],
            "duration_s": rec.get("duration_s"),
            "num_speakers": rec.get("num_speakers"),
            "transcript": rec.get("transcript") or "",
            "summary": rec.get("summary"),
            "created_at": str(rec.get("created_at") or ""),
            "segments": [s for s in (rec.get("segments") or []) if s.get("idx") is not None],
            "graph_read_state": outcome.status,
        }

    @app.get("/voiceprints/status")
    async def voiceprints_status() -> dict[str, Any]:
        try:
            users = []
            registry = _voiceprint_registry()
            for uid in registry.list_users():
                records = registry.get_all_for_user(uid)
                devices = [record.get("device_id") for record in records if record.get("device_id") and record.get("device_id") != "default"]
                base = next((record for record in records if record.get("device_id") == "default"), records[0] if records else None)
                if not base:
                    continue
                device_calibration = {}
                for device_id in devices:
                    calib = registry.fetch_device_calibration(device_id)
                    if calib:
                        device_calibration[device_id] = calib
                users.append({
                    "user_id": uid,
                    "sample_count": base.get("sample_count", len((base.get("samples") or {}).get("samples") or [])),
                    "threshold": base.get("threshold"),
                    "devices": devices,
                    "device_calibration": device_calibration,
                    "adaptive_threshold_enabled": config.auth.adaptive_threshold_enabled,
                    "version_id": base.get("version_id"),
                    "group_key": base.get("group_key"),
                    "scope": base.get("scope"),
                    "lineage_mode": base.get("lineage_mode"),
                })
            return {"users": users, "count": len(users)}
        except Exception as exc:
            return {"users": [], "error": f"{type(exc).__name__}: {exc}"}

    @app.delete("/voiceprints/device/{user_id}/{device_id}")
    async def voiceprints_delete_device(request: Request, user_id: str, device_id: str) -> dict[str, Any]:
        require_session(request)
        try:
            deleted = _voiceprint_registry().delete_device(user_id, device_id)
            return {"ok": True, "user_id": user_id, "device_id": device_id, "deleted": deleted}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")

    @app.delete("/meeting/history/{meeting_id}")
    async def meeting_delete(request: Request, meeting_id: str) -> dict[str, Any]:
        require_session(request)
        if not config.neo4j.password:
            raise HTTPException(status_code=400, detail="Neo4j not configured")
        policy = _graph_policy()

        def delete_meeting() -> None:
            driver = graph_driver(config.neo4j.uri, config.neo4j.user, config.neo4j.password, policy=policy)
            try:
                with driver.session(database=config.neo4j.database) as sess:
                    # ``consume()`` is what makes ``ok: True`` true: without it the
                    # DETACH DELETE's own failure only surfaces in the best-effort
                    # drain inside ``Session.close()``, which swallows its errors —
                    # so a delete that never happened would be reported as done.
                    sess.run(
                        graph_query(
                            "MATCH (m:Meeting {id: $id})-[:HAS_SEGMENT]->(seg:MeetingSegment) "
                            "DETACH DELETE seg, m",
                            policy=policy,
                        ),
                        id=meeting_id,
                    ).consume()
            finally:
                driver.close()

        outcome = await asyncio.to_thread(
            guarded_graph_call,
            _graph_endpoint("write"),
            delete_meeting,
            policy=policy,
            label=f"meeting delete {meeting_id}",
        )
        if not outcome.ok:
            raise HTTPException(status_code=500, detail=outcome.error or "graph delete failed")
        return {"ok": True, "meeting_id": meeting_id, **graph_save_signal(saved=True)}

    dispatch_history: list = []

    @app.get("/dispatch/status")
    async def dispatch_status() -> dict[str, Any]:
        import httpx

        base = _assistx_voice_base_url()
        webhook_url = _assistx_voice_webhook_url(base)
        secret = ASSISTX_VOICE_WEBHOOK_SECRET
        assistx_reachable = False
        webhook_status = None
        webhook_error = None
        try:
            # Probe with a real, signed, benign event so the indicator actually
            # reflects whether AssistX accepts our webhook (auth + schema),
            # instead of a bogus empty body that always 422s.
            probe = build_voice_event("task_created", text="sophia webhook connectivity probe", auto_dispatch=False)
            body = json_dumps(probe)
            headers = sign_headers(secret, body) if secret else {"Content-Type": "application/json"}
            r = httpx.post(webhook_url, content=body, headers=headers, timeout=5)
            webhook_status = r.status_code
            assistx_reachable = r.status_code != 404
        except Exception as exc:
            webhook_error = f"{type(exc).__name__}: {exc}"
        return {
            "assistx_reachable": assistx_reachable,
            "assistx_webhook_ok": webhook_status == 200 if webhook_status is not None else False,
            "assistx_webhook_status": webhook_status,
            "assistx_webhook_error": webhook_error,
            "assistx_url": base,
            "dispatched_count": len(dispatch_history),
            "last_dispatch": dispatch_history[-1] if dispatch_history else None,
        }

    @app.post("/dispatch/to-assistx")
    async def dispatch_to_assistx_route(request: Request, req: DispatchRequest) -> dict[str, Any]:
        require_session(request)
        metadata = req.metadata if req.metadata and any(k for k in req.metadata if req.metadata[k]) else None
        actor = {
            "user_id": (metadata or {}).get("user_id", "scott"),
            "device_id": (metadata or {}).get("device_id"),
            "auth_state": (metadata or {}).get("auth_state", "accepted" if (metadata or {}).get("accepted") else "not_required"),
        }
        payload = build_voice_event(
            req.event_type,
            req.text,
            metadata,
            session_id=req.session_id,
            auto_dispatch=req.auto_dispatch,
            actor=actor,
        )
        result = dispatch_to_assistx(payload, target_url=req.target_url, token=req.target_token)
        dispatch_history.append({**result, "event_type": req.event_type, "ts_ms": now_ms()})
        if len(dispatch_history) > 100:
            dispatch_history[:] = dispatch_history[-100:]
        return result

    @app.get("/dispatch/trace/{correlation_id}")
    async def dispatch_trace(correlation_id: str) -> dict[str, Any]:
        import httpx
        base = _assistx_voice_base_url()
        trace_url = f"{base}/api/traces/{correlation_id}"
        auth_user = os.getenv("ASSISTX_BASIC_AUTH_USER", "")
        auth_pass = os.getenv("ASSISTX_BASIC_AUTH_PASS", "")
        auth = (auth_user, auth_pass) if auth_user and auth_pass else None
        try:
            r = httpx.get(trace_url, timeout=5, auth=auth)
            if r.status_code == 200:
                return r.json()
            return {"correlation_id": correlation_id, "error": f"HTTP {r.status_code}", "events": [], "current_state": "unknown"}
        except Exception as exc:
            return {"correlation_id": correlation_id, "error": str(exc), "events": [], "current_state": "unknown"}

    @app.get("/tasks/reconcile")
    async def tasks_reconcile_status(request: Request) -> dict[str, Any]:
        """Drift-style status of the ingested-task outbox (pending vs. failed)."""
        require_session(request)
        from ..server.assistant import reconcile_tasks

        return reconcile_tasks(app.state.task_db, requeue_failed=False)

    @app.post("/tasks/reconcile")
    async def tasks_reconcile_retry(request: Request) -> dict[str, Any]:
        """Requeue failed task outbox entries and re-dispatch pending + retriable tasks."""
        require_session(request)
        from ..server.assistant import reconcile_tasks, retry_failed_tasks

        report = reconcile_tasks(app.state.task_db, requeue_failed=True)
        dispatch_report = retry_failed_tasks(app.state.task_db)
        report["retry"] = dispatch_report
        return report

    @app.get("/system/reconcile/status")
    async def system_reconcile_status(request: Request) -> dict[str, Any]:
        """Unified drift-style status across all reconciliation outboxes."""
        require_session(request)
        return app.state.supervisor.status()

    @app.post("/system/reconcile")
    async def system_reconcile_trigger(request: Request) -> dict[str, Any]:
        """Manually trigger one reconciliation sweep across all outboxes."""
        require_session(request)
        result = await app.state.supervisor.run_once()
        result["status"] = app.state.supervisor.status()
        return result

    @app.websocket("/meeting/ws/{task_id}")
    async def meeting_ws(websocket: WebSocket, task_id: str) -> None:
        """Streams live progress + speaker segments for one meeting task.

        Frame shape is the standard ``{"id", "type", "payload"}`` EventBus
        envelope (``event_to_dict``). Streamed types:

        * ``meeting_progress`` — step/pct updates (same payloads that
          ``GET /meeting/status/{task_id}`` polls, so polling still works).
        * ``meeting_speakers`` — speaker labels right after diarization/ID.
        * ``meeting_segment`` — one frame per segment as it is transcribed.
        * ``ping`` — idle keepalive so dead clients are reaped.

        Already-published events for this task_id are replayed first, so a late
        client still sees the current state; the stream ends on a terminal step
        ("done"/"error"). Polling ``/meeting/status/{task_id}`` remains the
        supported way to fetch the final result payload.

        A client that attaches to a task which is *already* settled — the usual
        case after a browser refresh, or after startup recovery marked an
        in-flight task ``interrupted`` — is answered from the durable record and
        disconnected immediately, instead of waiting on an event bus that will
        never publish again. An unknown id is not assumed to be finished: the
        store never prunes a live row, so the event stream stays authoritative
        and the client's polling fallback reports the 404.
        """
        await websocket.accept()
        record = meeting_tasks.get(task_id)
        if record is not None and record.get("status") not in MEETING_ACTIVE_STATUSES:
            await websocket.send_text(json.dumps(_meeting_terminal_frame(task_id, record)))
            await websocket.close()
            return
        queue = bus.subscribe()
        try:
            last_id = 0
            terminal = False
            for event in bus.snapshot():
                if event.type in MEETING_WS_EVENT_TYPES and event.payload.get("task_id") == task_id:
                    await websocket.send_text(json.dumps(event_to_dict(event)))
                    if _is_meeting_terminal(event):
                        terminal = True
                if event.id > last_id:
                    last_id = event.id
            if terminal:
                await websocket.close()
                return
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=MEETING_WS_KEEPALIVE_S)
                except TimeoutError:
                    # No progress for a while: emit a keepalive frame. This also
                    # surfaces WebSocketDisconnect for clients that went away.
                    await websocket.send_text(json.dumps({"id": None, "type": "ping", "payload": {"task_id": task_id}}))
                    continue
                if event.id <= last_id or event.type not in MEETING_WS_EVENT_TYPES:
                    continue
                if event.payload.get("task_id") != task_id:
                    continue
                last_id = event.id
                await websocket.send_text(json.dumps(event_to_dict(event)))
                if _is_meeting_terminal(event):
                    break
            await websocket.close()
        except WebSocketDisconnect:
            return
        finally:
            bus.unsubscribe(queue)

    @app.websocket("/meeting/live-diarize")
    async def meeting_live_diarize(websocket: WebSocket) -> None:
        """Live diarization over WebSocket (real-time speaker tracking).

        Client sends binary PCM16 mono 16 kHz chunks and a text frame
        ``{"type": "finish"}`` to end. Server replies with one JSON frame per
        emitted speaker segment: ``{"type": "segment", "payload": {...}}`` where
        payload is ``{start, end, speaker, speaker_label, confidence}``, then a
        final ``{"type": "done", "payload": {"segments": [...]}}``.

        Heavy models are lazy-loaded per connection. Tests (and embedders) can
        inject a factory via ``app.state.live_diarizer_factory(config)``.

        Total received bytes are capped at ``LIVE_DIARIZE_MAX_BYTES`` so one
        connection cannot stream an unbounded buffer into the diarizer.
        """
        from ..auth.live_diarization import LiveDiarizer

        factory = getattr(app.state, "live_diarizer_factory", None)
        diarizer = factory(config) if factory is not None else LiveDiarizer(sample_rate=16000)
        await websocket.accept()
        emitted: list[dict] = []
        received = 0
        try:
            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    return
                if message.get("bytes") is not None:
                    received += len(message["bytes"])
                    if received > LIVE_DIARIZE_MAX_BYTES:
                        await websocket.close(code=WS_CLOSE_TOO_BIG)
                        return
                    for seg in diarizer.accept(message["bytes"]):
                        emitted.append(seg)
                        await websocket.send_text(json.dumps({"type": "segment", "payload": seg}))
                elif message.get("text"):
                    try:
                        data = json.loads(message["text"])
                    except json.JSONDecodeError:
                        data = {}
                    if data.get("type") == "finish":
                        for seg in diarizer.finish():
                            emitted.append(seg)
                            await websocket.send_text(json.dumps({"type": "segment", "payload": seg}))
                        await websocket.send_text(json.dumps({"type": "done", "payload": {"segments": emitted}}))
                        break
            await websocket.close()
        except WebSocketDisconnect:
            return

    @app.websocket("/events")
    async def events_ws(websocket: WebSocket) -> None:
        await websocket.accept()
        queue = bus.subscribe()
        try:
            for event in bus.snapshot():
                await websocket.send_text(json.dumps(event_to_dict(event)))
            while True:
                event = await queue.get()
                await websocket.send_text(json.dumps(event_to_dict(event)))
        except WebSocketDisconnect:
            return
        finally:
            bus.unsubscribe(queue)

    @app.websocket("/ws")
    async def ws_endpoint(websocket: WebSocket) -> None:
        """Native / hermes-overlay session socket.

        Audio arrives as base64 PCM frames inside ``audio_chunk`` messages
        rather than as a multipart upload, so the shared policy does not apply
        verbatim; the per-connection audio budget does. A client that streams
        past ``WS_AUDIO_MAX_BYTES`` is closed with 1009 ("message too big")
        instead of growing a session buffer without bound.
        """
        await websocket.accept()
        audio_bytes = 0
        try:
            while True:
                message = await websocket.receive_text()
                data: dict[str, Any] = json.loads(message)
                before_event_id = bus.snapshot()[-1].id if bus.snapshot() else 0
                normalized = protocol.decode(data)
                msg_type = normalized.msg_type
                payload = normalized.payload
                if msg_type == "start_session":
                    manager.start_session(
                        payload["session_id"],
                        payload["sample_rate"],
                        payload.get("channels", 1),
                        payload.get("encoding", "pcm_s16le"),
                        payload.get("user_id", "default"),
                    )
                elif msg_type == "audio_chunk":
                    pcm = b64decode(payload["pcm_bytes"])
                    audio_bytes += len(pcm)
                    if audio_bytes > WS_AUDIO_MAX_BYTES:
                        logger.warning(
                            "ws session audio exceeded %d bytes; closing connection",
                            WS_AUDIO_MAX_BYTES,
                        )
                        await websocket.close(code=WS_CLOSE_TOO_BIG)
                        return
                    manager.handle_audio_chunk(
                        payload["session_id"],
                        pcm,
                        payload.get("chunk_ms", config.stt.chunk_ms),
                        payload.get("t_client_ms", 0),
                    )
                elif msg_type == "end_session":
                    manager.end_session(payload["session_id"])
                elif msg_type:
                    raise HTTPException(status_code=400, detail=f"Unsupported message type: {msg_type}")
                await websocket.send_text(json.dumps(protocol.encode("ack", {"received": msg_type})))
                session_id = payload.get("session_id") if isinstance(payload, dict) else None
                for event in bus.snapshot(after_id=before_event_id, session_id=session_id):
                    await websocket.send_text(json.dumps(protocol.encode("event", event_to_dict(event))))
        except WebSocketDisconnect:
            return

    @app.on_event("startup")
    async def _start_supervisor() -> None:
        supervisor = getattr(app.state, "supervisor", None)
        if supervisor is not None:
            supervisor.start()

    @app.on_event("shutdown")
    async def _shutdown_supervisor() -> None:
        supervisor = getattr(app.state, "supervisor", None)
        if supervisor is not None:
            supervisor.stop()

    # PWA static assets: manifest, service worker, icons.
    _static_dir = Path(__file__).parent / "static"
    if _static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(_static_dir), html=False), name="static")

    return app


def run() -> None:
    import uvicorn

    config = load_config(None)
    app = create_app(config)
    uvicorn.run(app, host=config.server.host, port=config.server.port)

# Sophia Voice — Plan

## Status: Real STT + Debug Log + WebSocket E2E + Neo4j Voiceprint Lineage (2026-05-27)

---

## Current State

### Voice Authentication
- **Voiceprint**: Built from 2+ live phone captures, stored as immutable Neo4j versions with per-clip sample nodes and a current active head (ECAPA-TDNN 192-dim)
- **2025 dashcam data**: Confirmed to be a **different speaker** (scores 0.28 vs live voice at 0.88+)
- **Reference**: 10s phone capture scoring 0.97 against voiceprint
- **Threshold**: 0.60 (adjusted down from 0.75 for phone mic)
- **Registry**: Neo4j primary, SQLite compatibility mirror at `/data/runs/results.sqlite`
- **Search strategy**: active head first, then historical candidate search across version/sample embeddings when the primary match is weak or rejected

### UI (Capture Page — `GET /`)
- **Agent Mode**: Record → Verify Voice → Enroll Voice → Save Capture
- Auth result card with large score percentage + accepted/rejected badge
- Enroll button disabled until verify succeeds
- Graph status pill, capture counter, mobile-responsive layout

### TTS Backend
- **OpenVoice v2** (primary) — working, ~4.7s per utterance on CPU
- **Coqui XTTS** (fallback) — patched for PyTorch 2.12 compat, working

### Endpoints
| Route | Method | Purpose |
|-------|--------|---------|
| `/` | GET | Capture page (full UI) |
| `/healthz` | GET | Liveness only (no filesystem/DB work) |
| `/readyz` | GET | Readiness: 200 + `ok:true` when core local work is possible, 503 + `blocking_failures` otherwise; gates the container healthcheck |
| `/status` | GET | Full runtime status |
| `/memory-graph/status` | GET | Neo4j connection status |
| `/events` | GET/WS | Event stream |
| `/intent` | POST | Classify transcript |
| `/voice-chat` | POST | Classify + LLM response |
| `/capture` | POST | Save audio + transcript to disk + Neo4j |
| `/auth/verify` | POST | Test audio against voiceprint |
| `/session/status` | GET | Server-authoritative trusted voice session (`trusted` + `reason`, always 200, `no-store`) |
| `/session/clear` | POST | Forget a trusted voice session (device identity, the whole `(user, session)` pair, or `all=true`) |
| `/voiceprints/enroll` | POST | Add audio sample to voiceprint |
| `/voiceprints/train-neo4j` | POST | Train from Neo4j audio paths |
| `/voiceprints/status` | GET | Enrolled speakers list |
| `/meeting/process` | POST | Diarize + transcribe + summarize meeting audio (429 `meeting_queue_full` when saturated) |
| `/meeting/status/{task_id}` | GET | Durable task state for one meeting job (incl. `cancel_requested`) |
| `/meeting/tasks` | GET | Task retention view + live meeting-queue depth |
| `/meeting/cancel` | POST | Cancel a queued (settled here, 200) or running (stopped at its next checkpoint, 202) meeting task; 404 unknown / 409 already terminal; rate limited 30/min |
| `/meeting/ws/{task_id}` | WS | `meeting_progress` / `meeting_speakers` / `meeting_segment` stream for one task |
| `/meeting/live-diarize` | WS | Streaming PCM16 diarization, per-segment speaker labels |
| `/meeting/history` | GET | List past meetings from Neo4j |
| `/meeting/history/{id}` | GET | Get single meeting with segments |
| `/dispatch/to-assistx` | POST | Send voice event to auto-assist |
| `/dispatch/status` | GET | assistx connectivity check |
| `/ws` | WS | Real-time audio streaming (STT → Auth → LLM → TTS) |

### Data
- **Training clips**: 208 high-similarity 2025 clips (now separate speaker) + 2+ live phone captures
- **Neo4j memory graph**: VoiceIdentity, Voiceprint, VoiceTrainingSample, VoiceCapture nodes
- **Captures**: Saved to `/captures/` (bind-mounted to NAS) + Neo4j

---

## Roadmap

### Phase 1: Live Voice Enrollment ✅
- [x] Build voiceprint from user's phone captures
- [x] `POST /auth/verify` endpoint
- [x] `POST /voiceprints/enroll` endpoint  
- [x] Verify/Enroll buttons in UI
- [x] Auth result card with score + accepted/rejected

### Phase 2: UI/UX Polish ✅
- [x] Split page into Voice Auth + Capture sections
- [x] Auth result card with large score display
- [x] Enroll button only after successful verify
- [x] CSS state classes for auth pill (pass/fail/enrolling/idle)
- [x] Button variants, mobile-responsive layout
- [x] Capture counter persisted in localStorage

### Phase 3: Meeting Mode ✅
**Goal**: Process long-form multi-speaker audio (meetings, conversations) — diarize, transcribe, identify speakers, summarize.

**Approach**: SpeechBrain ECAPA-TDNN + Silero-VAD + sklearn clustering + faster-whisper per-segment.

**Implementation**:
- [x] `auth/diarization.py` — diarization module (Silero-VAD, ECAPA-TDNN, AgglomerativeClustering)
- [x] `POST /meeting/process` — upload + diarize + transcribe + summarize + Neo4j save
- [x] Three-mode toggle (Agent / Meeting / Dispatch) in UI
- [x] Meeting results view (timeline, transcripts, summary, download)
- [x] Speaker identification against enrolled voiceprints
- [x] LLM summarization of meeting transcript
- [x] Neo4j Meeting+MeetingSegment graph storage
- [x] Meeting history browse (`GET /meeting/history`, `GET /meeting/history/{id}`)
- [x] Per-segment transcript download button

### Phase 4: Dispatch Mode ✅
**Goal**: Bridge voice events to auto-assist for automated follow-up actions.

**Implementation**:
- [x] Dispatch Hub UI tab with send-to-assistx button
- [x] `POST /dispatch/to-assistx` — HMAC-signed voice events to assistx server
- [x] `GET /dispatch/status` — assistx connectivity check
- [x] Auto-dispatch toggle (localStorage persistence)
- [x] Dispatch voice_auth events on verify, meeting_transcript events on summarize

### Phase 5: Async & Progress ✅
- [x] Background task processing for long meetings (return task ID, poll for result)
- [x] Progress events via EventBus + `GET /meeting/status/{task_id}` polling
- [x] UI polls every 1.5s, updates progress bar + step text
- [x] WebSocket progress events during meeting processing (`WS /meeting/ws/{task_id}`
      streams `meeting_progress` / `meeting_speakers` / `meeting_segment`; UI is
      websocket-first with the 1.5s poll as fallback, `/meeting/status/{task_id}`
      contract unchanged)
- [x] Live diarization over WebSocket (`WS /meeting/live-diarize` streams PCM16
      chunks and returns per-segment speaker labels; `auth/live_diarization.py`)

### Phase 5b: Meeting Task Durability ✅ (2026-10-02)
Reliability plan §2 / P1.1 — task state is bounded and survives restarts.

- [x] Task metadata persisted to SQLite (`server/meeting_task_store.py`, `meeting_tasks`
      table in `results.sqlite`; runtime task_state, not meeting memory)
- [x] Retention bounded on two axes: sliding TTL (`runtime.meeting_task_ttl_hours`,
      default 24h) and max retained count (`runtime.meeting_task_max_retained`,
      default 200). Pruning drops expired rows then the oldest *terminal* rows, so a
      long meeting is never evicted by unrelated churn
- [x] Restart recovery: any task still `queued`/`processing` from a dead process is
      marked `interrupted` at startup (with the reason on the record) and its staged
      upload is deleted, so nothing is left pending forever
- [x] Uploads streamed to disk with size limits *before* the task row is created, so a
      rejected or oversized upload never allocates a task or buffers in memory
- [x] UI recovers by task id after a refresh: the id is kept in `localStorage`, and both
      consoles re-attach on open (`resumeMeetingTask`). Any settled status — including
      `interrupted` — ends the watch instead of polling forever
- [x] `/meeting/ws/{task_id}` answers a client that attaches to an already-settled task
      from the durable record and disconnects, rather than holding the socket open on
      keepalives for a task that can no longer progress

### Phase 5c: Bounded Meeting Worker Queue ✅ (2026-10-03)
Reliability plan §2 / P1.2 — admission control, so a burst of uploads cannot exhaust CPU/RAM.

- [x] `MeetingJobQueue` (`server/app.py`) replaces the bare `asyncio.create_task` per upload:
      at most `runtime.meeting_max_concurrency` (default **1**) meetings run and at most
      `runtime.meeting_max_queue` (default **2**) wait, FIFO. Serial by default because a
      meeting holds its decoded clip as float32 PCM (~0.9 GB at the 4h policy ceiling) and
      diarization + whisper is CPU work on a CPU-only 2-thread box; a queued job holds only
      its staged upload, so a small waiting room is cheap
- [x] Saturated `/meeting/process` answers **429** with `Retry-After`
      (`SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS`, default 30s) and the rate limiter's body
      shape (`error: meeting_queue_full`). Nothing is silently queued
- [x] The queue is checked before the body is staged *and* again after the upload finishes
      (streaming a 500 MB meeting can outlast the queue). Either rejection deletes the staged
      file and creates no task row, so a refused request leaks no disk and no eternal
      "processing" record
- [x] Slots cannot leak: every job returns its slot from a `finally` (success, pipeline error,
      crash outside the pipeline handlers, cancellation); a closed loop drops the job and
      returns the slot; shutdown cancels running jobs and drops queued ones
- [x] A crashed worker's record is settled by the existing restart recovery, which runs at app
      construction — so the abandoned row cannot hold admission capacity forever. Admission also
      counts the shared task table, which bounds sibling worker processes (exact per process;
      divide the budget across workers)
- [x] Observable in `/status` (`meeting_queue`), `/readyz` (`checks.meeting_queue`, informational
      and never a gate) and `/meeting/tasks` (`queue`): limits, in-flight depth, queued depth,
      `accepting`/`saturated`, and cumulative `started`/`rejected`
- [x] Both meeting views render that depth and those limits from the one `/status` answer the
      shared status loop already reads (`#meetingQueue`, no second poll), and stamp the same
      saturation onto the Process control so a full queue is visible *before* an upload rather
      than only after a 429. A warning, not a lock: the depth is a snapshot, so the server's 429
      stays the authority
- [x] User-facing cancel: `POST /meeting/cancel` (`{"task_id": "..."}`). **Queued** → dropped from
      the waiting room, depth freed, staged upload deleted, record settled `interrupted`/`cancelled`
      in the same request (200). **Running** → the durable `cancel_requested` flag stops the pipeline
      at its next checkpoint (202 — "asked", not "stopped"). Unknown → 404; already terminal → 409
      with the record so a client can settle from the answer; still-live repeat → 202; rate limited
      (30/min) like the other meeting POSTs. `cancelled` is a third terminal step on
      `WS /meeting/ws/{task_id}`, and both UIs settle from it (and from the 1.5s poll fallback)
- [ ] Cancelling cannot interrupt a worker thread that is already inside `asyncio.to_thread`: the
      stage finishes and the cancel lands at the next checkpoint (one segment of transcription).
      Deliberately *not* an `asyncio.Task.cancel()`, which would unwind the coroutine while the
      thread kept running — a half-finished stage could still write to Neo4j or to the staged file
      this process is about to delete, behind a record that already claims "cancelled". A stage
      that had already written to the graph is not rolled back
- [ ] Cancelling a meeting owned by another worker process is honoured through the shared task
      table, but takes effect when *that* process reaches its next checkpoint; a queued meeting in
      another process's waiting room is only dropped when it is promoted and finds the flag

### Phase 6: Multi-Microphone Robustness ✅
- [x] `voiceprint_devices` SQLite table (per-device embeddings)
- [x] Enroll with device_id parameter (stores device-specific voiceprint)
- [x] Verify iterates all device entries, returns best match + device_id
- [x] UI: device label input, matched device in auth result, devices in speaker list
- [x] Delete device endpoint + UI
- [x] Evaluate cross-mic verification accuracy — harness landed
      (`voice-agent/src/voice_agent/auth/verification_eval.py` +
      `voice-agent/scripts/eval_cross_mic_accuracy.py`, doc in
      `voice-agent/docs/cross_mic_verification_eval.md`). **Measured numbers still
      missing: no labelled multi-device corpus exists in-repo yet**, so the harness has
      only been exercised on synthetic embeddings.
- [ ] Run the harness on a real labelled multi-device corpus (needs ≥3 clips of the
      owner per enrolled device + impostor clips; see the doc for the manifest format)

### Phase 7: Neo4j Voiceprint Lineage + Candidate Search
- [x] Store immutable voiceprint versions in Neo4j
- [x] Store per-clip voice sample embeddings in Neo4j
- [x] Preserve version lineage with `DERIVED_FROM`
- [x] Surface graph write-readiness in `/status`
- [x] Add Neo4j vector search on `VoiceprintVersion.embedding`
- [x] Add Neo4j vector search on `VoiceprintSample.embedding`
- [x] Return top-k candidate voiceprint versions for verification fallback
- [x] Compare current head vs historical candidates and choose best explanation
- [x] Add UI output for candidate alternatives and fallback reason

### Phase 8: Real-World Testing
Run everything through one entrypoint:
`python scripts/phase8_validation.py --out-dir ../reports/phase8` (runbook:
`voice-agent/docs/phase8_real_world_validation.md`). It runs each item for real
when its prerequisites exist and otherwise reports `skipped` with the exact
blocker — it never substitutes a placeholder number, and a synthetic/stub run is
always flagged `phase8_evidence: false`.

- [ ] End-to-end WebSocket session with live auth
      (`phase8_validation.py --item ws-auth`; currently `skipped`: no real
      ECAPA-TDNN/STT backend, no real held-out reference clip, no passphrase set.
      The plumbing was exercised on a scratch server and returned the stub STT
      transcript `hello world`, which is explicitly *not* evidence.)
- [ ] Meeting mode with actual multi-speaker audio
      (`--item meeting`; currently `failed` on this host: `ffmpeg` is not
      installed and no real multi-speaker fixture exists. The route shells out to
      ffmpeg for the upload conversion, but with the default
      `runtime.audio_conversion_enabled=true` a missing ffmpeg is a **blocking**
      `/readyz` check, so readiness does now fail before this route is reached —
      the "green `/readyz` but the conversion dies anyway" gap is closed. With
      conversion disabled the route refuses non-wav uploads with a 503 and the
      worker decodes wav in process.)
- [ ] TTS quality evaluation with live voice reference
      (`scripts/tts_quality_eval.py`; currently `skipped`: the configured backend
      resolves to `FallbackTTS`, a 440 Hz tone placeholder. WER (real Levenshtein),
      ECAPA identity similarity and spectral distance are implemented; MOS stays
      `PLACEHOLDER - requires a human listening panel` until people listen.)
- [ ] Test dispatch hub with real assistx instance
      (`scripts/dispatch_live_probe.py`; currently `skipped`:
      `ASSISTX_VOICE_WEBHOOK_BASE_URL` unset and the built-in default
      `http://host.docker.internal:8000` does not resolve on the host)
- [ ] Verify fallback candidate search against held-out clips
      (`scripts/eval_fallback_candidate_search.py`; currently `skipped`: no
      `NEO4J_PASSWORD` and no ECAPA embeddings. **The harness previously did not
      exist at all** — `eval_cross_mic_accuracy.py` drops the Neo4j password, so
      `fallback_used` was always false there.)

**Dashcam guard.** The 2025 dashcam corpus is a *known different speaker* and may
only ever be used as an impostor/negative set. The fallback evaluator exits 2
rather than computing a same-speaker score from a manifest that mislabels it.

### Phase 9: UI Polish
- [x] Speaker timeline visualization (color-coded horizontal bar)
- [x] Speaker filter buttons (click to isolate one speaker)
- [x] Per-speaker color coding on segment borders
- [x] Delete device from speaker management UI
- [x] Delete meeting from history UI
- [x] Debug event log panel (collapsible, auto-refresh every 5s)

### Phase 10: STT Infrastructure
- [x] faster-whisper + torch + ctranslate2 installed in container
- [x] Docker `INSTALL_VOICE_INSIGHT_DEPS=1` enabled in docker-compose.yml
- [x] Real STT verified (training clip transcribed correctly)
- [x] WebSocket pipeline verified end-to-end

---

## Key Files

| File | Purpose |
|------|---------|
| `voice-agent/src/voice_agent/server/app.py` | FastAPI app, all routes, full UI (inline HTML+CSS+JS) |
| `voice-agent/src/voice_agent/auth/verify.py` | Speaker verification (cosine similarity) |
| `voice-agent/src/voice_agent/auth/enroll.py` | Voice enrollment from WAV files |
| `voice-agent/src/voice_agent/auth/registry.py` | SQLite voiceprint registry |
| `voice-agent/src/voice_agent/auth/speaker_embedder.py` | ECAPA-TDNN embedding |
| `voice-agent/src/voice_agent/auth/diarization.py` | Speaker diarization via embedding + clustering |
| `voice-agent/src/voice_agent/auth/live_diarization.py` | Incremental (streaming) diarization for the `/meeting/live-diarize` WS |
| `voice-agent/src/voice_agent/server/meeting_task_store.py` | Durable SQLite store behind `GET /meeting/status/{task_id}` |
| `voice-agent/src/voice_agent/server/readiness.py` | `build_readiness_report` behind `/readyz` (blocking vs degraded checks, cached Neo4j write probe) |
| `voice-agent/src/voice_agent/server/upload_limits.py` | The one upload policy: `UploadPolicy`, `UPLOAD_ROUTE_POLICIES`, `stream_upload_to_path` |
| `voice-agent/src/voice_agent/server/trusted_sessions.py` | `TrustedSessionStore` behind `/session/status` + `/session/clear` |
| `voice-agent/src/voice_agent/server/templates/index.html` | The console SPA (served at `/`, not inline in `app.py`) |
| `voice-agent/src/voice_agent/server/static/sophia-status.js` | The one shared status layer for both UIs: state pill, failure log, backoff, refresh loop |
| `voice-agent/src/voice_agent/server/static/sophia-trust.js` | The one shared trusted-session client: server-first `/session/status`, local+server forget |
| `voice-agent/src/voice_agent/tts/openvoice_tts.py` | OpenVoice v2 TTS backend |
| `voice-agent/src/voice_agent/tts/coqui_tts.py` | Coqui XTTS fallback backend |
| `voice-agent/src/voice_agent/server/pipelines.py` | STT → Auth → LLM → TTS pipeline |
| `voice-agent/configs/container.yaml` | Runtime config |
| `voice-agent/configs/dev.yaml` | Dev config |
| `voice-agent/configs/voice_insight.yaml` | Voice insight pipeline config |
| `voice-agent/scripts/voice_insight.py` | Offline voice insight tools |
| `voice-agent/scripts/eval_cross_mic_accuracy.py` | Cross-mic speaker-verification accuracy harness |
| `voice-agent/src/voice_agent/auth/verification_eval.py` | Eval harness maths (confusion/ROC/EER/threshold sweep) |
| `voice-agent/scripts/test_e2e.py` | End-to-end WebSocket test |

## Infrastructure

- **Container**: `voice-agent-sophia-voice-1` (CPU only, 2 threads)
- **Port**: 8765 (WebSocket + HTTP)
- **Captures**: `/captures/` → bind-mounted to NAS `audio/sophia-captures`
- **Artifacts**: `/data/runs/` (events, SQLite registry, TTS output)
- **Voice data**: `/data/voice-insight/` (fingerprints, training clips, reference)
- **SSD staging**: `/mnt/S/sophia-ingest/` (NAS audio staged for processing)
- **Neo4j**: `bolt://host.docker.internal:7687` (memory database)

---

## Phase 11: Console Overhaul (UI/UX + Auth + Realtime AssistX) ✅

**Goal**: An intuitive, robust console that gates access, streams realtime answers from the
AssistX auto-router (small model), and automatically turns requests into tasks ingested into AssistX.

### Authentication logic
- A signed session gate replaces the open page. `POST /auth/login` validates a passphrase
  (`SOPHIA_APP_PASSWORD`, falls back to `SOPHIA_OWNER_OVERRIDE_TOKEN`) and issues an HMAC-signed,
  httpOnly, `SameSite=Strict` session cookie (`sophia_session`, 12h TTL).
- `GET /auth/session` reports auth state; `POST /auth/logout` clears the cookie.
- `require_session` (in `auth_session.py`) protects `/api/chat/stream`; unauthenticated calls get 401.
- The console shell checks `/auth/session` on load and shows a login card when unauthenticated.
- Voice identity remains available as an in-console "voice check" (mic → `POST /auth/verify`)
  surfacing the match score — layered on top of the session gate, not instead of it.

### Realtime responses from the AssistX auto-router
- `Assistant` (`server/assistant.py`) selects the LLM provider: the configured intent/auto-router
  endpoint (`SOPHIA_INTENT_BASE_URL` + `SOPHIA_INTENT_MODEL`, a small model is sufficient) when set,
  else the main provider, else a `MockProvider`.
- `OpenAICompatProvider.stream_complete` does OpenAI-compatible SSE (`stream:true`) token streaming.
- `POST /api/chat/stream` returns `text/event-stream` SSE. Events:
  `token` (realtime text delta), `tasks` (extracted task list), `ingested` (AssistX dispatch results),
  `error`, `done`. The UI renders tokens live with a typing caret.

### Automatic task assignment + AssistX ingestion
- After each reply, the small model extracts a JSON task list from the conversation
  (`Assistant.extract_tasks`) — title, description, priority, due, assignee.
- Each task is wrapped as a `task_created` event via `build_voice_event` and posted to AssistX
  (`dispatch_to_assistx`, HMAC/Basic-auth signed) — `Assistant.ingest_tasks`.
- The console "Task Inbox → AssistX" panel shows each task's lifecycle: `extracted → ingested ✓`
  (with AssistX `task_id`) or `failed` (with reason). No manual dispatch button required.

### Robustness
- Graceful degradation: with no LLM configured the assistant streams a mock; with no AssistX secret
  configured, ingestion reports the honest `failed` state rather than silently dropping tasks.
- Error toasts, disabled-send-while-streaming, Enter-to-send, auto-scroll, mobile-responsive layout,
  and a collapsible task inbox on small screens.
- All AssistX signing/dispatch logic is centralized in `server/assistx_dispatch.py` and reused by both
  the legacy `/dispatch/to-assistx` route and the new assistant.

### New endpoints & files
| Route | Purpose |
|-------|---------|
| `GET /` | New console SPA (login gate + streaming chat + task inbox) |
| `GET /legacy` | Previous capture/meeting/dispatch UI |
| `GET /auth/session` | Auth state |
| `POST /auth/login` | Passphrase → session cookie |
| `POST /auth/logout` | Clear session |
| `POST /api/chat/stream` | SSE realtime assistant + auto task ingestion |

| File | Purpose |
|------|---------|
| `server/console_ui.py` | `CONSOLE_PAGE` SPA template |
| `server/auth_session.py` | Signed session token + `require_session` |
| `server/assistx_dispatch.py` | Shared AssistX event builder + signed HTTP dispatch |
| `server/assistant.py` | Realtime reply, task extraction, AssistX ingestion |
| `llm/openai_compat_provider.py` | Added `stream_complete` (SSE) |
| `auth/voiceprint_graph.py` | `link_identity_to_global_speakers` + `get_identity_linkage` (global Speaker linking) |

### Voice authentication: override-as-training + global speaker linking
- Voice auth (`POST /auth/verify`) runs first. Below threshold → rejected, but the **Override & retrain**
  action stays available in the console identity strip.
- Override (owner key) calls `POST /voiceprints/owner-override-enroll`, which **auto-includes the clip**
  (`append=True`) and **retrains the speaker embedding** (mean of all enrolled samples); the console then
  re-verifies to show the improved score — the continuous-improvement loop for the owner voiceprint.
- Every identity-scope enrollment links the trained embedding into the **global Neo4j `Speaker` pool**
  (`VoiceprintGraphStore.link_identity_to_global_speakers`): it seeds/updates the owner's `Speaker` node with
  the embedding and `(VoiceIdentity)-[:IS_SPEAKER]->(Speaker)`. If another global `Speaker` already carries a
  matching embedding (>= `global_speaker_link_threshold`, default 0.85), it cross-links instead — the
  foundation for linking the owner to the rest of the global speakers.
- `GET /voiceprints/linkage` reports linked global speakers; `POST /voiceprints/link-speakers` forces a re-link.
- Config/env: `auth.global_speaker_link_enabled` (true), `auth.global_speaker_link_threshold` (0.85),
  `SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED` / `SOPHIA_GLOBAL_SPEAKER_LINK_THRESHOLD`.

## Phase 12: Console Coherence, Hardening & Parity (2026-07-14)

**Goal**: Bring the new console to production quality — secure defaults, honest status, abuse
protection, feature parity with the legacy UI, and offline resilience.

### Secure-default warnings
- `create_app` logs a clear warning when `SOPHIA_SESSION_SECRET` (insecure default session secret) or
  `SOPHIA_APP_PASSWORD` (default `'sophia'`) is unset, so the service is never silently deployed insecure.

### Honest model status
- `Assistant.configured` (true when a real `OpenAICompatProvider` is selected) and `Assistant.model_label`
  are exposed under `/status` → `llm.assistant_configured` / `llm.assistant_model`, so the console pill
  shows `model: mock (no LLM configured)` instead of pretending an auto-router is connected.

### Abuse protection (rate limiting)
- `server/rate_limits.py` `InMemoryRateLimiter` is installed in `create_app`. Rules: `/auth/login`
  (10 req / 60s) and `/api/chat/stream` (30 req / 60s). The 11th login within a minute returns 429.

### Feature parity with the legacy UI
- The console is now a tabbed SPA covering every legacy capability:
  - **Chat**: streaming AssistX auto-router + auto task ingestion.
  - **Voice**: live voice check (`/auth/verify`), owner override & retrain
    (`/voiceprints/owner-override-enroll`), and a **Voiceprint Health** + **Global Speaker Linkage**
    panel polling `/voiceprints/status` and `/voiceprints/linkage`.
  - **Meetings**: upload → process → transcript/summary → dispatch (parity with legacy meeting mode).
  - **Dispatch**: manual event send + AssistX trace polling (`/dispatch/trace/<id>`) for full visibility.
- A live `WebSocket` (`/events`) drives the `liveDot` and event feed; AssistX traces poll automatically
  when a task is ingested, mirroring the legacy dispatch visibility.

### Offline-first resilience
- The console tracks connectivity via `navigator.onLine` and `online`/`offline` events (a `net:` pill in
  the top bar). Failed chat messages and voice checks are **queued** and automatically retried when the
  connection returns, so brief disconnects never lose an action.

### Tests
- `tests/test_console_overhaul.py`: login flow + cookie, 401 on unauth chat, SSE token/tasks/ingested
  shape, honest `/status` model reporting, graceful `/voiceprints/linkage` without Neo4j, and console +
  legacy homepage render. Full suite: 40 passed, 11 skipped (Neo4j-dependent).

## Phase 13: Longer-Term Voice Hardening — Adaptive Thresholds & Live Global-Speaker Linkage (2026-07-14)

**Goal**: Make voice auth robust across devices and turn the global-speaker linking (previously a
no-op without a configured graph) into a live, backfillable capability.

### Adaptive per-device threshold
- New `AuthConfig` fields: `adaptive_threshold_enabled` (true), `adaptive_threshold_min` (0.6),
  `adaptive_threshold_max` (1.0), `adaptive_threshold_alpha` (0.1, EMA rate), `adaptive_threshold_margin`
  (0.05). Env overrides: `SOPHIA_ADAPTIVE_THRESHOLD_*`.
- A `device_calibration` table in the voiceprint SQLite store records an EMA of accepted/rejected match
  scores per device (`util/db.py`), surfaced via `VoiceprintRegistry.record_device_outcome` /
  `fetch_device_calibration`.
- `verify.py` computes an **effective threshold per device**: `clamp(accepted_mean − margin, max(rejected_mean
  + margin, min), max)`. Genuine accepts on a good mic lower the bar (fewer false rejects); noisy devices
  tighten it. The chosen threshold and calibration are returned in the verify payload (`threshold_used`,
  `adaptive_threshold`, `device_calibration`) and shown in the console Voiceprint Health panel.
- Thresholds recorded after every verify so the system self-calibrates across devices over time.

### Live global-speaker linkage + backfill
- `VoiceprintGraphStore.link_identity_to_global_speakers` now **MERGEs** the `VoiceIdentity` (works for
  fresh identities, not just pre-enrolled ones) and writes the trained 192-dim embedding onto the global
  `Speaker` node, populating `speaker_embedding_idx`.
- New `link_global_speaker_by_label`: bridges the owner's `VoiceIdentity` to a global `GlobalSpeaker`
  whose `display_label` matches the user_id (e.g. `scott` → `GlobalSpeaker` "Scott") and writes the
  embedding there, so fleet diarization/linkage resolves to the same persona. Verified live: a `Speaker`
  node for `scott` was created with a 192-dim embedding and linked to `GlobalSpeaker` "Scott".
- New `backfill_global_speaker_embeddings`: re-runs linking for every enrolled identity so the vector
  index and global bridges stay current after a fresh DB / schema change / enabling linkage.
- New endpoint `POST /voiceprints/backfill-global-speakers` (owner-key protected) + console
  "Backfill global speakers" button, and `scripts/backfill_global_speaker_embeddings.py` CLI.

### Tests
- `tests/test_longer_term_voice.py`: adaptive-threshold math (disabled / no-calibration / lower-for-easy
  device / floor + rejected-score guard), device-calibration persistence in SQLite, and a Neo4j-gated
  live test for linking + backfill (skipped when `NEO4J_PASSWORD` is unset).
- Full suite: 47 passed, 12 skipped (Neo4j-dependent / offline).

### Deployment fixes (made it actually run)
- **Database-selection resilience**: `VoiceprintGraphStore._resolve_database` now falls back to an
  existing database (`neo4j`, then first non-system DB) when the configured one is missing, so the
  voiceprint graph works without manual tuning. The deployment's `NEO4J_DATABASE` was switched from the
  empty `assistx` DB to `neo4j`, where the speaker data (`GlobalSpeaker` "Scott", `scott`'s
  `VoiceIdentity`) actually lives — required for global-speaker linkage to resolve.
- **Neo4j temporal serialization bug**: `/voiceprints/linkage` and `/voiceprints/status` returned HTTP 500
  because `neo4j.time.DateTime` (`linked_at`/`created_at`) is not JSON-serializable. Added `_neo4j_json`
  / `_jsonable` converters so graph results are safe to return (verified: no more 500s).
- Added `configs/local.yaml` (points at `bolt://localhost:7687`, DB `neo4j`) for quick local runs, and
  rebuilt/restarted the `sophia-voice` container so the new console + live linkage are deployed on :8765.

## Phase 14: Readiness Gate + Container Healthcheck (2026-10-02)

**Goal**: close RELIABILITY_HARDENING_PLAN item 3 / P0.4 — make `/readyz` strict enough to gate the
container, then point the container healthcheck at it.

### `/readyz` is now real
- `server/readiness.py` was dead code (never called, excluded from coverage): the route only stat-ed
  the artifacts directory. `GET /readyz` now returns `build_readiness_report(config)` — HTTP 200 when
  core local work is possible, HTTP 503 with `blocking_failures` when it is not.
- **Blocking checks**: `artifacts_dir` (exists + writable, free bytes reported), `capture_dir`
  (self-creating), `voiceprint_registry` (`results.sqlite` exists, opens read-only, passes
  `PRAGMA quick_check`, carries `events`/`voiceprints`/`voiceprint_devices`/`device_calibration`/
  `task_outbox`/`meeting_tasks`/`pending_graph_writes`), `ffmpeg` (while upload conversion is on),
  `protocol`, `model_config` (STT model size known or a path, sample rate/chunk positive,
  `auth.threshold` in (0, 1], VAD/max-memory sanity).
- **Degraded-only checks** (listed in `degraded`, never flip `ok`): `memory_graph`, `providers`,
  `stt_engine`, `relay_store`, `owner_override`.
- The old probe wrote a `readiness_probe` table into the live registry DB on every call; it is now
  read-only with the integrity verdict memoised per (size, mtime). Warm report ≈ 0.5ms.

### Neo4j write readiness without latency, without gating
- `Neo4jWriteProbe` verifies write access with a self-deleting probe node, on a background thread at
  most once per 60s with a 2s connect/transaction timeout. `/readyz` and `/status` only read the
  cached snapshot (`probed`, `checked_at_ms`, `age_ms`, `latency_ms`, `write_ready`, `write_reason`),
  so neither endpoint pays network latency.
- A graph outage yields `status: "degraded"`, `ok: true` — capture/verify keep working and failed
  graph writes queue in the graph outbox (RELIABILITY_HARDENING_PLAN §7).

### Deployment
- `docker-compose.yml` and the image `HEALTHCHECK` now probe `/readyz` (was `/healthz`) with
  `start_period` (60s / 90s) so cold starts do not flap the container.
- `graph-outbox-worker` and `voiceprint-reconcile-worker` set `healthcheck: disable: true`; they run
  no HTTP server, so the inherited image healthcheck could only ever report unhealthy.
- New `runtime.audio_conversion_enabled` (env `SOPHIA_AUDIO_CONVERSION_ENABLED`) downgrades the ffmpeg
  check from blocking to informational for wav-only deployments. `SOPHIA_ALLOW_HF_DOWNLOADS` and
  `SOPHIA_MAX_MEMORY_GB` are now honoured by `load_config` too.

### Tests
- `tests/test_readiness.py` (22 cases): check matrix, blocking set, 503 on missing/corrupt/incomplete
  registry, artifacts dir gone or a file, invalid protocol, invalid model config, ffmpeg present /
  absent / conversion disabled, providers and owner-override degrading without failing, graph probe
  failure never blocking, probe skipped without a password, no secret leakage, registry DB never
  mutated, `/healthz` still green when the artifacts dir is deleted, and compose/Dockerfile
  healthcheck assertions.
- Full suite: 271 passed, 2 skipped.

### Still open
- Compose still ships the single `docker-compose.yml` for both local dev and an exposed deployment;
  there is no separated production profile (P2.3).
- No `GET /metrics` endpoint; counters exist only as fields on `/status`, `/readyz` and `/meeting/tasks`
  (P2.2).
- The legacy capture page is still an inline template in `server/app.py`, so `app.py` is not yet
  route/service code only (P2.1).

Both items this section used to list as open — server-side trusted sessions and the compose owner-override
defaults — closed in Phase 15.

## Phase 15: Upload Policy, Trusted Sessions & Secrets Fail-Fast (2026-10-02 → 2026-10-03)

**Goal**: close the rest of the reliability plan's P0 items — one upload policy for every file route,
server-authoritative voice trust end to end, and a compose file that refuses to render insecurely.
Reliability plan §5 / P0.3, §1 + P0.1, and §4 / P0.2.

### Shared upload policy
- `server/upload_limits.py` is the single policy module: `UploadPolicy` (bytes, suffixes, content-type
  prefixes, min/max duration), `stream_upload_to_path` (chunked write that stops at the cap and unlinks
  the partial file on *every* failure path), and `AudioConversionError` carrying bounded, path-free
  ffmpeg stderr.
- `UPLOAD_ROUTE_POLICIES` maps each file-accepting route to its policy, and `install_upload_size_guard`
  rejects an oversized body from its `Content-Length` *before* multipart parsing spools it to disk. The
  streaming cap remains the authority.
- Every file-accepting route is covered — `/auth/verify` and `/auth/voice-login` (15 MB, 0.25–60 s),
  `/capture` (50 MB, up to 30 min), `/voiceprints/enroll` and `/voiceprints/owner-override-enroll`
  (50 MB, 2–30 s), `/meeting/process` (500 MB, 1 s–4 h) — plus the two websocket audio ingest paths
  (`/ws` `audio_chunk`, `/meeting/live-diarize`, 50 MB each, closing 1009 over budget). 413 too large,
  415 unsupported, 400 empty, 422 outside the duration bounds.
- `tests/test_upload_policy_routes.py` derives the route list **from the app itself**, so a new
  file-accepting route cannot arrive unguarded.
- `runtime.audio_conversion_enabled=false` downgrades the readiness ffmpeg check to informational and
  every conversion path honours the gate: a 503 naming the env var, or an in-process wav decode.

### Trusted voice sessions, end to end (P0.1)
- Server: `server/trusted_sessions.py` (`TrustedSessionStore`, `<artifacts_dir>/trusted_sessions.sqlite`),
  written by an accepted `/auth/verify` with optional `device_id` / `device_fingerprint`, plus
  `GET /session/status` and `POST /session/clear`. Wired at app construction; expired rows are swept
  there, so a restart cannot resurrect trust that timed out while it was down.
  Config: `auth.trusted_session_enabled` (true) and `auth.trusted_session_ttl_minutes` (**default 10**,
  env `SOPHIA_TRUSTED_SESSION_TTL_MINUTES`).
- Browser: `server/static/sophia-trust.js` (`SophiaTrust.createTrustedSession`) is the one client, loaded
  by **both** the console (`server/templates/index.html`) and the legacy page (inline `CAPTURE_PAGE` in
  `server/app.py`). It is server-first — the localStorage mirror is read only when `/session/status`
  cannot answer — and `Forget trusted session` clears localStorage *and* `/session/clear`, replaying the
  server clear through the shared backoff if the device is offline. Every request goes through the shared
  status hub (Phase 16 / hardening plan §6), so it owns no polling loop of its own.
- Server state stays authoritative: a stale local cache can never *add* trust, a `trusted: true` snapshot
  with no TTL fails closed, and a cached record is scoped to the `(user, session, device)` identity that
  wrote it.

### Secrets fail-fast (P0.2)
- `docker-compose.yml` requires `SOPHIA_ENROLLMENT_TOKEN`, `SOPHIA_SESSION_SECRET` and
  `SOPHIA_APP_PASSWORD` via `${VAR:?...}`, so a missing **or empty** secret is a startup error rather
  than an enabled-but-unkeyed service. Each has an insecure committed fallback otherwise.
- `SOPHIA_OWNER_OVERRIDE_ENABLED` now defaults to `false` (fail-closed). An explicit `ENABLED=true` with
  an empty token is deliberately not silently downgraded: it surfaces as `503` on the enroll endpoint, a
  hard CLI error, and a non-blocking `degraded` entry in `/readyz`.
- Genuinely optional secrets keep their `${VAR:-}` defaults, and the `*_FILE` variants remain available.
- `tests/test_compose_secrets_contract.py` locks the whole contract, including that no *other* variable
  may grow a `:?`. Bootstrap and rationale: `voice-agent/docs/SECRETS.md` and `voice-agent/README.md`.

### Not fixed by this phase
- The owner-override endpoint is rate-limited but still not audit-logged, and there is still no separated
  local-dev compose profile (P2.3).
- Neither served page can revoke *other* devices' trusted sessions; `POST /session/clear` can, but only
  from a hand-written request.

## Phase 16: One Shared Status Layer for Both UIs (2026-10-03)

**Goal**: kill the silent failure paths that made the app look frozen when a dependency was down, without
forking the two UIs. Reliability plan §6 / P1.3.

### What shipped
- `server/static/sophia-status.js` (`SophiaStatus.createStatusHub`) is the single status layer for **both**
  the console (`server/templates/index.html`) and the legacy page (inline `CAPTURE_PAGE` in
  `server/app.py`), served at `/static/sophia-status.js` and precached by `sw.js` (cache `sophia-shell-v2`).
- One visible state pill, one bounded failure log with repeat collapsing, one backoff schedule
  (1 s → ×2 → 30 s cap, ±25 % jitter), one `hub.start()`-driven `refreshTopStatus()` loop, and
  `hub.fetchJSON(path, { scope })` — which records an HTTP/network failure against the *owning* refresher
  scope (so that refresher's next success clears it) and re-throws to the caller.
- Sixteen previously silent paths were audited and fixed (16 rows tabulated in the hardening plan §6):
  bare `catch {}`s in `refreshEventLog` / `refreshStatus` / `refreshGraph` / `pollEvents`, a `boot()` that
  reported a dead server as "session expired", a `resumeMeetingTask()` that discarded the task handle on
  any transient error, delete paths where a failure looked like success, and top icons that were rendered
  once and never updated at all.
- User actions in both UIs now report `processing` while in flight, `auth needed` on 401/403, and
  `degraded` on failure, in addition to the inline label they always had.

### Tests
- `tests/test_ui_status_hardening.py`: both served pages load the same module; one loop per UI; every
  previously silent function asserted to have no empty `catch`; `node --check` on each served inline
  script; the shared module exercised in node (backoff schedule, failure → `degraded` + log row →
  recovery to `connected`, retry-then-give-up); endpoint paths/methods/payload keys pinned unchanged.
- `tests-ui/legacy-status.spec.ts` (Playwright, chromium + mobile-chrome) for the legacy state pill, a
  routed 503 landing in the diagnostics log with a degraded pill, and console parity.

### Not fixed by this phase
- The legacy page still shows its per-panel inline error text next to the control that failed; the shared
  pill and log are additive, not a replacement, so the two can disagree on screen.
- `pollTrace()` keeps its fixed 1.5 s × 5 loop (a trace-follow, not a dependency retry); it now records a
  give-up note instead of failing silently. WebSocket upgrade failures still fall back to fixed 1.5 s
  polling (a stream fallback, not a retry), now with the fallback logged.
- The console's `SW register failed` warning is still only a console warning.

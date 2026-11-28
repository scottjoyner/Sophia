# Sophia Reliability Hardening Plan

## Purpose

Sophia is moving from a useful local voice sidecar into a user-facing system. The current implementation already has the right core pieces: FastAPI HTTP/WebSocket service, voice auth, capture persistence, meeting processing, Neo4j integration, dispatch to AssistX, health endpoints, and a mobile-friendly UI. The next pass should focus on making the app predictable under browser refreshes, container restarts, bad audio inputs, network drops, and partial dependency outages.

This document defines the reliability work that should happen after the first UI auth-session refresh patch.

## Current Reliability Concerns

### 1. Client-side auth cache is useful but not enough — done, both halves (2026-10-02 / 2026-10-03)

The UI patch was meant to reduce repeated auto-verification by caching a short trusted browser session.
That improves UX, but on its own it is not reliable: production trust needs a server-side session model too.
Both halves have now shipped — the server store and endpoints on 2026-10-02 (P0.1), the shared browser
client on 2026-10-03.

Risks that were real:

- Browser localStorage could be stale, cleared, copied, or inconsistent across devices.
- The server did not expose a first-class `/session/status` contract.
- Auth state was not durable across server restarts except through voiceprint data.

Target behavior (all met):

- Browser can optimistically display cached auth.
- Server remains the source of truth for trusted session validity.
- Manual verify always re-checks voice and refreshes server/client session state.

Delivered contract:

- `TrustedSessionStore` (`server/trusted_sessions.py`) + `GET /session/status` + `POST /session/clear`,
  written by an accepted `/auth/verify`. See P0.1 for the server detail.
- `server/static/sophia-trust.js` (`SophiaTrust.createTrustedSession`) is the one browser mirror, shared by
  the console (`server/templates/index.html`) and the legacy page (inline `CAPTURE_PAGE` in
  `server/app.py`). It is **server-first**: the local cache is read only when `/session/status` cannot
  answer, and only as far as that cache's own TTL.
- The mirror is deliberately asymmetric, so a stale local entry can never *add* trust: a cached record is
  scoped to the `(user, session, device)` identity that wrote it, a trusted answer with no TTL fails
  closed, and a `Forget` writes a `trusted: false` tombstone while the server clear is still owed.
- `Forget trusted session` in both UIs clears localStorage **and** posts `/session/clear`. If the server is
  unreachable the local forget still lands immediately and the server clear is replayed through the shared
  hub backoff and again on the next status read, so a forget is never silently lost.
- Covered by `tests/test_trusted_session_endpoints.py`, `tests/test_ui_trusted_session_client.py`,
  `tests/test_ui_legacy_trust_and_queue_ux.py`, and the Playwright specs `tests-ui/trusted-session.spec.ts`
  / `tests-ui/legacy-trust-queue.spec.ts`.

Open on this section: nothing. The residual limit is a deployment one — a trusted session is only as
durable as the artifacts volume, because the store is a SQLite file sitting next to `results.sqlite`.

### 2. Meeting tasks were process-local only — addressed (2026-10-02)

`MeetingTaskManager` used to store task state in an in-memory dictionary. That is fine for
dev, but it is not reliable for long-running jobs. See P1.1 for what shipped; the unbounded
worker side of the same section closed with P1.2 (bounded meeting worker queue, 2026-10-03).

Risks that were real:

- Container restart lost all in-flight task status.
- Multiple workers would not share task state.
- Completed task records could accumulate without bound.
- Large uploads were read into memory before background processing began.

Delivered contract:

- Task metadata is persisted to SQLite (`meeting_tasks` in `results.sqlite`), so it
  survives restarts and is shared by every worker on the same artifacts volume.
- Retention is bounded by a sliding TTL plus a max retained count; pruning never evicts a
  live task.
- A task left in a non-terminal state by a dead process is reconciled at startup to
  `interrupted` rather than spinning forever, and its staged upload is reclaimed.
- `/meeting/process` streams the upload to disk under the shared upload policy *before* the
  task is created, so a rejected upload never buffers the whole file or leaves a task row.
- Both consoles remember the task id and re-attach on open, so a browser refresh (or a
  reconnect to a restarted server) recovers the task instead of stranding it.

### 3. Healthcheck only verifies liveness — done (2026-10-02)

Docker used to check `/healthz`, which only proves the HTTP process answers. It did not prove
artifacts, voice DB, model readiness, Neo4j write readiness, or LLM/dispatch dependency state.

Delivered contract:

- `/healthz`: process liveness only — no filesystem, DB, or subprocess work, so it stays green even
  when the artifacts volume is gone.
- `/readyz`: full readiness report from `voice_agent.server.readiness.build_readiness_report`.
  HTTP 200 with `"ok": true` when core local work is possible; HTTP 503 with `"ok": false` and
  `blocking_failures` otherwise (the container healthcheck uses `curl -fsS`, so the status code is
  what gates health).
- `/status`: full detail for UI/debug, now sharing the same Neo4j write-readiness snapshot.
- Docker healthcheck (`docker-compose.yml` and the image `HEALTHCHECK`) uses `/readyz` with a
  `--start-period` so cold starts do not flap the container as unhealthy.

Blocking checks (any failure ⇒ 503):

| Check | What it proves |
|-------|----------------|
| `artifacts_dir` | `/data/runs` exists, is a directory, and accepts a write (temp-file probe); reports free bytes |
| `capture_dir` | capture directory exists and is writable (created on demand if missing) |
| `voiceprint_registry` | `results.sqlite` exists, opens (read-only handle preferred), passes `PRAGMA quick_check`, and carries the required tables (`events`, `voiceprints`, `voiceprint_devices`, `device_calibration`, `task_outbox`, `meeting_tasks`, `pending_graph_writes`) |
| `ffmpeg` | `ffmpeg` is on `PATH` while upload conversion is enabled (webm/m4a/mp3/opus → wav) |
| `protocol` | `server.protocol` is one of `native_ws`, `hermes_overlay_v1` |
| `model_config` | STT model size is a known size or a path, sample rate/chunk/decode are positive, `auth.threshold` in (0, 1], VAD energy threshold ≥ 0, `runtime.max_memory_gb` > 0 |

Non-blocking, reported through `degraded` (never flip `ok`):

| Check | Why it cannot gate |
|-------|--------------------|
| `memory_graph` | Graph failure must not block capture/verify; failed writes queue in the graph outbox (§7) |
| `providers` | Unknown LLM/intent/TTS ids fall back to the local mock provider / fallback TTS |
| `stt_engine` | Missing faster-whisper falls back to the deterministic stub; local weights presence is informational only |
| `relay_store` | Relay plane is not core capture/verify work |
| `owner_override` | Owner override enabled with an empty token returns 503 on the enroll endpoint; core capture/verify still works |

### 4. Admin enrollment token should not be committed in compose — shipped as a compose fail-fast (2026-10-02)

The compose file used to pass admin/owner tokens straight through from the host
environment with an empty default, so `docker compose up` on a fresh checkout
produced an *enabled but unkeyed* owner-override endpoint and an anonymous
`/voiceprints/enroll`.

Delivered contract:

- `docker-compose.yml` requires `SOPHIA_ENROLLMENT_TOKEN`, `SOPHIA_SESSION_SECRET`,
  and `SOPHIA_APP_PASSWORD` via `${VAR:?message}`. Compose refuses to render the
  file when any of them is unset *or empty*, so a missing secret is a startup
  error rather than a silently-insecure service. Each has a committed insecure
  fallback (`insecure-dev-secret-change-me` cookie key, `sophia` passphrase) or,
  in the enrollment case, no gate at all.
- `SOPHIA_OWNER_OVERRIDE_ENABLED` now defaults to `false`, so the shipped default
  is fail-closed. The override token stays optional — it is an admin-only
  capability, and requiring it would tax dev bootstrap for no security gain.
  An explicit `ENABLED=true` with an empty token is deliberately *not* silently
  downgraded; it surfaces as `503` on the enroll endpoint, a hard error from the
  CLI, and a non-blocking `degraded` entry in `/readyz`.
- Genuinely optional secrets keep their `${VAR:-}` defaults
  (`ASSISTX_VOICE_WEBHOOK_SECRET`, `VOICE_WEBHOOK_SECRET`, `NEO4J_PASSWORD`),
  and the `*_FILE` variants stay available for file-mounted secrets.
- `tests/test_compose_secrets_contract.py` parses the compose file and asserts
  the required-variable set, that no other variable may grow a `:?`, that the
  optional defaults and the `/readyz` healthcheck (`start_period` included)
  survive, and that the owner-override runtime answers 503 / degrades readiness
  rather than 403-ing or blocking.
- Bootstrap: `cp .env.example .env`, fill the three `openssl rand -hex 32` values,
  verify with `docker compose config`. See `voice-agent/docs/SECRETS.md`.

Still open (unchanged by this work): the owner override endpoint is rate-limited
but not yet audit-logged, and there is no committed local-dev compose variant
separated from the exposed one.

### 5. Upload validation needs hard limits — done (2026-10-02)

Current upload endpoints accept audio and meeting files without an obvious shared upload policy.

Target behavior:

- Max file size by endpoint.
- Allowed content types/extensions.
- Minimum/maximum audio duration after decode.
- Clear 4xx errors for user mistakes.
- Temporary files always cleaned up.
- ffmpeg errors preserved in sanitized form for debug logs.

Delivered contract (see P0.3 for the per-route table):

- `server/upload_limits.py` is the single policy module: `UploadPolicy` (bytes, suffixes,
  content-type prefixes, min/max duration), `stream_upload_to_path` (chunked write that stops
  at the cap and unlinks the partial file on *every* failure path), and
  `AudioConversionError` carrying bounded, path-free ffmpeg stderr.
- `UPLOAD_ROUTE_POLICIES` maps each file-accepting route to its policy, and
  `install_upload_size_guard` rejects an oversized body from its `Content-Length` before
  multipart parsing spools it to disk. The streaming cap remains the authority.
- Every route that accepts a file applies the policy; `tests/test_upload_policy_routes.py`
  derives the route list from the app itself, so a new file route cannot arrive unguarded.
- Websocket audio ingest (`/ws` `audio_chunk`, `/meeting/live-diarize`) is bounded per
  connection as well — there is no multipart envelope to cap it.

### 6. Frontend has silent failure paths — done for both UIs (2026-10-03)

Several UI refresh functions catch errors quietly or only update a local status label. That makes the app feel frozen when a dependency fails.

Target behavior:

- All refresh calls update a visible state: connected, degraded, offline, auth needed, processing, retrying.
- Debug panel records failures.
- Retry/backoff behavior is consistent.
- Top status icons refresh from one shared `refreshTopStatus()` loop.

Silent failure paths found (audit of the legacy page and the new console):

| # | Path | Before |
|---|------|--------|
| 1 | legacy `refreshEventLog()` (`/events?limit=50`) | `catch {}` — event log silently stale |
| 2 | legacy `refreshStatus()` (`/status`) | `catch {}` — "LLM: checking..." forever |
| 3 | legacy `refreshGraph()` (`/memory-graph/status`) | local pill only, no state, no log, no retry |
| 4 | legacy `refreshDispatchStatus()` (`/dispatch/status`) | local pill text only |
| 5 | legacy dispatch trace fetch (`/dispatch/trace/<id>`) | `// Silently ignore trace fetch errors` |
| 6 | legacy `resumeMeetingTask()` (`/meeting/status/<id>`) | `catch (e) { return; }` — refresh recovery dead-ended |
| 7 | legacy meeting poll/terminal fetch | silent reject / silent fallback |
| 8 | legacy `autoDispatch()` | network error returned as `{sent:false}`, indistinguishable from "auto-dispatch off" |
| 9 | legacy delete meeting / delete device | `catch {}` — a failed delete looked like a success |
| 10 | legacy dispatch metadata `JSON.parse` | invalid JSON silently dropped from the payload |
| 11 | legacy top icons | `statusPill` / `netPill` / `modelPill` rendered once and never updated (no periodic refresh at all) |
| 12 | legacy `save()` / `appendVoiceprint()` / mic failure | error written to a local status line only |
| 13 | console `refreshStatus()` | three bare `catch {}` — model/graph/assistx pills stuck on placeholders |
| 14 | console `boot()` | `catch { showLogin(); }` — a dead server looked like "session expired" |
| 15 | console `pollEvents()` | `catch {}` — event stream could die invisibly |
| 16 | console `resumeMeetingTask()` | `catch (e) { forgetMeetingTask(); return; }` — any transient error discarded the task handle |

Delivered contract:

- `server/static/sophia-status.js` is the single status layer for **both** UIs (`SophiaStatus.createStatusHub`), served at `/static/sophia-status.js` and precached by `sw.js` (cache bumped to `sophia-shell-v2`):
  one visible state pill, one failure log (bounded, with repeat collapsing), one `backoffDelay()` schedule
  (1s → ×2 → 30s cap, ±25% jitter), one `hub.start()`-driven `refreshTopStatus()` loop, and
  `hub.fetchJSON(path, { scope })`, which records HTTP/network failures against the *owning* refresher
  scope (so a success clears them) and re-throws to the caller.
- **Legacy page** (`GET /legacy`, inline `CAPTURE_PAGE` in `server/app.py`): every refresh is a
  registered refresher (`graph`, `events`, `status`, `speakers`, `meeting`, `assistx`) run by the single
  loop; `#statusPill` carries the state, `#netPill` mirrors it, `#modelPill` is honest about a mock model,
  `#statusLog` (new row inside the Debug Log `<details>`) records failures/retries, and the meeting
  re-attach uses `hub.retry`. Expensive probes (`/dispatch/status`) and hidden panels are gated so the loop
  does not add backend load.
- **New console** (`server/templates/index.html`): same module, same loop, plus a `statePill` and a
  Diagnostics panel; `boot()` distinguishes "server unreachable" from "not authenticated"; the event-stream
  poller drives the live dot; the IndexedDB offline queue and `netPill` behaviour are unchanged.
- User actions in both UIs now report `processing` (`hub.busy`) while in flight, `auth needed` on 401/403,
  and `degraded` on failure, in addition to the inline label they always had.

Tests:

- `tests/test_ui_status_hardening.py`: both served pages load the same module; one loop per UI; every
  previously silent function is asserted to have no empty `catch`; `node --check` on each served inline
  script; the shared module exercised in node (backoff schedule, failure → `degraded` + log row →
  recovery to `connected`, retry-then-give-up); endpoint paths/methods/payload keys pinned unchanged.
- `tests-ui/legacy-status.spec.ts`: Playwright (chromium + mobile-chrome) for the legacy state pill, a
  routed 503 landing in `#statusLog` with a degraded pill, and console parity. Needs `npm install &&
  npx playwright install chromium`. CI runs it: `voice-agent/.github/workflows/ci.yml` is Python + ruff
  only, but the `browser-smoke` job in the root `.github/workflows/voice-agent-hardening.yml` starts the
  server and runs `npm run test:ui -- --project=chromium`.

Remaining gaps:

- The legacy page still shows per-panel error text next to the control that failed (kept for continuity);
  the shared pill/log is additive, not a replacement for those inline messages.
- `pollTrace()` keeps its fixed 1.5s × 5 poll loop (it is a trace-follow, not a dependency retry); it now
  records a give-up note instead of failing silently.
- WebSocket upgrade failures fall back to fixed 1.5s polling (a stream fallback, not a retry) and now log
  the fallback.
- The console's `SW register failed` warning is still only a console warning.

### 7. Graph and event writes need backpressure

Neo4j writes happen synchronously in request paths. Event logging failures are swallowed into events, which is helpful, but request latency and graph outage behavior need tighter boundaries.

Target behavior:

- Graph writes use short timeouts.
- Graph write failures never block core capture/verify UX longer than a defined threshold.
- Failed graph writes are queued for retry when possible.
- UI clearly distinguishes `saved locally` vs `saved to graph`.

Status (2026-10-04): all four hold. The write path is now bounded twice over, and a
graph outage can no longer stall capture/verify.

Measured before this work (`voice-agent` + one Neo4j on the compose network, no Neo4j
needed to reproduce — a blackholed IP and a TCP listener that never speaks Bolt):

| failure shape | `save_capture_to_neo4j` (POST /capture) | `VoiceprintGraphStore(...)` (POST /auth/verify) |
| --- | --- | --- |
| blackhole host (SYN dropped) | 30.0 s — the driver's default `connection_timeout` | still running after 45 s (two 30 s probes: `SHOW DATABASES`, then schema bootstrap) |
| silent graph (accepts, never answers) | still running after 45 s — unbounded | still running after 45 s — unbounded |

Both routes are `async def` handlers that call the driver inline, so this was not a
single slow request: **0 event-loop ticks elapsed during one 30 s write** — the whole
server stalled with it. `VoiceprintRegistry` is constructed per verify call, so the
`SHOW DATABASES` probe in the store's constructor ran on *every* verify.

What is now enforced (`auth/neo4j_write_policy.py` is the single seam; every graph
module builds its driver through it):

- **Short driver timeouts.** `graph_driver()` always passes
  `connection_timeout=neo4j.connect_timeout_seconds` (**2 s**) and
  `max_transaction_retry_time` (**3 s**, clamped to the ceiling so the driver's retry
  budget can never exceed the request budget), and every write query is wrapped in
  `neo4j.Query(..., timeout=neo4j.transaction_timeout_seconds)` (**3 s**) so a runaway
  query is killed server-side, not just abandoned client-side.
- **A hard latency ceiling.** `neo4j.request_timeout_seconds` (**4 s**) is the
  threshold this section asks for: the call runs on a daemon thread and is abandoned
  at the deadline, so even a driver that ignores its own timeouts cannot hold a
  request longer. Measured after: capture write on a hung graph 4.0 s
  (`GraphWriteTimeout`); verify-path store construction 4.0 s once, 0.0 s afterwards.
  4 s is chosen for the deployed shape — the graph is one hop away and a capture write
  is a single `MERGE`, so ~2 s to connect and ~4 s for the whole operation is generous
  while staying under the "did it hang?" threshold for an interactive request.
- **Backpressure, not just a timeout.** A failed or timed-out graph call opens a small
  per-endpoint circuit for `neo4j.circuit_open_seconds` (**5 s**), so a sustained
  outage is not paid for again on every request: captures go straight to the outbox
  and verifies fall through to the local SQLite registry at zero cost. Read and write
  circuits are separate keys, so a graph that answers `MATCH`es but rejects `MERGE`s
  still gets captures through. The verify path additionally caches its `SHOW
  DATABASES` answer (positive: process lifetime; negative: 30 s), which is what takes
  the repeated per-verify probe to zero.
- **Failed writes queue for retry**, unchanged in shape and now covering the timeout
  case too: `GraphOutbox` (`server/graph_outbox.py`, `results.sqlite`) is
  idempotency-keyed and backoff-retried; `/capture` and the meeting pipeline enqueue on
  failure, and `replay_graph_outbox_items` runs with the same policy so one hung item
  cannot stall every item behind it.
- **Write errors actually surface.** Write results are now `consume()`d explicitly.
  Previously an unconsumed auto-commit result was only drained best-effort by
  `Session.close()`, which swallows its own errors — so a capture write that failed
  during session close was reported as `graph_saved: true` and never queued.
  `save_meeting_to_neo4j` also closes its driver in a `finally`; a failed meeting write
  used to leak the driver.
- **`saved locally` vs `saved to graph` is an explicit contract.**
  `graph_save_signal()` (`server/graph_outbox.py`) returns one switchable value —
  `graph_saved` / `graph_pending` / `graph_state` (`saved` | `pending` | `failed` |
  `not_configured`) / `graph_save` / `graph_error` — so a UI renders one message
  instead of interpreting two flags. `/capture` and the meeting task already carry
  `graph_saved` / `graph_error` (and `graph_pending` on the meeting task); see *Still
  open* for the one wiring change that makes the pending case visible on `/capture`.
- **Observable.** `/status` (`memory_graph`) and `/readyz` (`checks.memory_graph`)
  publish the enforced `timeouts` and the write circuit state, so "why is this capture
  `pending`?" is answerable without reading logs. The readiness probe itself now uses
  the same policy timeouts (it keeps a 2 s cap), so a green probe means what the write
  path will actually do; it deliberately bypasses the circuit, since it is the thing
  that reports recovery.

Config knobs (`voice-agent/config.py`, `neo4j` section, all optional env overrides):
`connect_timeout_seconds` (`NEO4J_CONNECT_TIMEOUT_SECONDS`, 2.0),
`transaction_timeout_seconds` (`NEO4J_TRANSACTION_TIMEOUT_SECONDS`, 3.0),
`request_timeout_seconds` (`NEO4J_REQUEST_TIMEOUT_SECONDS`, 4.0),
`circuit_open_seconds` (`NEO4J_CIRCUIT_OPEN_SECONDS`, 5.0).

Covered by `tests/test_graph_write_backpressure.py` (fake driver only — no Neo4j): the
enforced driver timeouts, a hung write abandoning at the ceiling, `POST /capture`
answering inside the ceiling with the capture queued, the verify-path registry falling
back to SQLite inside the ceiling, failed *and* timed-out writes landing in the
outbox, replay using the same policy, circuit open/close timing, and the local-vs-graph
signal states.

Still open:

- `POST /capture` reports `graph_saved` / `graph_error` but **not** `graph_pending`, so
  a queued capture is indistinguishable from a lost one at the API (the meeting task
  already reports all three). `server/graph_outbox.py` now ships the contract as
  `graph_save_signal()`, so the wiring in `server/app.py` is mechanical:

  ```python
  # _enqueue_capture_outbox: return True when the item landed in the outbox
  graph_pending = _enqueue_capture_outbox(...)   # in both except branches
  # capture response payload:
  **graph_save_signal(
      saved=graph_saved,
      error=graph_error,
      queued=graph_pending,
      configured=bool(config.neo4j.password),
  )
  ```

  Nothing else in the capture path needs to change: `GraphWriteTimeout` subclasses
  `RuntimeError`, so a timeout already lands in the first `except RuntimeError`
  branch and is reported as `graph_error` + queued.
- `server/app.py` still builds unconfigured drivers inline in four places, so those
  calls keep the 30 s driver default: `_log_voice_ui_event_to_neo4j` (the `/auth/login`
  and `/auth/verify` event write — this one *is* on the verify path), `/meeting/history`,
  `/meeting/history/{id}`, and `DELETE /meeting/history/{id}`. They should call
  `graph_driver()`/`guarded_graph_call()` from `auth/neo4j_write_policy.py` like
  everything else. Left untouched here because another agent owns `app.py`.
- A write abandoned at the ceiling can still commit afterwards (a Bolt message cannot
  be un-sent). Every graph write is `MERGE`-keyed (`SophiaCapture.dedupe_key`,
  `VoiceprintGroup.group_key`, outbox `idempotency_key`), so a late commit and a
  replayed outbox item converge; it is noted rather than prevented.
- The circuit and the "graph unreachable" cache are process-local. With multiple
  workers each pays its own first failure; acceptable because the ceiling bounds each
  of them and the outbox is shared through SQLite.
- `scripts/replay_graph_outbox.py` opens `artifacts_dir/graph_outbox.sqlite`, while the
  server and `GraphOutbox` use `artifacts_dir/results.sqlite`. Pre-existing, outside
  this change, and worth a follow-up: as written, that script reads a different
  database from the one the server writes.

## P0 Reliability Work

### P0.1 Add server-side trusted session state

Create a small session store in SQLite under artifacts, e.g. `/data/runs/results.sqlite` or a dedicated `/data/sophia_sessions.sqlite`.

Schema:

```sql
CREATE TABLE IF NOT EXISTS trusted_voice_sessions (
  session_key TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  device_id TEXT,
  device_fingerprint TEXT,
  score REAL NOT NULL,
  accepted INTEGER NOT NULL,
  match_source TEXT,
  voiceprint_version_id TEXT,
  created_at_ms INTEGER NOT NULL,
  expires_at_ms INTEGER NOT NULL,
  last_seen_ms INTEGER NOT NULL
);
```

Endpoints:

```http
GET /session/status?user_id=scott&session_id=mobile&device_id=...
POST /session/clear
```

Acceptance criteria:

- [x] Successful `/auth/verify` writes a trusted session when accepted.
- [x] UI loads trusted session from server first, then falls back to local cache.
- [x] Expired sessions are rejected and cleaned up.
- [x] Manual `Verify` refreshes the session.
- [x] `Forget trusted session` clears both localStorage and server session.

Shipped server-side as of 2026-10-02 (`voice-agent/src/voice_agent/server/trusted_sessions.py`,
wired in `create_app`):

- Store is `<artifacts_dir>/trusted_sessions.sqlite`, created at app construction and swept of
  expired rows there, so a restart cannot resurrect trust that timed out while it was down.
  Schema is the one above, unchanged, plus an index on `(user_id, session_id)`.
- `TrustedSessionStore.status()` is what both a check and `/session/status` use: it answers
  `active` / `not_found` / `expired` / `rejected` and deletes the row on sight in the latter two,
  so a dead row is never left for a later reader to mistake for trust. A lookup bumps
  `last_seen_ms` but never extends `expires_at_ms`.
- `/auth/verify` takes optional `device_id` / `device_fingerprint` form fields and calls
  `upsert_with_status`, which keeps `created_at_ms` and pushes `expires_at_ms` out — a manual
  Verify refreshes the row instead of adding one. A *rejected* verify deletes the row for that
  identity. The response carries a `trusted_session` block (`trusted`, `action`, `expires_at_ms`,
  `expires_in_ms`, `ttl_ms`) for the client cache to mirror. Store failures are caught and logged:
  a trusted session is never a precondition for the verify result.
- `GET /session/status?user_id=&session_id=&device_id=&device_fingerprint=` always answers 200 with
  `trusted` + `reason` (untrusted is a normal answer, not an error) and `Cache-Control: no-store`.
  With no device identity it falls back to the newest valid session for the `(user, session)` pair,
  so a client without a stable device id still gets the truth.
- `POST /session/clear` takes JSON, form or query parameters: a device identity clears exactly that
  session, no identity clears every device of the `(user, session)` pair, `all=true` clears the
  user. Idempotent, and already covered by the existing 30/60 rate-limit rule.
- Config: `auth.trusted_session_enabled` and `auth.trusted_session_ttl_minutes` (default 10, env
  `SOPHIA_TRUSTED_SESSION_ENABLED` / `SOPHIA_TRUSTED_SESSION_TTL_MINUTES`). `/status` reports the
  db path plus live/active counters.

Browser half shipped as of 2026-10-03 (`voice-agent/src/voice_agent/server/static/sophia-trust.js`,
served at `/static/sophia-trust.js`, precached by `sw.js`, and loaded by **both** the console and the
legacy page — one implementation, not two):

- `SophiaTrust.createTrustedSession({ hub, userId, sessionId })` is the whole browser half. `userId` /
  `sessionId` accept a value *or* a getter, because the legacy page keeps both in editable inputs and
  `/session/status` has to ask about the identity the last `/auth/verify` actually wrote.
- **Server-first, cache second.** `trust.refresh()` asks `/session/status` and adopts that answer; the
  `localStorage` mirror (`sophia_trusted_session`, with a pinned `sophia_device_id` and
  `sophia_device_fingerprint`) is consulted *only* when the request cannot complete, and then only as far
  as its own recorded expiry. Every request goes through the shared status hub (§6), so this module owns
  no polling loop of its own; its only timer is a 1 s repaint that re-reads local state and never
  fetches, so it cannot grant trust.
- The mirror is scoped to the `(user, session, device)` identity that wrote it, so another user, browser
  profile or device cannot inherit it; a `trusted: true` snapshot with no TTL fails closed to `expired`;
  and a status read that was already in flight when the user acted is discarded rather than painting the
  old answer back.
- Manual **Verify** applies the server's own `trusted_session` block first (so the cache is right even if
  the read-back cannot land) and then confirms it with `/session/status`. Both UIs send `device_id` /
  `device_fingerprint` on `/auth/verify`.
- **Forget** clears localStorage *and* posts `/session/clear`. Local first, so a device that is offline
  stops claiming trust immediately; the server clear is then replayed through `hub.retry` and again on the
  next status read, and a `trusted: false` tombstone survives a reload while the clear is owed. A failed
  forget is logged in the shared diagnostics panel, never silent.
- `/session/status` is on the service worker's `NETWORK_ONLY_PREFIXES` in `sw.js`: a cached
  `trusted: true` must never outlive the session it describes.
- Tests: `tests/test_trusted_session_endpoints.py` (server contract), `tests/test_ui_trusted_session_client.py`
  (module behaviour in node + both served pages loading it), `tests/test_ui_legacy_trust_and_queue_ux.py`
  (legacy wiring, no duplicated logic), plus Playwright `tests-ui/trusted-session.spec.ts` and
  `tests-ui/legacy-trust-queue.spec.ts`.

P0.1 is closed on both halves. Limits that genuinely remain: neither served page can revoke *other*
devices — `POST /session/clear` can (no device identity clears every device of the `(user, session)`
pair, `all=true` clears the user) but only from a hand-written request, so a lost phone's row lives
until its TTL expires or an operator clears it. And the store is only as durable as the artifacts volume.

Also from the same readiness pass — `/readyz` and the ffmpeg paths now agree. With
`runtime.audio_conversion_enabled=false`, readiness reports `checks.ffmpeg.required=false` (not
blocking), and every conversion path now honours it: non-wav uploads to `/meeting/process`,
`/auth/verify`, `/auth/voice-login`, `/voiceprints/enroll`, `/voiceprints/owner-override-enroll` get
a 503 naming the env var and the two ways out, and the meeting worker decodes a wav in process
rather than shelling out. `/capture` keeps the clip and skips only best-effort transcription.
Upload-policy rejections (413/415/400) still take precedence over the config gate, and a missing
ffmpeg with conversion *enabled* remains a blocking readiness failure.

### P0.2 Remove committed owner override secret

Change compose from:

```yaml
SOPHIA_OWNER_OVERRIDE_TOKEN: "...real token..."
```

to:

```yaml
SOPHIA_OWNER_OVERRIDE_TOKEN: ${SOPHIA_OWNER_OVERRIDE_TOKEN:-}
```

Add `.env.example` with placeholder values only.

Acceptance criteria:

- No real owner override token appears in committed files.
- App returns a clear 503 when owner override is enabled but no token is configured.
- README documents local-only setup.

Status (2026-10-02): all three hold. The `${SOPHIA_OWNER_OVERRIDE_TOKEN:-}`
pass-through and the placeholder `.env.example` were already in place; §4 adds the
compose fail-fast for the three *mandatory* secrets and flips
`SOPHIA_OWNER_OVERRIDE_ENABLED` to a fail-closed `false` default. The 503 path and
the non-blocking `/readyz` degraded entry are covered by
`tests/test_compose_secrets_contract.py`; dev setup is documented in
`voice-agent/docs/SECRETS.md` and `voice-agent/README.md`.

### P0.3 Add shared upload guardrails

Create a helper similar to:

```python
async def save_upload_with_limits(upload, prefix, max_bytes, allowed_suffixes): ...
```

Apply it to:

- `/auth/verify`
- `/capture`
- `/voiceprints/enroll`
- `/voiceprints/owner-override-enroll`
- `/meeting/process`

Initial limits:

- verify: 15 MB
- capture: 50 MB
- voiceprint enroll: 50 MB
- meeting: 500 MB local-only, lower if exposed remotely

Acceptance criteria:

- Oversized uploads return HTTP 413.
- Unsupported extensions return HTTP 415 or 422.
- Empty files return HTTP 400.
- Temporary files are removed on failure.

Shipped as of 2026-10-02 (see §5). Every file-accepting route is covered, including
`/auth/voice-login`, and the guardrails are:

| Route | Policy | Bytes | Extensions | Duration after decode |
|-------|--------|-------|------------|----------------------|
| `/auth/verify` | `VERIFY_AUDIO_POLICY` | 15 MB | wav/webm/m4a/mp3/ogg/opus | 0.25–60 s (422) |
| `/auth/voice-login` | `VERIFY_AUDIO_POLICY` | 15 MB | wav/webm/m4a/mp3/ogg/opus | 0.25–60 s (422) |
| `/capture` | `CAPTURE_AUDIO_POLICY` | 50 MB | + `.txt` / `text/plain` | 0–1800 s; transcription is best-effort, so out-of-bounds audio is stored untranscribed rather than rejected |
| `/voiceprints/enroll` | `VOICEPRINT_AUDIO_POLICY` | 50 MB | wav/webm/m4a/mp3/ogg/opus | 2–30 s (422) |
| `/voiceprints/owner-override-enroll` | `VOICEPRINT_AUDIO_POLICY` | 50 MB | wav/webm/m4a/mp3/ogg/opus | 2–30 s (422) |
| `/meeting/process` | `MEETING_AUDIO_POLICY` | 500 MB | + mp4/mov/mkv/avi | 1 s–4 h (task error) |
| `/meeting/live-diarize` (ws) | `LIVE_DIARIZE_MAX_BYTES` | 50 MB | PCM16 frames | n/a — closes 1009 over budget |
| `/ws` `audio_chunk` (ws) | `WS_AUDIO_MAX_BYTES` | 50 MB | base64 PCM frames | n/a — closes 1009 over budget |

Status codes: 413 too large, 415 unsupported extension or content type, 400 empty upload,
422 decoded audio outside the duration bounds or unreadable.

### P0.4 Make readiness meaningful — done (2026-10-02)

`/readyz` now runs `build_readiness_report` (it previously only stat-ed the artifacts directory, and
`readiness.py` was dead code excluded from coverage).

Planned items and where they landed:

- artifacts directory exists and writable → `checks.artifacts_dir` (blocking)
- voiceprint registry can open → `checks.voiceprint_registry` (blocking), extended with
  `PRAGMA quick_check` and required-table verification so a corrupt or half-migrated DB fails
  readiness instead of failing at capture time
- capture directory exists/writable → `checks.capture_dir` (blocking, self-creating)
- configured protocol is valid → `checks.protocol` (blocking)
- ffmpeg is available when upload conversion is enabled → `checks.ffmpeg` (blocking while
  `runtime.audio_conversion_enabled` is true, reported non-blocking when it is false)
- optional Neo4j write readiness field → `checks.memory_graph` **plus** `/status.memory_graph` and
  `/memory-graph/status`, now backed by a real write probe

Neo4j stays a degraded signal, per §7 ("graph failure must not block capture/verify UX"). To keep the
probe free, it is not run inline: `Neo4jWriteProbe` executes on a background thread at most once per
interval (60s) with a 2s connect/transaction timeout, verifies write access with a self-deleting
probe node, and every read of `/readyz` or `/status` only touches the cached snapshot
(`probed`, `checked_at_ms`, `age_ms`, `latency_ms`, `write_ready`, `write_reason`).

Acceptance criteria:

- [x] `/healthz` stays cheap and always local (test asserts it stays green after the artifacts dir is
      deleted).
- [x] `/readyz` fails only when the service cannot perform core local work (503 with
      `blocking_failures`; graph/engine/provider/relay/owner-override issues only set `degraded`).
- [x] Docker healthcheck safely moved to `/readyz`, with `--start-period` on both the compose service
      and the image `HEALTHCHECK`.
- [x] A full readiness report costs well under a millisecond on warm caches, so the 30s healthcheck
      interval is not a load concern.

Known limits (not readiness failures):

- The capture directory check proves writability, not that the right volume is mounted. If the
  bind-mount source disappears, Docker creates an empty local directory and readiness stays green
  while captures land in the container layer.
- The Neo4j snapshot is optimistic until the first background probe completes, so a freshly started
  process reports `write_ready` from credentials alone for at most one probe interval.
- `stt_engine`/`local_weights` is informational: absence of cached weights never fails readiness
  because `runtime.allow_hf_downloads` and the deterministic fallback are legitimate states.

## P1 Reliability Work

### P1.1 Persist meeting task state — done (2026-10-02)

`MeetingTaskManager` is now a thin facade over `server/meeting_task_store.py`, a
SQLite-backed store on `results.sqlite` (the `meeting_tasks` table that
`voiceprint_registry` readiness already checks for). It is wired at app startup with the
shared artifacts DB, and `MeetingTaskStore.recover()` runs in the same place, so recovery
happens before any request is served.

Fields:

- task_id
- status
- step
- progress_pct
- result_json
- error
- created_at_ms
- updated_at_ms
- expires_at_ms

Retention (`runtime.meeting_task_ttl_hours`, default 24; `runtime.meeting_task_max_retained`,
default 200 — both overridable per deployment):

- Every write slides `expires_at_ms` forward, so an in-flight task cannot expire mid-meeting
  and a finished one is kept for a full TTL. `get()` treats a past-TTL record as absent and
  reclaims the row.
- `prune()` drops expired rows first, then the oldest rows *above* the cap, skipping
  `queued`/`processing` entirely — unrelated churn can never evict a long meeting.
- `GET /meeting/tasks` reports `counts` (total/live/active/expired) plus the configured
  bounds and a `healthy` flag.

Restart recovery:

- A task still `queued`/`processing` at startup belonged to a worker that no longer exists.
  It is marked `interrupted` with the reason on the record, and its staged upload is deleted
  (only ever inside the app's own staging root). Recovery is idempotent.
- Recovery only ever moves records *forward* to a settled status, so `GET
  /meeting/status/{task_id}` keeps answering with the real outcome of anything that had
  already finished — nothing is downgraded to `interrupted`.
- `meeting_tasks` is runtime `task_state`, not meeting memory: meeting content still lives
  in Neo4j and this table may be rebuilt from the graph (see
  `docs/NEO4J_MEMORY_CONTRACT.md`). Deleting it loses task history, not meetings.

Acceptance criteria:

- [x] UI can refresh and recover a running/completed task by task id.
- [x] Old completed/error tasks are pruned (TTL + max retained).
- [x] Task state survives app restart.

Where the recovery surfaces to the client:

- Both consoles keep the task id in `localStorage` (`sophia_meeting_task_id`) and re-attach
  via `resumeMeetingTask()` when the meeting view opens; a `404` from
  `/meeting/status/{task_id}` means the record aged out, so the id is dropped.
- Every settled status ends the watch. `interrupted` is reported to the user with its reason
  instead of leaving the progress bar spinning.
- `/meeting/ws/{task_id}` answers a client that attaches to an already-settled task from the
  durable record and disconnects. The event bus is process-local, so after a restart there
  is no terminal event to replay — without this the socket would stay open on keepalives
  for a task that can no longer progress. An unknown id is *not* assumed finished, because
  the store never prunes a live row.

### P1.2 Add bounded task queue — done (2026-10-03)

`/meeting/process` no longer fires a bare `asyncio.create_task()` per request. Admission goes
through `MeetingJobQueue` in `server/app.py`: a bounded worker pool for meeting jobs that sheds
load instead of growing it.

Limits (`RuntimeConfig`, each overridable by env):

| Setting | Default | Env | Why this default |
| --- | --- | --- | --- |
| `runtime.meeting_max_concurrency` | `1` | `SOPHIA_MEETING_MAX_CONCURRENCY` | A meeting holds its decoded clip as float32 PCM — ~0.9 GB at the 4 h policy ceiling — and diarization plus per-segment whisper is CPU work on a CPU-only 2-thread box (`stt.cpu_threads: 2`). A second concurrent job is how this container meets the OOM killer. |
| `runtime.meeting_max_queue` | `2` | `SOPHIA_MEETING_MAX_QUEUE` | A queued job holds only its staged upload on disk, never decoded audio, so a small waiting room is cheap. It absorbs a double-submit or a retry storm without refusing a real user. |
| `runtime.meeting_queue_retry_after_seconds` | `30` | `SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS` | Floor for `Retry-After`. When a slot frees depends on how long the running meeting takes, which the server cannot honestly predict; 30 s keeps a client retry cheap. |

Values are clamped, not validated (`max_concurrency >= 1`, `max_queue >= 0`, retry `>= 1`), so a
typo in an env var cannot stop the voice agent from booting.

Admission and saturation:

- At most `max_concurrency` meetings run; at most `max_queue` more wait, FIFO. Past that,
  `/meeting/process` answers **429** with the same envelope as the rate limiter
  (`ok: false`, `error: "meeting_queue_full"`, `detail`, `retry_after_seconds`) plus
  `Retry-After` and `X-Meeting-Queue-{In-Flight,Queued}` headers. Nothing is silently queued.
- The queue is checked **twice**: once before the body is copied (a rejected request never
  reaches the staging directory) and again after the upload finishes, because streaming a
  500 MB meeting can take long enough for the queue to fill behind it. Either rejection deletes
  the staged file and creates no task row, so a refused request leaks neither disk nor an
  "eternal processing" record.
- An admitted job reports `"state": "running"` or `"state": "queued"` in the 200 response; the
  durable record starts at `queued`, which the consoles already render as in-progress.

Slots cannot leak:

- Every admitted job is wrapped, and the slot is returned from a `finally` — covering success,
  a pipeline error, a job that raises outside the pipeline's own handlers (recorded as `error`
  via `on_job_failure`), and a cancellation.
- Counters are guarded by a `threading.Lock`, not an `asyncio` primitive, so the bound holds
  across event loops and threads; task *creation* still happens on the submitting loop.
- A closed loop (the job's loop stopped before it started) drops the job and returns the slot
  rather than wedging the queue.
- Shutdown cancels running jobs and drops queued ones; their records stay non-terminal and the
  next process's `MeetingTaskStore.recover()` marks them `interrupted` and deletes their staged
  uploads.
- A whole-process crash needs no bookkeeping: the counters die with the process. The record
  could have leaked, and that is what restart recovery settles. Because admission also counts the
  shared task table, recovery running at app construction (before any request is served) is what
  guarantees an abandoned `processing` row cannot hold a slot forever — verified by test, not
  assumed.

Multiple processes: the bound is exact per process. Admission additionally consults the shared
task table, which caps the fleet-wide total, but that check races by up to one admission per
process, so a multi-worker deployment should divide the budget (e.g. 2 workers ⇒
`SOPHIA_MEETING_MAX_CONCURRENCY=1` each, not `2` each).

Acceptance criteria:

- [x] Concurrent meeting jobs are capped (`runtime.meeting_max_concurrency`).
- [x] New jobs return 429 + `Retry-After` when saturated, or a bounded queued state when not.
- [x] Long jobs can be cancelled — see "Cancelling a meeting" below (2026-10-04). A queued job is
      dropped and settled inside the cancel request; a running one stops at its next checkpoint.
      What a cancel still cannot do is interrupt a thread that is already inside
      `asyncio.to_thread`; that limit is unchanged and is not going away without moving the stages
      out of process.
- [x] UI shows queued/running/completed/failed states (already true via `/meeting/status` and the
      websocket; P1.3 still owns richer state modelling).

### Cancelling a meeting (`POST /meeting/cancel`, 2026-10-04)

P1.2 shipped with cancellation only at shutdown, so an operator could not stop a meeting they no
longer wanted. It is now a route both UIs call.

**Shape.** `POST /meeting/cancel` with `{"task_id": "..."}`, alongside `POST /meeting/process` and
`POST /graph/outbox/replay`. Not `DELETE /meeting/status/{task_id}`: cancelling does not delete
anything. The task row is what carries the outcome back to a reloaded browser (`resumeMeetingTask`
re-attaches by id), and a delete would turn a settled task into a 404 the UI cannot explain. The
record survives a cancel in the same terminal shape restart recovery uses — `interrupted`, with the
reason on the record, and `step: "cancelled"` to say who ended it.

**Contract.**

| Case | Answer | What it means |
| --- | --- | --- |
| Task was `queued` in *this* process | **200**, `settled: true` | Dropped from the waiting room, its depth freed, its staged upload deleted, the record already terminal when the response was written. Nothing else will ever run for that id. |
| Task was `processing` in *this* process | **202** | The cancel is *recorded*. The pipeline stops at its next checkpoint; the record in the body still says `processing`. |
| Task is active but owned elsewhere (sibling worker process, or a row a dead process left) | **202** | The flag is durable, so whichever process owns it stops at its next checkpoint. This process releases no slot: `release()` would free a slot it never took. |
| Unknown / TTL-expired id | **404** `meeting_task_unknown` | Nothing written, released or deleted. |
| Already terminal, or a repeat of a cancel that already settled the task | **409** `meeting_task_not_cancellable`, with the settled record in the body | A client racing its own poll settles from this answer instead of guessing. |
| Repeat of a cancel whose task is still live | **202** | Idempotent: the outcome the caller wanted is already on its way. |
| Over 30/min | **429** | The shared limiter's envelope, same as every other meeting POST. Generous next to `/meeting/process` (6/300 s) because a cancel stages no bytes and starts no pipeline; it exists to stop a client hammering the task table, not to ration users. |

**How it stops a running meeting.** The flag lives on the record (`cancel_requested_at_ms`,
migrated in place like the other post-hoc columns), and `_process_meeting_background` raises
`MeetingCancelled` at a checkpoint before every slow step — which includes **each segment of
transcription**, so the practical granularity is one whisper call. Durable rather than in-process
because a worker in a sibling process must see it too.

**The honest limitation.** A stage already running inside `asyncio.to_thread` is *not*
interrupted: Python cannot interrupt a thread. The stage finishes, and the cancel takes effect at
the checkpoint after it, so a cancel on a long segment can take that segment's time. Two things
deliberately follow from that:

- The cancel is **not** implemented as `asyncio.Task.cancel()`. Cancelling the asyncio task would
  unwind the coroutine immediately while the worker thread kept running — so a half-finished stage
  could still write the meeting to Neo4j, or write to the staged file this process is about to
  delete, behind a record that already says "cancelled". Cooperative checkpoints keep the record
  and the work agreeing.
- A stage that has already written to the graph is **not** rolled back. There is no checkpoint
  after the Neo4j write, because reporting "cancelled" for a meeting that is in the graph would be
  the larger lie; such a task completes normally.

**Queued tasks are settled here, not by the pipeline.** Nothing will ever run for a dropped
waiting-room entry, so the route settles it through the store (which deletes the staged upload
through the same root-checked path restart recovery uses — only inside this server's own staging
root, and only the path recorded on that row). Slots cannot leak in either direction: a queued
entry holds no worker slot, so dropping one frees *queue depth* only, and its slot comes back from
the job's own `finally` when a running pipeline actually stops.

**Startup recovery honours it.** A task that was cancel-requested before the process died settles
with the cancel reason, not the restart one — "the user asked for this" stays true after a restart.

**Where it surfaces.** `cancelled` is a third terminal step (besides `done`/`error`) on
`WS /meeting/ws/{task_id}`, so a subscriber's stream closes exactly as it would on failure, and a
client attaching after the fact gets the same answer synthesized from the record. Both UIs show a
Cancel control only while the task they are watching is live, disable it while the request is out,
render a settle as "Cancelled." rather than "Error:", and re-attach correctly after a reload.
Pinned in `tests/test_meeting_cancel.py` and `tests/test_ui_legacy_trust_and_queue_ux.py`.

**Still open:** the *waiting-room drop* is per process. A queued meeting sitting in a sibling
worker process's queue is only removed when that process promotes it and finds the flag at the
pipeline's first checkpoint — it still costs that process one slot handoff, and it is not dropped
in the same request.

Observability — `MeetingJobQueue.snapshot()` reports `max_concurrency`, `max_queue`, `capacity`,
`in_flight`, `queued`, `durable_active`, `accepting`, `saturated`, `retry_after_seconds`, and
cumulative `started`/`rejected`:

- `GET /status` → `meeting_queue`.
- `GET /meeting/tasks` → `queue` next to the existing retention view.
- `GET /readyz` → `checks.meeting_queue`, added by the route and always `ok: true`,
  `blocking: false`, and never counted as a degradation: a process that is correctly shedding
  meetings is healthy, and the 429 is the honest signal.

### P1.3 Add structured frontend state model

Introduce a small `appState` object in the UI JavaScript:

```js
const appState = {
  auth: { status: 'unknown', score: null, expiresAt: null },
  graph: { status: 'unknown' },
  llm: { status: 'unknown' },
  dispatch: { status: 'unknown' },
  recording: { status: 'idle' },
};
```

Acceptance criteria:

- Status pills render from state, not ad-hoc DOM edits.
- Failed refreshes are visible.
- Manual retry button calls the same state refresh function.

Status (2026-10-03): delivered by a different shape than the sketch above, so the `appState` literal is
**not** in the tree. The single state layer is `SophiaStatus.createStatusHub` (§6), owned by
`server/static/sophia-status.js` and shared by both UIs: one state pill, one bounded failure log, one
backoff schedule, and one `refreshTopStatus()` loop, with each refresher registered under a *scope* so a
failure is attributed to whoever caused it and cleared by that refresher's next success. The third
criterion is met via `hub.retry(...)` and the per-panel refresh buttons, which call the registered
refresher rather than duplicating the request. What is still open is richer modelling: the pill is one
aggregate word, not per-domain states (`recording: 'idle'` in the sketch above is not modelled).

### P1.4 Add backend integration tests

Use FastAPI `TestClient` or `httpx` to cover:

- `/healthz`
- `/readyz`
- `/status`
- `/events`
- upload validation failures
- session status lifecycle
- meeting task status not found
- owner override disabled/no-token behavior

Status (2026-10-03): every route on that list has behavioural coverage today — `tests/test_app_routes.py`,
`tests/test_readiness.py`, `tests/test_upload_policy_routes.py`, `tests/test_trusted_session_endpoints.py`,
`tests/test_meeting_task_durability.py` / `test_meeting_queue.py`, and
`tests/test_compose_secrets_contract.py`. There is no single consolidated integration suite; the
coverage is spread across per-area files, which is why this item is not ticked.

### P1.5 Add browser smoke tests

Use Playwright or a lightweight JS DOM approach after the UI is split out of inline `app.py`.

Flows:

- page loads with status pills
- trusted session persists across new captures
- manual verify bypasses cache
- forget trusted session clears auth state
- graph unavailable shows degraded state
- meeting task progress survives refresh

Status (2026-10-03): mostly shipped, and the split out of `app.py` is not required for it — the specs
drive whatever the server actually serves. `tests-ui/` now holds four specs:

| Spec | Covers |
|------|--------|
| `legacy-status.spec.ts` | page loads with status pills; a routed 503 lands in the diagnostics log and flips the pill to degraded; the console has the same shared status layer |
| `trusted-session.spec.ts` (console) | untrusted reason is shown; a grant counts down with no request and a revocation beats the cache; forget clears localStorage *and* asks the server to clear |
| `legacy-trust-queue.spec.ts` | the same three trusted-session flows on the legacy page, plus device identity on `/auth/verify`, queue depth shown before submitting, and a 429 read as "server busy" |
| `unified-console.spec.ts` | the console renders and the AssistX bridge is wired after login (pre-existing) |

Two of the six flows are **not** browser tests today and are covered by the Python suites instead:
"trusted session persists across new captures" has no capture-driven Playwright loop (manual verify
bypassing the cache is asserted in node, in `test_ui_trusted_session_client.py`), and "meeting task
progress survives refresh" is asserted against the served pages in
`tests/test_meeting_task_durability.py`, not by a real browser refresh. Both are real gaps in the browser
layer, not in the behaviour.

They need `npm install && npx playwright install chromium`; CI runs them in the `browser-smoke` job of
`.github/workflows/voice-agent-hardening.yml` (chromium only).

## P2 Reliability Work

### P2.1 Split UI assets from `app.py`

Move the inline template into:

```text
voice-agent/src/voice_agent/server/templates/capture.html
voice-agent/src/voice_agent/server/static/app.css
voice-agent/src/voice_agent/server/static/app.js
```

Acceptance criteria:

- `app.py` becomes route/service code only.
- UI JavaScript can be unit-tested independently.
- Browser caching gets explicit versioning.

Status (2026-10-03): two of three. The console is served from
`server/templates/index.html` (via `templates_loader.load_template`), not inline in `app.py`, and its
shared JavaScript is real static modules — `server/static/sophia-status.js` and
`server/static/sophia-trust.js`, mounted at `/static` and exercised in node by the Python suite. Browser
caching is explicitly versioned by the service worker's precache name (`sophia-shell-v2`).

Not met: the **legacy** page (`GET /legacy`, `CAPTURE_PAGE`) is still a large inline template string in
`app.py`, so `app.py` is not yet route/service code only. That is the single remaining blocker, and it is
also why the two UIs had to be kept honest by shared-module tests rather than by sharing one file.

### P2.2 Add observability

Add structured logs and counters:

- verify attempts / accepted / rejected / errors
- upload rejected by size/type
- meeting tasks queued/running/completed/error
- graph writes success/fail
- dispatch success/fail
- LLM test success/fail

Optional endpoint:

```http
GET /metrics
```

### P2.3 Add deployment profiles

Separate local-dev and exposed-deployment compose files:

- `docker-compose.yml`: local dev defaults
- `docker-compose.prod.yml`: no hardcoded secrets, stricter limits, restart policy, ready healthcheck
- `.env.example`: documented variables only

## Immediate Implementation Order

1. ~~Apply and test the UI session refresh patch.~~ **Done** — there is no patch script any more
   (`scripts/patch_ui_session_refresh.py` and `tests/test_ui_session_refresh_patch.py` were retired);
   the behaviour is in the served pages and is asserted by `tests/test_ui_status_hardening.py` and
   `tests/test_ui_trusted_session_client.py`.
2. ~~Remove the committed owner override secret from compose.~~ **Done 2026-10-02** — see P0.2 / §4,
   plus the compose fail-fast for the three mandatory secrets.
3. ~~Add `.env.example`.~~ **Done** — placeholders only; see `voice-agent/docs/SECRETS.md`.
4. ~~Add upload size/type guardrails.~~ **Done 2026-10-02** — see P0.3 / §5.
5. ~~Add server-side trusted session endpoints.~~ **Done 2026-10-02 (server) / 2026-10-03 (browser)** —
   see P0.1; `TrustedSessionStore`, `GET /session/status`, `POST /session/clear`, and the shared
   `sophia-trust.js` client in both UIs.
6. ~~Expand `/readyz`.~~ **Done 2026-10-02** — see P0.4; the container healthcheck now uses `/readyz`.
7. ~~Convert meeting task manager to persisted SQLite state.~~ **Done 2026-10-02** — see P1.1;
   persistence, TTL + max-retained eviction, restart recovery, streamed bounded uploads, and
   task-id recovery after a browser refresh are all in place.
8. ~~Bound the meeting worker queue.~~ **Done 2026-10-03** — see P1.2; `meeting_max_concurrency`
   (1) / `meeting_max_queue` (2) with 429 + `Retry-After` on saturation, no leaked staged bytes,
   and depth reported in `/status`, `/readyz`, and `/meeting/tasks`. **Completed 2026-10-04**:
   user-facing cancel (`POST /meeting/cancel`, queued settled synchronously / running stopped at
   its next checkpoint), and depth + limits rendered in the meeting view of both UIs from the
   existing `/status` read.
9. ~~Kill the silent UI failure paths.~~ **Done 2026-10-03** — see §6 / P1.3;
   `sophia-status.js` is the one status layer for both UIs.
10. Split UI into static assets/templates. **Partly done** — see P2.1: the console is a template with
    static modules, but the legacy `CAPTURE_PAGE` is still inline in `app.py`. This is the last
    P0/P1-shaped item still open.

## Reliability Gate Before Calling This Production-Ready

Sophia should not be treated as reliable until all of the following pass:

```bash
cd voice-agent
pytest
docker compose build
docker compose up -d
curl -fsS http://127.0.0.1:8765/healthz
curl -fsS http://127.0.0.1:8765/readyz
curl -fsS http://127.0.0.1:8765/status
```

Readiness-specific additions:

```bash
docker inspect --format '{{.State.Health.Status}}' sophia-voice   # expects "healthy"
docker exec sophia-voice curl -fsS http://127.0.0.1:8765/readyz | jq '{ok, status, blocking_failures, degraded}'
# Graph outage must stay "ready", not "not_ready":
docker stop neo4j && curl -fsS http://127.0.0.1:8765/readyz | jq '.status'   # "degraded"
```

Queue-specific addition (a second meeting must not silently queue forever):

```bash
curl -s http://127.0.0.1:8765/status | jq '.meeting_queue'   # in_flight / queued / accepting / saturated
curl -s http://127.0.0.1:8765/meeting/tasks | jq '.queue'
# With SOPHIA_MEETING_MAX_CONCURRENCY=1 and MAX_QUEUE=0, a second concurrent
# POST /meeting/process must answer 429 + Retry-After + error "meeting_queue_full".
```

Cancel-specific addition (a user must be able to stop a meeting they no longer want):

```bash
TASK=$(curl -s -F audio=@meeting.wav http://127.0.0.1:8765/meeting/process | jq -r .task_id)
curl -s -X POST -H 'Content-Type: application/json' \
  -d "{\"task_id\": \"$TASK\"}" http://127.0.0.1:8765/meeting/cancel | jq '{ok, cancelled, settled, status, error}'
# A queued task answers 200 + settled:true and is gone from the queue immediately.
# A running one answers 202 + settled:false: recorded, stopped at the next checkpoint.
curl -s -X POST -H 'Content-Type: application/json' \
  -d "{\"task_id\": \"nope\"}" http://127.0.0.1:8765/meeting/cancel | jq .   # 404 meeting_task_unknown
curl -s http://127.0.0.1:8765/meeting/status/$TASK | jq '{status, step, cancel_requested}'
# Once settled: status "interrupted", step "cancelled", and no staged file left behind:
ls $(docker inspect sophia-voice --format '{{range .Mounts}}{{.Source}}{{end}}')/artifacts/tmp 2>/dev/null || true
```

Manual browser checks:

- Authenticate once.
- Record three captures without repeated auto-auth prompts.
- Refresh browser page and confirm auth status is still trusted until expiry.
- Click manual Verify and confirm it performs a fresh check.
- Click Forget trusted session and confirm auth-only actions disable, and that the countdown/state
  does not come back on the next status read.
- Go offline, click Forget trusted session, come back online, and confirm the pending server clear is
  replayed (it is logged in the diagnostics panel either way).
- Stop Neo4j and confirm capture still saves locally with clear degraded state (`/readyz` reports
  `status: "degraded"`, `ok: true`).
- Submit two meetings at once and confirm the second is refused with a "server busy" affordance
  rather than an upload error.
- Restart the container and confirm `/readyz` and the UI recover cleanly, and that a meeting running
  before the restart is reported as `interrupted` rather than left spinning.
- Open the meeting view and confirm the queue line shows depth *and* the configured limits
  ("N/M in use · x/y running · a/b queued"), and that Process Meeting carries the same state.
- Start two meetings with concurrency 1: the second says queued; press Cancel on it and confirm it
  reports "Cancelled." (not "Error:"), the queue line drops to 0 queued, and the upload is discarded.
- Start a long meeting, press Cancel while it is transcribing, and confirm the button reads
  "Cancelling…" until the terminal frame arrives and the panel says "Cancelled." — the cancel takes
  effect at the next checkpoint, which may take the length of the segment in flight.
- Press Cancel twice, and press it on a task that just finished: confirm one settle and an honest
  "already finished" rather than a fabricated success or a stuck spinner.

## Decision

The UI patch was the correct first move, but reliability required server-side session state, stricter upload handling, safer secret management, better readiness checks, and persisted task state. Those were the next implementation cycle priorities.

Status as of 2026-10-03: **all of P0 and P1.1–P1.2 are done** — readiness (P0.4), secrets (P0.2 / §4),
shared upload guardrails (§5 / P0.3, covering every file-accepting route and both websocket audio
ingest paths), server- and browser-side trusted sessions (P0.1, closed on both halves), meeting task
durability (§2 / P1.1, including retention, restart recovery, bounded streamed uploads, and task-id
recovery after a refresh), the bounded meeting worker queue (§2 / P1.2, including the 429
`meeting_queue_full` contract and depth in `/status` + `/readyz` + `/meeting/tasks`), and the silent-UI-
failure sweep (§6, one shared status layer for both UIs).

Update 2026-10-04 (second): **§7 graph-write backpressure is closed on the server side** — short
explicit driver timeouts (2 s connect / 3 s transaction), a 4 s hard ceiling on any graph call reached
from a request path, a 5 s per-endpoint circuit so a sustained outage costs one timeout instead of one
per request, timeout-case writes queued in the outbox, write errors surfaced instead of swallowed at
session close, and an explicit `graph_state` contract for `saved locally` vs `saved to graph`. See §7
for the before/after measurements, the exact values and env knobs, and the two remaining wiring items
(`/capture` reporting `graph_pending`, and four inline unconfigured drivers left in `server/app.py`).

Update 2026-10-04: **the last item under P1.2 is closed** — `POST /meeting/cancel` gives both UIs a
user-facing cancel for queued and running meetings, with the boundary documented honestly (a thread
inside `asyncio.to_thread` still finishes; the cancel lands at the next checkpoint). Queue depth and
the configured limits are now on the meeting view in both UIs, before submitting. What remains open
is listed below and is narrower than "no cancel endpoint": the thread boundary, the per-process
waiting-room drop, and multi-worker bounding.

What is genuinely still open, and should be read as the remaining production-readiness gap rather than
as polish:

- **P2.1** — the legacy page is still an inline template in `app.py`.
- **Cancelling a meeting is bounded by `asyncio.to_thread`, not instantaneous.** `POST /meeting/cancel`
  exists for both queued and running tasks (see P1.2 → "Cancelling a meeting"), but a stage already
  inside a worker thread runs to completion and the cancel lands at the next checkpoint, and a stage
  that already wrote to the graph is not rolled back. Closing that needs the stages out of process
  (subprocess with a real kill), which is a different piece of work.
- **A queued meeting in a *sibling* worker process is not dropped in the cancel request.** The flag is
  durable and stops it at that process's first checkpoint, but the drop itself is per process.
- **Multi-worker queue bounding is advisory to ±1 admission per process.** The bound is exact within a
  process; the cross-process check reads the shared task table and races, so a multi-worker deployment
  must divide the budget rather than replicate it.
- **Cross-mic accuracy is unmeasured.** The harness exists (`auth/verification_eval.py` +
  `scripts/eval_cross_mic_accuracy.py`) but no labelled multi-device corpus exists in-repo, so every
  number so far is from synthetic embeddings. See `voice-agent/docs/cross_mic_verification_eval.md`.
- **P1.3/P1.5 are delivered in a different shape** than sketched: one aggregate state pill rather than
  per-domain `appState`, and two of the six browser flows are covered by Python suites rather than by
  Playwright.
- **P2.2/P2.3** — no `/metrics` endpoint, and still no separated local-dev compose profile.
- **Four graph call sites in `server/app.py` are still unbounded** (see §7 → Still open): the
  `/auth/verify` voice-event write, both `/meeting/history` reads, and the meeting delete each build
  `GraphDatabase.driver(...)` inline, so they keep the driver's 30 s default. One-line changes each
  once `app.py` is free.

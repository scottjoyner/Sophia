# Sophia Agent Deployment and E2E Handoff

This runbook is for a follow-on agent or developer taking over deployment and end-to-end validation of the Sophia voice-agent reliability updates.

> **Read this first (2026-10-03).** Parts of the checklist below predate the unified-console refactor and
> no longer match the tree. Verified while auditing this document:
>
> - `GET /diagnostics/offline`, `GET /graph/outbox/status` and `GET /capture/by-client-id/{id}` **do not
>   exist** as routes. Current equivalents: `GET /readyz` and `GET /status` for readiness/dependency
>   detail, `GET /tasks/reconcile` + `GET /system/reconcile/status` + `GET /voiceprints/reconcile/status`
>   for reconciliation, and `POST /capture` with a `client_capture_id` form field (there is no separate
>   lookup route — the server dedupes on that field).
> - There is no `offline queue`, `memory sync` or `Reliability Diagnostics` panel under those names. The
>   console (`/`) has pills `state` / `net` / `model` / `graph` / `auth` / `session` and a
>   **Diagnostics — refresh failures & retries** panel; the legacy page (`/legacy`) has `statusPill` /
>   `netPill` / `modelPill` / `sessionPill` plus a status row in its Debug Log. The IndexedDB offline
>   queue itself still exists and surfaces as `net: offline (n queued)` on the `net` pill.
> - There is no patch script or "disposable patch pipeline" to run. See "Hardening state" below.
>
> Everything about Neo4j durability, the storage-role split, and the offline-capture reasoning still holds.

## Goal

Deploy the hardening updates, validate the offline-first mobile capture path, and prove that Neo4j remains the durable memory brain while browser/server SQLite layers remain temporary retry state.

## Architecture roles

| Layer | Role |
| --- | --- |
| Browser IndexedDB | Temporary offline capture queue on the phone/browser |
| Server SQLite capture idempotency | Temporary retry response cache keyed by `client_capture_id` |
| Server SQLite graph outbox | Temporary retry journal for Neo4j writes |
| Filesystem | Accepted raw audio artifacts |
| Neo4j | Durable Sophia memory brain |

## Required local services

Minimum local validation can run without Neo4j by using mock/default config and focused tests. Full E2E requires:

- Python 3.11+
- Node 20+
- npm
- Neo4j reachable from the voice-agent process
- Chrome/Chromium for Playwright tests

Environment values are documented in:

```text
voice-agent/.env.example
```

Critical Neo4j variables:

```bash
export NEO4J_URI=bolt://127.0.0.1:7687
export NEO4J_USER=neo4j
export NEO4J_PASSWORD='<local-password>'
export NEO4J_DATABASE=memory
```

Do not commit real secrets.

## Fresh clone setup

From repo root:

```bash
cd voice-agent
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

For browser tests:

```bash
cd voice-agent
npm install
npx playwright install chromium
```

## Hardening state: already applied, no patch scripts

The hardening work this handoff used to describe as "patches to apply" is
**already merged into `voice-agent/src/voice_agent/server/app.py`** — request
hardening headers and request IDs, rate limits, upload limits, trusted sessions,
graph outbox, capture idempotency, reconciliation and the offline diagnostics
endpoint all ship in the app factory.

`voice-agent/scripts/apply_hardening_patches.py` and
`voice-agent/scripts/check_patch_pipeline.py` **no longer exist** (verified
2026-10-02), and neither do the `tests/test_*_patch.py` suites this document used
to list. Do not try to re-apply them; if you need to verify the state:

```bash
python voice-agent/scripts/verify_hardening.py   # marker presence check
pytest voice-agent/tests/test_verify_hardening.py
```

`verify_hardening.py` reports MISSING markers on the current tree. That is
**marker drift** (the checks grep for literal source text that refactors have
moved), not a regression: the behavioural suites (`test_request_hardening.py`,
`test_rate_limits.py`, `test_upload_limits.py`, `test_trusted_sessions.py`,
`test_graph_outbox.py`, ...) are the real gate and they pass. `run_local_e2e_validation.sh`
prints the marker result and only fails on it when `STRICT_HARDENING=1`.

## Install Neo4j schema constraints

From `voice-agent`:

```bash
python scripts/ensure_neo4j_schema.py --config configs/dev.yaml
```

If there is no config file, rely on environment variables and run:

```bash
python scripts/ensure_neo4j_schema.py
```

Constraints must exist before concurrent offline sync is trusted. They protect:

- `SophiaCapture.dedupe_key`
- `SophiaCapture.capture_id`
- `Transcript.id`
- `Speaker.user_id`
- `Audio.path`
- `Device.device_id`
- `Meeting.id`
- `MeetingSegment.id`

## Run focused Python hardening tests

From `voice-agent`:

```bash
pytest \
  tests/test_verify_hardening.py \
  tests/test_request_hardening.py \
  tests/test_rate_limits.py \
  tests/test_upload_limits.py \
  tests/test_trusted_sessions.py \
  tests/test_graph_outbox.py \
  tests/test_replay_graph_outbox_script.py \
  tests/test_capture_idempotency.py \
  tests/test_neo4j_capture_idempotency.py \
  tests/test_neo4j_schema.py \
  tests/test_phase8_validation.py
```

Or run the same list through the wrapper:

```bash
RUN_PHASE8=1 bash scripts/run_local_e2e_validation.sh
```

`tests/test_verify_hardening.py` is module-level `pytest.skip`ped ("Legacy hardening patcher tests
retired"), so it contributes nothing to the gate — drop it from the list if you are measuring coverage.
The suites that carry the current reliability work are:

```bash
pytest \
  tests/test_readiness.py \
  tests/test_upload_policy_routes.py \
  tests/test_trusted_session_endpoints.py \
  tests/test_ui_trusted_session_client.py \
  tests/test_ui_status_hardening.py \
  tests/test_meeting_queue.py \
  tests/test_meeting_task_durability.py \
  tests/test_compose_secrets_contract.py
```

## Run browser smoke tests

From `voice-agent`:

```bash
npm run test:ui -- --project=chromium
```

The current Playwright smoke test is `tests-ui/unified-console.spec.ts`: it logs in with the
CI passphrase (`ci-password`), then asserts the dispatch tab renders (AssistX URL field, send
button, auto-dispatch toggle, empty execution trace, task list). It proves the console wiring
only -- it does NOT send anything to AssistX, so it is not Phase 8 evidence for dispatch
(see `voice-agent/docs/phase8_real_world_validation.md`).

It is no longer the only spec. `tests-ui/` now also holds `legacy-status.spec.ts` (shared status
layer and a routed 503 landing in the diagnostics log), `trusted-session.spec.ts` (console trusted
session: grant countdown, server-beats-cache, forget) and `legacy-trust-queue.spec.ts` (the same
trusted-session flows plus meeting-queue depth and a `429` read as "server busy" on the legacy page).
Run them all with `npm run test:ui`, or a single project with `npm run test:ui -- --project=chromium`
(what CI does).

## Start app for manual E2E

From `voice-agent`, after environment variables are set:

```bash
python -m voice_agent.cli serve
```

If the CLI entrypoint differs in the deployed branch, inspect:

```bash
python -m voice_agent.cli --help
```

Open:

```text
http://127.0.0.1:8765
```

## Manual E2E checklist

### 1. Readiness and diagnostics

Check endpoints:

```bash
curl http://127.0.0.1:8765/healthz
curl http://127.0.0.1:8765/readyz
curl http://127.0.0.1:8765/status
curl http://127.0.0.1:8765/tasks/reconcile
curl http://127.0.0.1:8765/system/reconcile/status
```

Expected:

- `/healthz` returns OK, and stays OK even if the artifacts volume is gone (it is liveness only).
- `/readyz` reports config/backend state: `200` with `ok: true` when core local work is possible,
  `503` with `blocking_failures` when it is not. A Neo4j outage must stay `200` / `degraded`.
- `/status` carries the runtime profile, `memory_graph` write readiness, `meeting_queue` depth, and
  the trusted-session store path with live/active counters.
- `/tasks/reconcile` and `/system/reconcile/status` report reconciliation state. These replaced
  `/diagnostics/offline` and `/graph/outbox/status`, which no longer exist.

### 2. Browser UI diagnostics

In the browser UI (console at `/`, legacy page at `/legacy`):

- Confirm the top status pills render (`state` / `net` / `model` / `graph` / `auth` / `session` on the
  console; `statusPill` / `netPill` / `modelPill` / `sessionPill` on the legacy page).
- Confirm the Diagnostics panel renders (`Diagnostics — refresh failures & retries` on the console; the
  status row in the legacy page's Debug Log).
- Confirm the offline queue depth shows in the `net` pill when the device is offline
  (`net: offline (n queued)`).
- Stop Neo4j and confirm the pill degrades and the failure is named in the diagnostics log rather than
  the panel silently going stale.

### 3. Offline recording preservation

In browser devtools or phone airplane mode:

1. Disable network.
2. Create a short recording or transcript-only capture.
3. Save it.
4. Confirm UI says it was saved locally.
5. Refresh the page.
6. Confirm the offline queue item remains.

Expected:

- IndexedDB contains the queued recording.
- UI does not imply it is in Neo4j yet.

### 4. Online retry

1. Restore network.
2. The queued items flush on reconnect (`flushOffline()`), or wait for the foreground sync loop.
3. Confirm the `net` pill returns to `net: online` and the queued count drops to zero.

Expected:

- Each queued item is attempted against `/capture` once and deleted from IndexedDB only on success; a
- failure stays queued for the next flush.
- The per-item `synced_to_neo4j` / `server_graph_pending` / `uploaded_to_sidecar` / `reconciling`
  statuses this document used to list are **not** in the current UI. Neo4j write state is reported
  through `/status` → `memory_graph` and the console's `graph` pill instead.

### 5. Idempotent retry

Use the same queued item or simulate a dropped response:

1. Upload once, reusing the same `client_capture_id` (the console sends one per queued item).
2. Upload again with that same `client_capture_id`.

Expected:

- The server does not create a duplicate `SophiaCapture` node; the `client_capture_id` field is the
  dedupe key.
- Note: there is **no** `GET /capture/by-client-id/{client_capture_id}` route in the current tree. This
  document used to send you there to inspect a stored response; `POST /capture` now owns the dedupe and
  `CaptureIdempotencyStore` is exercised by `tests/test_capture_idempotency.py` at the store level. Do not
  treat the missing route as a regression.

### 6. Graph catch-up reconciliation

With Neo4j restored after outage:

1. Replay the graph outbox:

```bash
python scripts/replay_graph_outbox.py
```

2. In the UI, wait for the next status refresh (or trigger one).
3. Confirm pending browser items reconcile once the server accepts the write. Graph-write state is
   reported through `/status` → `memory_graph` and the console's `graph` pill; `/graph/outbox/status`
   is gone.

## Acceptance criteria

Deployment is acceptable when:

- The hardening behaviour is present in the app factory — there is no patch step to apply, and
  `scripts/apply_hardening_patches.py` / `scripts/check_patch_pipeline.py` must stay absent. CI prints
  "retired; skipping" for both, which is the expected result, not a silent failure.
- `scripts/verify_hardening.py --json` may report MISSING markers: it greps for literal source text that
  refactors have since moved. It is informational. `run_local_e2e_validation.sh` only fails on it when
  `STRICT_HARDENING=1`.
- The behavioural suites pass (`tests/test_verify_hardening.py` is module-skipped and is *not* the gate).
- Playwright specs pass.
- Neo4j schema constraints install successfully.
- Offline capture survives page refresh while disconnected.
- Retry does not duplicate captures.
- Graph-pending state is visible and can reconcile after Neo4j catches up.
- UI diagnostics clearly shows local/server/Neo4j status.

## Known follow-up work

- Move the legacy inline page out of `app.py` into `server/templates/` + `server/static/`, so both UIs
  are served from files (the console already is).
- Optional Background Sync (`registration.sync`) — the service worker precaches the shell and the
  IndexedDB queue flushes on reconnect, but there is no background-sync registration.
- Add richer Playwright coverage for actual IndexedDB queue operations, and for a real browser refresh
  of a running meeting task.
- Add optional WebCrypto encryption for local browser audio blobs.
- Add a production deployment profile for Docker/systemd (`docker-compose.prod.yml` does not exist).
- Add user-facing diagnostics JSON: `/diagnostics/offline` is gone, and `/status` + `/readyz` do not
  currently carry the storage-role summary this document assumed.

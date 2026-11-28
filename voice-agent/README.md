# voice-agent

A lightweight Sophia voice overlay service intended for Hermes-agent workflows.
It keeps voice orchestration (STT/VAD/auth/TTS) separate from the core agent runtime
and supports protocol adaptation for containerized communication.

## Design goals
- Overlay architecture: voice I/O is decoupled from core agent logic.
- Container-friendly protocol: supports native websocket and `hermes_overlay_v1` envelope.
- Low-memory defaults (5-10 GB target): tiny/int8 STT profile, fallback TTS, mock/openai-compatible LLM.

## Quickstart
```bash
pip install -e .
voice-agent serve --host 0.0.0.0 --port 8765 --config configs/dev.yaml
```

## Container deployment
`docker compose` will not start until the three mandatory secrets exist — see
the bootstrap below.
```bash
cd ~/git/Sophia/voice-agent
cp .env.example .env
# fill the "REQUIRED SECRETS" section: one `openssl rand -hex 32` per value
docker compose config          # fail-fast check; errors name any missing secret
docker compose up --build
curl http://127.0.0.1:8765/healthz
curl -i http://127.0.0.1:8765/readyz
curl http://127.0.0.1:8765/status
```

### Mandatory secrets

Compose refuses to render (`${VAR:?...}` fails on unset *and* empty) unless all three
are set, because each one has an insecure fallback in the code:

| Variable | Why it is mandatory |
|----------|---------------------|
| `SOPHIA_ENROLLMENT_TOKEN` | Gates `POST /voiceprints/enroll`. Without it that endpoint accepts anonymous requests from anything reaching port 8765, so a stranger can append clips to a voiceprint. |
| `SOPHIA_SESSION_SECRET` | HMAC key for the `sophia_session` cookie. Unset falls back to `insecure-dev-secret-change-me`, which is in git history, so those cookies are forgeable. |
| `SOPHIA_APP_PASSWORD` | `POST /auth/login` passphrase. Unset falls back to `sophia`. |

```bash
cp .env.example .env
printf 'SOPHIA_ENROLLMENT_TOKEN=%s\nSOPHIA_SESSION_SECRET=%s\nSOPHIA_APP_PASSWORD=%s\n' \
  "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" >> .env
```

Nothing else in the compose environment needs a secret — the webhook HMAC secrets,
`NEO4J_PASSWORD`, and the auto-router key keep their defaults, and `*_FILE`
variables remain available for deployments that mount secrets from files instead
of `.env`. Running the server directly (`voice-agent serve`, no compose) is
unaffected: it still uses the code's fallbacks, so do that only on a loopback
dev box.

Owner override is optional and fail-closed: `SOPHIA_OWNER_OVERRIDE_ENABLED`
defaults to `false`, and enabling it without a token yields `503` on
`/voiceprints/owner-override-enroll`, a hard error from the CLI, and a
non-blocking `degraded` entry in `/readyz`. Details in
[`docs/SECRETS.md`](docs/SECRETS.md).

The container healthcheck probes `/readyz` (not `/healthz`) with a `--start-period`, so the
container is only reported healthy once artifacts, the registry DB, and the capture directory are
actually usable. A Neo4j outage keeps `/readyz` at `200` with `status: "degraded"`, because graph
writes are queued for replay instead of blocking capture/verify.

## Trusted voice sessions

The **server** owns voice trust; the browser only mirrors it.

- An accepted `POST /auth/verify` writes a row to `<artifacts_dir>/trusted_sessions.sqlite` and
  returns a `trusted_session` block (`trusted`, `action`, `expires_at_ms`, `expires_in_ms`, `ttl_ms`).
- `GET /session/status?user_id=&session_id=&device_id=&device_fingerprint=` is the authority. It always
  answers `200` — an untrusted device is a normal answer, not an error — with `trusted` plus a `reason`
  of `active` / `not_found` / `expired` / `rejected`, and `Cache-Control: no-store`.
- `POST /session/clear` forgets one: a device identity clears exactly that session, no identity clears
  every device of the `(user, session)` pair, `all=true` clears the user. Idempotent.
- Both UIs read the server first and fall back to the `localStorage` mirror only when the server cannot
  answer, and only as far as the mirror's own expiry — so a stale local entry can never *add* trust.
  `Forget trusted session` in the UI clears the mirror **and** the server, and replays the server clear
  when the device is offline.

| Variable | Default | Effect |
|----------|---------|--------|
| `SOPHIA_TRUSTED_SESSION_ENABLED` | `true` | Turn the server-side store off entirely (`/session/status` then answers `disabled`) |
| `SOPHIA_TRUSTED_SESSION_TTL_MINUTES` | `10` | How long an accepted verify keeps the device trusted. Each manual Verify pushes the expiry out again; a read-only `/session/status` lookup deliberately does **not** extend it |

## Meeting admission control

`POST /meeting/process` is bounded, so a burst of uploads cannot exhaust CPU/RAM:

| Variable | Default | Effect |
|----------|---------|--------|
| `SOPHIA_MEETING_MAX_CONCURRENCY` | `1` | Meetings processed at once. Serial by default: a meeting holds its decoded clip as float32 PCM (~0.9 GB at the 4 h ceiling) and diarization + whisper is CPU work on a 2-thread box |
| `SOPHIA_MEETING_MAX_QUEUE` | `2` | Meetings allowed to *wait*, FIFO. A queued job holds only its staged upload on disk, never decoded audio |
| `SOPHIA_MEETING_QUEUE_RETRY_AFTER_SECONDS` | `30` | Floor for the `Retry-After` hint, since the server cannot honestly predict when a slot frees |

Past that, `/meeting/process` answers **429** rather than queueing silently:

```json
{
  "ok": false,
  "error": "meeting_queue_full",
  "detail": "...",
  "retry_after_seconds": 30,
  "in_flight": 1,
  "max_concurrency": 1,
  "queued": 2,
  "max_queue": 2
}
```

with `Retry-After` and `X-Meeting-Queue-In-Flight` / `X-Meeting-Queue-Queued` headers. The queue is
checked twice — before the body is staged and again after the upload finishes — and either rejection
deletes the staged file and creates no task row, so a refused request leaks neither disk nor an "eternal
processing" record. An admitted job answers `"state": "running"` or `"state": "queued"`.

Depth is visible at `GET /status` → `meeting_queue`, `GET /meeting/tasks` → `queue`, and
`GET /readyz` → `checks.meeting_queue` (informational — a process correctly shedding meetings is healthy).

Limits worth knowing: the bound is **exact per process**, while the cross-process check reads the shared
task table and can race by up to one admission per process, so a multi-worker deployment should *divide*
the budget (2 workers ⇒ `SOPHIA_MEETING_MAX_CONCURRENCY=1` each, not `2` each). There is no user-facing
cancel endpoint for a running meeting: shutdown cancels jobs and a slot is always freed, but a
cancellation cannot interrupt a worker thread already inside `asyncio.to_thread` (it settles at the next
await).

## Upload limits

Every file-accepting route shares one policy module (`server/upload_limits.py`): a per-route byte cap, an
allowed-suffix and content-type set, and minimum/maximum duration checked after decode. Errors are
`413` too large, `415` unsupported extension/content type, `400` empty upload, `422` outside the duration
bounds. `/auth/verify` and `/auth/voice-login` cap at 15 MB (0.25–60 s), `/capture` and the two
enrollment routes at 50 MB (enrollment 2–30 s), `/meeting/process` at 500 MB (1 s–4 h), and both
websocket audio ingest paths at 50 MB per connection.

Set `SOPHIA_AUDIO_CONVERSION_ENABLED=false` for a wav-only deployment: the readiness ffmpeg check
becomes informational, non-wav uploads to the conversion routes answer `503` naming the variable, and
the meeting worker decodes wav in process instead of shelling out.

## UI status and diagnostics

Both UIs — the console at `/` and the legacy page at `/legacy` — load the same status module
(`/static/sophia-status.js`), so neither has its own idea of what "working" looks like. There is one
visible state pill (`connected` / `degraded` / `offline` / `auth needed` / `processing` / `retrying`),
one bounded log of refresh failures with retry backoff, and one refresh loop. When something looks
stuck, the Diagnostics panel in the console (and the Debug Log on the legacy page) names the failing
dependency instead of failing quietly; `/session/status` is deliberately never served from the service
worker's cache, so a stale `trusted` verdict cannot outlive the session it describes.

The browser specs that exercise this are `tests-ui/legacy-status.spec.ts`,
`tests-ui/trusted-session.spec.ts`, and `tests-ui/legacy-trust-queue.spec.ts`
(`npm install && npx playwright install chromium`, then `npm run test:ui`).

The container config uses `hermes_overlay_v1`, writes artifacts under `/data`,
and keeps the low-memory STT profile (`tiny`, `int8`, two CPU threads).
It also defaults the memory graph to the local Neo4j container exposed on
`bolt://host.docker.internal:7687`, using the `neo4j` database. Browser
Browser captures are written inside the container at `/captures`; the compose file
binds that path to `/media/scott/NAS5/fileserver/audio/sophia-captures` on
this machine.

The capture page also sends context with each saved clip: a stable browser
device id, hashed device fingerprint, user agent, language, timezone, screen
and hardware hints, optional browser geolocation, client IP, and an optional
human activity note. Neo4j stores the useful fields directly on
`SophiaCapture` and links captures to a `Device` node when a device id exists.

When you are ready to train a voiceprint from the graph, provide credentials
at runtime:

```bash
export NEO4J_URI=bolt://host.docker.internal:7687
export NEO4J_USER=neo4j
export NEO4J_PASSWORD=...
export NEO4J_DATABASE=neo4j
export NEO4J_DEFAULT_SPEAKER=scott
docker compose up --build
```

Intent detection defaults to the local heuristic pass-through path. To use a
small draft model for intent classification, expose any OpenAI-compatible
endpoint and set:

```bash
export SOPHIA_INTENT_PROVIDER=hermes
export SOPHIA_INTENT_BASE_URL=http://host.docker.internal:8000
export SOPHIA_INTENT_MODEL=small-draft-model
```

## Hermes integration
Hermes now has a bundled `sophia_voice` plugin in `~/git/hermes-agent`.
Set the sidecar URL before launching Hermes or the dashboard:

```bash
export SOPHIA_VOICE_URL=http://127.0.0.1:8765
hermes dashboard --tui
```

The plugin exposes:
- `sophia_voice_status`
- `sophia_voice_intent`
- `sophia_voice_chat`
- `sophia_voice_events`

The dashboard discovers an optional Sophia Voice tab with sidecar status,
recent voice events, and a transcript box that routes through Sophia's
Hermes-aware voice prompt path.

## SSD staging and auto-ingest

The NAS remains the archive tier. Dashcam videos stay on NAS because that tree
is very large. Audio is staged onto the local S drive SSD so transcription,
speaker work, and graph ingest can run without repeatedly pulling from NAS.

Current local paths:

- NAS audio source: `/media/scott/NAS5/fileserver/audio`
- NAS archive root in the container: `/nas-fileserver`
- S drive SSD staging root: `/mnt/S/sophia-ingest`
- SSD staging root in the container: `/ssd-ingest`
- Staged audio: `/mnt/S/sophia-ingest/audio`
- Drop box for other systems: `/mnt/S/sophia-ingest/dropbox/inbox`

Stage NAS audio to SSD:

```bash
scripts/stage_nas_audio_to_ssd.py \
  --source /media/scott/NAS5/fileserver/audio \
  --dest /mnt/S/sophia-ingest/audio \
  --manifest /mnt/S/sophia-ingest/manifests/staged-audio.jsonl
```

Register staged files in Neo4j `memory` as pending ingest items:

```bash
docker exec voice-agent-sophia-voice-1 python /app/scripts/register_staged_audio.py \
  --manifest /ssd-ingest/manifests/staged-audio.jsonl \
  --uri bolt://host.docker.internal:7687 \
  --user neo4j \
  --password "$NEO4J_PASSWORD" \
  --database memory
```

For files dropped directly onto S from other machines, put them under
`/mnt/S/sophia-ingest/dropbox/inbox`, then run the same staging script with
that inbox as `--source` and a fresh manifest. For machines that can only reach
NAS, drop files into the NAS audio tree and let this machine stage them to S.

For a direct LLM backend, set `llm.provider: hermes` and `llm.base_url` in
the Sophia config to any OpenAI-compatible Hermes endpoint reachable from the
container. In dev, `llm.provider: mock` keeps the service runnable without
keys.

## Offline voice insight layer

Voice identity is handled as a clean graph overlay rather than rewriting the
legacy speaker nodes. Legacy diarization labels such as `SPEAKER_00` are treated
as clusters, not people. The overlay writes `VoiceIdentity`, `VoiceRecording`,
`VoiceSegment`, `VoiceUtterance`, `VoiceSpeakerCluster`, `VoiceTrainingSample`,
and `Voiceprint` nodes into Neo4j `memory`.

The local config lives in `configs/voice_insight.yaml`. It points at legacy
source data in Neo4j `neo4j`, writes promoted insight nodes to Neo4j `memory`,
maps old NAS paths into the container, and stores Scott training clips on the S
drive under `/mnt/S/sophia-ingest/voice-insight/training`.

Initialize and inspect the seed candidates:

```bash
docker exec voice-agent-sophia-voice-1 python /app/scripts/voice_insight.py \
  --config /app/configs/voice_insight.yaml init-schema

docker exec voice-agent-sophia-voice-1 python /app/scripts/voice_insight.py \
  --config /app/configs/voice_insight.yaml training-candidates --identity scott --limit 25
```

Export auditable training clips from configured seeds:

```bash
docker exec voice-agent-sophia-voice-1 python /app/scripts/voice_insight.py \
  --config /app/configs/voice_insight.yaml export-training-clips --identity scott --limit 100
```

Build a real speaker embedding voiceprint after installing the insight extra:

```bash
docker build --build-arg INSTALL_VOICE_INSIGHT_DEPS=1 -t voice-agent-sophia-voice:insight .

docker exec voice-agent-sophia-voice-1 python /app/scripts/voice_insight.py \
  --config /app/configs/voice_insight.yaml build-voiceprint --identity scott
```

Without the insight extra, `build-voiceprint` refuses to create a production
voiceprint. You can pass `--allow-fallback` only for smoke testing the graph
write path; that fallback vector is not suitable for speaker identity.

Build a balanced clone-training dataset from exported identity clips:

```bash
docker exec voice-agent-sophia-voice-1 python /app/scripts/voice_insight.py \
  --config /app/configs/voice_insight.yaml build-clone-dataset --identity scott
```

This emits both `manifest.jsonl` and `metadata.csv` under
`/ssd-ingest/voice-insight/training/<identity>/clone_dataset`, filtering out
too-short/too-long segments and limiting per-recording samples so mixed source
devices (dashcam, phone, recorder WAV) are represented.

For the next-stage auth + response policy objective (authenticate Scott when
detected, otherwise still respond in Scott clone voice), see
`docs/voice_auth_response_plan.md`.

For the multi-device Tommy relay/session-broker design, see
`docs/tommy-relay-architecture.md`. For the operator smoke-test, restart,
handoff, and browser/WebRTC verification checklist, see
`docs/tommy-relay-testing-guide.md`.

## Protocols
`server.protocol` in config controls websocket message parsing:
- `native_ws`: `{type, payload}`
- `hermes_overlay_v1`: `{protocol, frame: {type, payload}, meta}`

CLI replay and mic clients can use either protocol:

```bash
voice-agent replay --url ws://localhost:8765/ws --wav tests/fixtures/sample.wav --user scott --protocol hermes_overlay_v1
voice-agent mic --url ws://localhost:8765/ws --user scott --protocol hermes_overlay_v1
```

## HTTP endpoints
- `GET /healthz` - container liveness (no filesystem, DB, or subprocess work).
- `GET /readyz` - readiness. `200` with `ok: true` when core local work (upload → convert → persist →
  transcribe) is possible; `503` with `blocking_failures` otherwise. Blocking checks: `artifacts_dir`,
  `capture_dir`, `voiceprint_registry` (opens + `quick_check` + required tables), `ffmpeg` (while
  `runtime.audio_conversion_enabled`), `protocol`, `model_config`. Graph/provider/STT-engine/relay/
  owner-override issues are reported under `degraded` and never fail readiness — the container
  healthcheck uses this endpoint.
- `GET /status` - active sessions and runtime profile. Also reports `meeting_queue` and the
  trusted-session store path with live/active counters.
- `GET /session/status` - server-authoritative trusted voice session for this device. Always `200` with
  `trusted` + `reason`, `Cache-Control: no-store`.
- `POST /session/clear` - forget trusted voice sessions (this device, the whole `(user, session)` pair,
  or `all=true` for the user). See [Trusted voice sessions](#trusted-voice-sessions).
- `GET /events?after_id=0&session_id=...` - recent pipeline events.
- `WS /events` - live event stream.
- `POST /intent` - classify transcript and return the Hermes prompt.
- `POST /voice-chat` - classify transcript and run the configured LLM path.
- `POST /meeting/process` - diarize + transcribe + summarize a meeting. Bounded: `429`
  `meeting_queue_full` when saturated. See [Meeting admission control](#meeting-admission-control).
- `GET /meeting/status/{task_id}` - durable state for one meeting job (survives a container restart).
- `GET /meeting/tasks` - task retention view plus live meeting-queue depth.
- `WS /meeting/ws/{task_id}` - `meeting_progress` / `meeting_speakers` / `meeting_segment` for one task.
- `WS /meeting/live-diarize` - streaming PCM16 diarization, per-segment speaker labels.
- `POST /voiceprints/train-neo4j` - train a voiceprint from audio paths in Neo4j.
- `GET /memory-graph/status` - inspect the configured Neo4j memory graph target.

## Tommy relay endpoints
- `POST /relay/devices/register` - register or refresh a telescope/device endpoint. New devices receive a one-time `device_token`; set `SOPHIA_RELAY_ENROLLMENT_TOKEN` or `TOMMY_RELAY_ENROLLMENT_TOKEN` to require enrollment proof.
- `POST /relay/devices/heartbeat` - renew device liveness and active lease state.
- `GET /relay/devices` - list known relay devices without token hashes.
- `POST /relay/devices/{device_id}/trust` - admin-token-protected trust toggle.
- `POST /relay/devices/{device_id}/rotate-token` - admin-token-protected device token rotation; the new raw token is returned once.
- `POST /relay/devices/{device_id}/revoke` - admin-token-protected revocation; revoked devices cannot heartbeat, resume, negotiate WebRTC, or enter fallback promotion.
- `GET /relay/sessions` - list durable relay sessions.
- `POST /relay/sessions/{session_id}/attach` - attach only when the session is unowned/expired/parked, or when a valid resume token is supplied. Active sessions require handoff or force.
- `POST /relay/sessions/{session_id}/resume` - reconnect with `resume_token`, replay missed events/transcripts, and receive a fresh lease.
- `POST /relay/sessions/{session_id}/handoff` - atomically move the active lease to another device and emit revoke/takeover events.
- `POST /relay/sessions/{session_id}/force-handoff` - elevated/manual override path for emergency takeover.
- `POST /relay/sessions/{session_id}/detach` - release an active device lease and park the session.
- `POST /relay/sessions/{session_id}/expire` - manually expire an active lease and promote a fallback device when available.
- `GET /relay/sessions/{session_id}` - inspect active device, state, lease, fallback candidates, missing sequence ranges, and expected sequence.
- `GET /relay/sessions/{session_id}/timeline` - durable event/transcript timeline for replay/debugging.
- `GET /relay/sessions/{session_id}/gaps` - current sequence gap report.
- `POST /relay/sessions/{session_id}/audio` - HTTP fallback for sequenced audio chunks with duplicate rejection and gap detection.
- `POST /relay/sessions/{session_id}/transcript` - persist/emit transcript events and enqueue final text for async assistant processing.
- `POST /relay/sessions/{session_id}/webrtc/offer` - active-lease/device-token-protected durable SDP offer; returns ICE servers, answer/candidate/pending endpoints, and websocket fallback metadata. Negotiation status can be recovered through `/relay/sessions/{session_id}/webrtc/offers/{offer_id}/status`.
- `GET /relay/sessions/{session_id}/webrtc/offers/pending` - admin-token-protected list of unanswered offers for peer/SFU/helper discovery.
- `POST /relay/sessions/{session_id}/webrtc/offers/{offer_id}/answer` - active-lease/device-token-protected SDP answer recording.
- `POST /relay/sessions/{session_id}/webrtc/offers/{offer_id}/candidate` - active-lease/device-token-protected ICE candidate recording.
- `POST /relay/sessions/{session_id}/webrtc/offers/{offer_id}/status` - active-lease/device-token-protected durable negotiation recovery for the originating telescope.
- `WS /relay/sessions/{session_id}/stream` - bidirectional JSON websocket for `audio_chunk`, `transcript`, `heartbeat`, `resume`, event fetch frames, and live relay event push.
- `GET /relay/events?after_id=0&session_id=...` - durable relay event log.
- `GET /relay/live-events` - relay events from the in-process Sophia `EventBus`.
- `GET /relay/health` and `GET /relay/readiness` - relay DB/worker status.

CLI scaffold:

```bash
tommy-relay-agent --relay http://127.0.0.1:8765 --device-id x1-370 register --capability mic --capability speaker
tommy-relay-agent --relay http://127.0.0.1:8765 --device-id x1-370 --device-token dt_... attach
TOMMY_RELAY_ADMIN_TOKEN=... tommy-relay-agent --device-id x1-370 rotate-token
TOMMY_RELAY_ADMIN_TOKEN=... tommy-relay-agent --device-id x1-370 revoke --reason lost-device
```

## Recommended model profile (5-10 GB RAM)
- STT: `faster-whisper tiny` with `int8`, `cpu_threads=2`
- TTS: fallback (or Piper if prebuilt voice is available)
- LLM: external API/OpenAI-compatible endpoint, keep local memory pressure low

## CLI
```bash
voice-agent enroll --user scott --mic --phrases tests/fixtures/enroll_phrases.txt --n 5
voice-agent verify --user scott --mic --seconds 3
voice-agent mic --url ws://localhost:8765/ws --user scott
voice-agent replay --url ws://localhost:8765/ws --wav tests/fixtures/sample.wav --ref tests/fixtures/sample.txt --user scott
voice-agent bench --dataset dataset/manifest.jsonl --out runs/demo --config configs/bench.yaml
voice-agent report --run runs/demo/results.sqlite
voice-agent ingest-auto-ingest --neo4j-uri bolt://localhost:7687 --neo4j-user neo4j --neo4j-pass password --neo4j-database memory --user scott --speaker-name scott
```

Neo4j fingerprint enrollment uses the optional graph extra:

```bash
pip install -e ".[graph]"
```

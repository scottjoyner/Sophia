# Sophia

Current Hermes deployment docs are in `voice-agent/README.md`.
The `voice-agent` service exposes container-ready `/healthz`, `/readyz`,
`/status`, `/events`, `/intent`, `/voice-chat`, and websocket `/ws` endpoints,
plus the reliability surface added since: `/session/status` and `/session/clear`
(server-authoritative voice trust), the shared upload policy on every
file-accepting route, and a bounded meeting queue on `/meeting/process`
(429 `meeting_queue_full` when saturated).

`/healthz` is liveness only. `/readyz` is the readiness gate used by the container
healthcheck: it returns `503` when the service cannot do core local work (artifacts,
capture dir, registry SQLite DB, protocol, model config) and stays `200` with
`status: "degraded"` when only a dependency such as Neo4j is down.

The three mandatory deployment secrets and their bootstrap are in
`voice-agent/docs/SECRETS.md`; `docker compose` refuses to render without them.

Longer-form plans live here: `RELIABILITY_HARDENING_PLAN.md` (the P0/P1/P2
reliability work and its delivered contracts) and `AGENT_DEPLOYMENT_E2E_HANDOFF.md`
(the deployment and end-to-end validation runbook).

```bash
cd voice-agent
docker compose up --build
```

The legacy root README is preserved for the original dictation experiments.

"""Frontend status hardening (reliability plan §6).

Both UIs — the new console (``templates/index.html``) and the legacy page
(``CAPTURE_PAGE`` in ``server/app.py``, served at ``GET /legacy``) — must route
every refresh through the *shared* status module
(``server/static/sophia-status.js``):

* one visible state (connected / degraded / offline / auth needed / processing /
  retrying),
* failures recorded in a visible log panel,
* one consistent exponential-backoff helper,
* one ``refreshTopStatus()`` loop driving the top status icons.

These tests pin the *served* HTML/JS (so a silent ``catch {}`` cannot come back)
and exercise the extracted shared module in node (no browser needed).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from voice_agent.config import AppConfig, PathsConfig
from voice_agent.server.app import create_app

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "voice_agent"
STATIC_MODULE = PACKAGE_ROOT / "server" / "static" / "sophia-status.js"

_NODE = shutil.which("node")
requires_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")

# Refresh functions that used to swallow their errors, per UI.
LEGACY_SILENT_FUNCTIONS = (
    "refreshEventLog",
    "refreshStatus",
    "loadMeetingHistory",
    "loadSpeakers",
    "refreshDispatchStatus",
    "resumeMeetingTask",
    "renderExecutionTrace",
)


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    config = AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
        )
    )
    return TestClient(create_app(config))


def _inline_script(html: str) -> str:
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    assert len(scripts) == 1, "expected exactly one inline script block"
    return scripts[0]


def _function_body(js: str, name: str) -> str:
    """Return the source of ``name`` up to the matching closing brace."""
    start = js.find(name)
    assert start != -1, f"{name} not found in script"
    depth = 0
    for i in range(js.index("{", start), len(js)):
        if js[i] == "{":
            depth += 1
        elif js[i] == "}":
            depth -= 1
            if depth == 0:
                return js[start : i + 1]
    raise AssertionError(f"unbalanced braces for {name}")


# --------------------------------------------------------------------------
# The shared module is really served, and it is really shared
# --------------------------------------------------------------------------


def test_shared_status_module_is_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        r = client.get("/static/sophia-status.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    body = r.text
    assert "SophiaStatus" in body
    for symbol in ("createStatusHub", "refreshTopStatus", "backoffDelay", "STATES"):
        assert symbol in body
    # The six required visible states, spelled once.
    assert "['connected', 'degraded', 'offline', 'auth needed', 'processing', 'retrying']" in body


def test_both_uis_load_the_same_shared_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        assert '<script src="/static/sophia-status.js"></script>' in client.get("/").text
        assert '<script src="/static/sophia-status.js"></script>' in client.get("/legacy").text
        # Served bytes are the same file both pages reference (no second copy).
        served = client.get("/static/sophia-status.js").text
    assert served == STATIC_MODULE.read_text(encoding="utf-8")


def test_service_worker_precaches_the_shared_module() -> None:
    sw = (STATIC_MODULE.parent / "sw.js").read_text(encoding="utf-8")
    assert "/static/sophia-status.js" in sw, "an uncached SW shell would serve stale status code"


# --------------------------------------------------------------------------
# Legacy page (/legacy, inline CAPTURE_PAGE)
# --------------------------------------------------------------------------


def test_legacy_page_surfaces_state_in_the_shared_status_area(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/legacy").text
    # Visible state + net pill, both previously permanent placeholders.
    assert 'id="statusPill"' in html and 'id="netPill"' in html
    assert 'id="statusLog"' in html, "failures need their own visible log panel"
    # The hub owns the pill and repaints the net pill from the shared state.
    assert "StatusApi.createStatusHub({" in html
    assert "pill: statusPill" in html
    assert "log: document.getElementById('statusLog')" in html
    assert "onState: (state, detail) =>" in html
    # Every documented state name is reachable from the legacy page.
    for state in ("hub.ok(", "hub.report(", "hub.busy(", "hub.fail(", "hub.authNeeded("):
        assert state in html, f"legacy page never uses {state}"
    # "offline" is reached through the shared fetch/isOnline path and painted
    # onto the net pill rather than hand-rolled per refresh.
    assert "state === 'offline' ? 'offline' : 'online'" in html


def test_legacy_page_has_one_shared_refresh_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    # Exactly one loop, started once, and no stray setInterval of our own.
    calls = [ln.strip() for ln in js.splitlines() if ln.strip().startswith("hub.start(")]
    assert calls == ["hub.start(REFRESH_MS);"], f"expected one status loop, got {calls}"
    assert "setInterval" not in js
    # Each top status icon is filled by a registered refresher of that loop.
    for scope in ("'graph'", "'events'", "'status'", "'speakers'", "'meeting'", "'assistx'"):
        assert f"hub.register({scope}" in js, f"{scope} is not driven by the shared loop"
    assert "modelPill.textContent" in js
    assert "graph.textContent" in js


def test_legacy_refreshers_report_instead_of_swallowing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    for name in LEGACY_SILENT_FUNCTIONS:
        body = _function_body(js, name)
        assert "catch {}" not in body, f"{name} still swallows errors with an empty catch"
    # The specific paths that were fully silent before.
    assert "hub.fetchJSON('/status', { scope: 'status' })" in js
    assert "hub.fetchJSON('/events?limit=50', { scope: 'events' })" in js
    assert "hub.fetchJSON('/memory-graph/status', { scope: 'graph' })" in js
    assert "hub.fetchJSON('/voiceprints/status', { scope: 'speakers' })" in js
    assert "hub.fetchJSON('/dispatch/status', { scope: 'assistx' })" in js
    # The re-attach path used to `catch (e) { return; }` — now retried + reported.
    resume = _function_body(js, "async function resumeMeetingTask")
    assert "hub.retry(" in resume
    assert "return;" not in resume.split("catch")[1].split("}")[0] or "meetingStatus.textContent" in resume


def test_legacy_uses_the_shared_backoff_for_user_actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    # Hand-rolled per-call backoff would drift from the shared schedule.
    assert re.search(r"\d+\s*\*\s*Math\.pow\(|backoffDelay\s*\(.*attempt", js) is None
    assert "maxAttempts" in js
    assert "SophiaStatus" in js


# --------------------------------------------------------------------------
# New console (templates/index.html)
# --------------------------------------------------------------------------


def test_console_surfaces_state_and_records_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/").text
    assert 'id="statePill"' in html
    assert 'id="diagLog"' in html
    js = _inline_script(html)
    assert "StatusApi.createStatusHub({" in js
    calls = [ln.strip() for ln in js.splitlines() if ln.strip().startswith("hub.start(")]
    assert calls == ["hub.start(STATUS_REFRESH_MS);"], f"expected one status loop, got {calls}"
    for scope in ("'model'", "'graph'", "'assistx'"):
        assert f"hub.register({scope}" in js, f"console {scope} pill is not loop-driven"
    # The three bare `catch {}` blocks of refreshStatus are gone.
    status_body = _function_body(js, "async function fetchModelPill")
    assert "hub.fetchJSON('/status', { scope: 'model' })" in status_body
    assert "catch {}" not in status_body
    events_body = _function_body(js, "async function pollEvents")
    assert "catch {}" not in events_body
    boot_body = _function_body(js, "async function boot")
    assert "hub.fail('auth session'" in boot_body, "an unreachable server must not look like a logout"
    # Meeting re-attach shares the console backoff too.
    assert "hub.retry(" in _function_body(js, "async function resumeMeetingTask")


def test_console_still_honours_its_offline_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hub must not regress the IndexedDB offline queue / net pill."""
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/").text)
    assert "enqueueOffline(" in js and "flushOffline(" in js
    assert "hub.state() === 'offline'" in _function_body(js, "function updateNetPill")


# --------------------------------------------------------------------------
# Extracted scripts must still parse (node --check)
# --------------------------------------------------------------------------


@requires_node
@pytest.mark.parametrize("path", ["/", "/legacy", "/desktop", "/m"])
def test_served_pages_have_parsable_js(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    script = tmp_path / f"{path.strip('/') or 'root'}.js"
    script.write_text(js, encoding="utf-8")
    proc = subprocess.run([_NODE, "--check", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@requires_node
def test_shared_module_parses_and_exports_the_helpers(tmp_path: Path) -> None:
    proc = subprocess.run([_NODE, "--check", str(STATIC_MODULE)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    probe = tmp_path / "probe.js"
    probe.write_text(
        "const api = require(process.argv[2]);\n"
        "const out = {\n"
        "  states: api.STATES,\n"
        "  classes: api.STATES.map(api.stateClass),\n"
        "  d0: api.backoffDelay(0, { jitter: 0 }),\n"
        "  d1: api.backoffDelay(1, { jitter: 0 }),\n"
        "  d5: api.backoffDelay(5, { jitter: 0 }),\n"
        "  jittered: api.backoffDelay(2) > 0,\n"
        "  hasHub: typeof api.createStatusHub === 'function',\n"
        "};\n"
        "process.stdout.write(JSON.stringify(out));\n",
        encoding="utf-8",
    )
    proc = subprocess.run([_NODE, str(probe), str(STATIC_MODULE)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["states"] == ["connected", "degraded", "offline", "auth needed", "processing", "retrying"]
    assert out["classes"] == ["ok", "warn", "bad", "warn", "busy", "warn"]
    # One exponential schedule: doubles, then caps.
    assert (out["d0"], out["d1"]) == (1000, 2000)
    assert out["d5"] == 30000
    assert out["jittered"] and out["hasHub"]


@requires_node
def test_shared_hub_records_failures_and_recovers(tmp_path: Path) -> None:
    """A failing fetch must show a state, log a row, and clear on the next success."""
    harness = tmp_path / "harness.js"
    harness.write_text(
        """
        const api = require(process.argv[2]);
        const rows = [];
        const mkEl = () => ({ className: '', textContent: '', attrs: {}, children: [],
          setAttribute(k, v) { this.attrs[k] = v; },
          insertBefore(node) { this.children.unshift(node); },
          removeChild(node) { this.children = this.children.filter((c) => c !== node); },
          get lastChild() { return this.children[this.children.length - 1]; },
          get firstChild() { return this.children[0]; } });
        const pill = mkEl();
        const log = mkEl();
        global.document = { createElement: () => { const el = mkEl(); el.parentNode = log; return el; } };
        let status = 503;
        global.fetch = async () => ({ ok: status < 400, status, json: async () => ({ detail: 'boom' }) });
        global.navigator = { onLine: true };
        global.setTimeout = setTimeout; global.clearTimeout = clearTimeout;
        const hub = api.createStatusHub({ pill, log, intervalMs: 999999, autoConnect: false, isOnline: () => true });
        hub.register('status', () => hub.fetchJSON('/status', { scope: 'status' }));
        (async () => {
          await hub.refreshTopStatus();
          const failedState = hub.state();
          const failedRows = log.children.length;
          status = 200;
          await hub.refreshTopStatus();
          process.stdout.write(JSON.stringify({
            failedState, recovered: hub.state(),
            failedRows, kinds: log.children.map((c) => c.attrs['data-log-kind']),
            scopes: log.children.map((c) => c.attrs['data-log-scope']),
            pill: pill.textContent,
          }));
        })();
        """,
        encoding="utf-8",
    )
    proc = subprocess.run([_NODE, str(harness), str(STATIC_MODULE)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["failedState"] == "degraded"
    assert out["recovered"] == "connected", "a success must clear the degraded state"
    assert out["failedRows"] == 2, "failure + refresh summary rows expected"
    assert "error" in out["kinds"] and "status" in out["scopes"]
    assert "state:" in out["pill"]


@requires_node
def test_shared_hub_retry_uses_backoff_and_gives_up_visibly(tmp_path: Path) -> None:
    harness = tmp_path / "retry.js"
    harness.write_text(
        """
        const api = require(process.argv[2]);
        const rows = [];
        const mkEl = () => ({ className: '', textContent: '', attrs: {}, children: [],
          setAttribute(k, v) { this.attrs[k] = v; },
          insertBefore(node) { this.children.unshift(node); },
          removeChild(node) { this.children = this.children.filter((c) => c !== node); },
          get lastChild() { return this.children[this.children.length - 1]; } });
        const pill = mkEl(), log = mkEl();
        global.document = { createElement: () => mkEl() };
        global.navigator = { onLine: true };
        const hub = api.createStatusHub({ pill, log, autoConnect: false, isOnline: () => true,
          backoff: { baseMs: 1, factor: 2, maxMs: 4, jitter: 0 } });
        let calls = 0;
        hub.retry('poll', async () => { calls += 1; throw new Error('nope'); },
          { label: 'poll task', maxAttempts: 3 })
          .catch(() => {
            process.stdout.write(JSON.stringify({
              calls, state: hub.state(), detail: hub.detail(),
              scopes: Object.keys(hub.scopes).map((k) => k + '=' + hub.scopes[k].health),
              delays: [0, 1, 2, 3].map((n) => hub.retryDelay(n)),
              mentionsRetry: log.children.some((c) => /retrying in/.test(c.textContent)),
              mentionsGiveUp: log.children.some((c) => /gave up after 3 attempts/.test(c.textContent)),
            }));
          });
        """,
        encoding="utf-8",
    )
    proc = subprocess.run([_NODE, str(harness), str(STATIC_MODULE)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["calls"] == 3, "maxAttempts must be honoured"
    assert out["delays"] == [1, 2, 4, 4], "exponential backoff with a cap"
    assert out["mentionsRetry"] and out["mentionsGiveUp"]
    assert out["state"] == "degraded" and "poll" in out["detail"]


# --------------------------------------------------------------------------
# Endpoint contracts must not have moved
# --------------------------------------------------------------------------


def test_ui_endpoint_contracts_are_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The hardening is client-side only: same paths, methods and payload keys."""
    with _make_client(tmp_path, monkeypatch) as client:
        legacy = _inline_script(client.get("/legacy").text)
        console = _inline_script(client.get("/").text)
        routes = {r.path for r in client.app.routes}
    shared = (
        "/status",
        "/memory-graph/status",
        "/voiceprints/status",
        "/dispatch/status",
        "/dispatch/trace/",
        "/meeting/status/",
    )
    for source in (legacy, console):
        for endpoint in shared:
            assert endpoint in source, f"{endpoint} disappeared from a UI"
    assert "/events?limit=50" in legacy and "/events?after_id=" in console  # unchanged query shapes
    assert "/auth/verify" in legacy and "/auth/verify" in console
    assert "/capture" in legacy and "/capture" in console
    assert "/meeting/history" in legacy and "/meeting/history" in console
    assert "/llm/test" in legacy  # untouched button handler
    # POST bodies are untouched (FormData fields / JSON payload keys).
    assert "form.append('transcript', transcriptEl.value || '')" in legacy
    assert "form.append('summarize', 'true')" in legacy
    assert "client_capture_id" in console
    # The hub is a pure client concern: it adds no server route.
    assert "/static/sophia-status.js" not in routes

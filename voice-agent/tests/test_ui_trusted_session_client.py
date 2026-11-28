"""Browser half of trusted voice sessions (reliability plan P0.1).

The server owns trust: it writes a row on an accepted ``/auth/verify``, answers
``GET /session/status`` (always 200, ``Cache-Control: no-store``) and forgets one
on ``POST /session/clear`` (covered in ``test_trusted_session_endpoints.py``).
None of that helps while the browser keeps its own opinion, so the console used
to have no trusted-session model at all: no device identity on ``/auth/verify``,
nothing on load, nothing shown to the user, and no way to forget.

The rules pinned here:

* the server is asked **first**, on load and on every refresh; the localStorage
  mirror is read only when the server cannot answer,
* an explicit ``Verify`` refreshes both sides (the answer's ``trusted_session``
  block plus a ``/session/status`` read-back),
* "Forget trusted session" clears localStorage *and* calls ``/session/clear``,
* the TTL is honoured client-side so an expired mirror stops counting as trusted
  without a request, while the server stays authoritative,
* the state is surfaced honestly, and no parallel polling/backoff is invented:
  the trusted-session client is driven by the shared status hub from
  ``server/static/sophia-status.js``.

The behavioural half runs the served ``sophia-trust.js`` in node with a fake
transport (no browser needed); the wiring half asserts on the served HTML/JS,
matching the pattern in ``test_ui_status_hardening.py``.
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
STATIC_DIR = PACKAGE_ROOT / "server" / "static"
TRUST_MODULE = STATIC_DIR / "sophia-trust.js"
STATUS_MODULE = STATIC_DIR / "sophia-status.js"
SERVICE_WORKER = STATIC_DIR / "sw.js"
TEMPLATE = PACKAGE_ROOT / "server" / "templates" / "index.html"

_NODE = shutil.which("node")
requires_node = pytest.mark.skipif(_NODE is None, reason="node is not installed")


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


def _strip_js_comments(js: str) -> str:
    """Drop ``//`` comments (string literals in these scripts have no ``//``)."""
    return re.sub(r"//[^\n]*", "", js)


def _run_node(tmp_path: Path, body: str, *modules: Path) -> dict:
    """Run ``body`` in node with the given modules required, return stdout JSON."""
    harness = tmp_path / f"harness-{len(list(tmp_path.glob('harness-*.js')))}.js"
    harness.write_text(
        "const path = require('path');\n"
        + "".join(
            f"const m{i} = require(process.argv[{i + 2}]);\n" for i in range(len(modules))
        )
        + body,
        encoding="utf-8",
    )
    proc = subprocess.run(
        [_NODE, str(harness), *[str(m) for m in modules]],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


# A shared node fixture: a fake localStorage, a controllable clock and a
# recording transport, so the trust model can be exercised without a browser.
_NODE_FIXTURE = """
const T = m0;
function memStorage() {
  const m = Object.create(null);
  return {
    getItem: (k) => (k in m ? m[k] : null),
    setItem: (k, v) => { m[k] = String(v); },
    removeItem: (k) => { delete m[k]; },
    _dump: () => m,
  };
}
function harness(overrides) {
  const o = overrides || {};
  const storage = o.storage || memStorage();
  const clock = { t: o.now == null ? 1700000000000 : o.now };
  const calls = [];
  let offline = false;
  let statusBody = o.status || null;
  const transport = async (url, init) => {
    calls.push({ url: String(url), method: (init && init.method) || 'GET', body: (init && init.body) || '' });
    if (offline) throw new Error('network down');
    if (String(url).indexOf('/session/status') === 0) {
      if (typeof statusBody === 'function') return statusBody();
      if (statusBody === null) throw new Error('no status configured');
      return statusBody;
    }
    if (String(url).indexOf('/session/clear') === 0) return { ok: true, cleared: true, cleared_count: 1 };
    throw new Error('unexpected request ' + url);
  };
  const trust = T.createTrustedSession({
    storage,
    now: () => clock.t,
    request: o.request || transport,
    tickMs: o.tickMs == null ? 0 : o.tickMs,
    userId: o.userId || (() => 'scott'),
    sessionId: o.sessionId || 'console',
    deviceId: o.deviceId,
    deviceFingerprint: o.deviceFingerprint,
    hub: o.hub || null,
  });
  return {
    trust, storage, calls, clock,
    goOffline: () => { offline = true; },
    comeOnline: () => { offline = false; },
    clears: () => calls.filter((c) => c.url === '/session/clear').length,
    setStatus: (body) => { statusBody = body; },
    cached: () => { const raw = storage.getItem(T.STORAGE_KEY); return raw ? JSON.parse(raw) : null; },
  };
}
function active(ms, extra) {
  return Object.assign({
    trusted: true, reason: 'active', expires_in_ms: ms, ttl_ms: ms,
    server_time_ms: 1700000000000, session: { expires_at_ms: 1700000000000 + ms },
  }, extra || {});
}
function untrusted(reason, extra) {
  return Object.assign({
    trusted: false, reason: reason, expires_in_ms: 0, ttl_ms: 600000, server_time_ms: 1700000000000,
  }, extra || {});
}
function pick(s) {
  return { trusted: s.trusted, reason: s.reason, source: s.source,
           remaining: s.expiresInMs, ttl: s.ttlMs, pendingClear: s.pendingClear,
           deviceId: s.deviceId, fingerprint: s.deviceFingerprint, sessionId: s.sessionId };
}
"""


# --------------------------------------------------------------------------
# The module is served, shared, and precached
# --------------------------------------------------------------------------


def test_trust_module_is_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        r = client.get("/static/sophia-trust.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    body = r.text
    for symbol in ("SophiaTrust", "createTrustedSession", "REASON_TEXT", "formatRemaining"):
        assert symbol in body
    # Both server endpoints, and the cache key the forget path has to clear.
    assert "'/session/status'" in body and "'/session/clear'" in body
    assert "'sophia_trusted_session'" in body


def test_console_loads_the_one_shared_trust_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/").text
        served = client.get("/static/sophia-trust.js").text
    assert '<script src="/static/sophia-trust.js"></script>' in html
    assert served == TRUST_MODULE.read_text(encoding="utf-8"), "a second copy of the rules would drift"
    # The page calls the shared factory; the rules themselves are not inlined.
    assert "TrustApi.createTrustedSession({" in html
    assert "REASON_TEXT" not in html and "expires_in_ms" not in html
    assert len(re.findall(r"<script>", html)) == 1


def test_service_worker_precaches_the_module_and_never_caches_session_status() -> None:
    sw = SERVICE_WORKER.read_text(encoding="utf-8")
    assert "/static/sophia-trust.js" in sw, "an offline reload must still load the trust module"
    # /session/status is a live verdict: a cache-first answer could keep saying
    # `trusted: true` after the session died, which is the bug this whole
    # mechanism exists to prevent.
    assert 'NETWORK_ONLY_PREFIXES' in sw
    assert '"/session/"' in sw
    fetch_handler = _function_body(sw, 'self.addEventListener("fetch"')
    assert "NETWORK_ONLY_PREFIXES.some" in fetch_handler
    assert fetch_handler.index("NETWORK_ONLY_PREFIXES.some") < fetch_handler.index("caches.match(req)")


@requires_node
@pytest.mark.parametrize("path", ["/static/sophia-trust.js", "/static/sophia-status.js", "/static/sw.js"])
def test_static_modules_parse(path: str) -> None:
    proc = subprocess.run([_NODE, "--check", str(STATIC_DIR / path.split("/")[-1])], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------
# The console asks the server first, and only then believes its cache
# --------------------------------------------------------------------------


def test_console_asks_the_server_before_rendering_anything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/").text)
    enter = _function_body(js, "async function enterApp")
    refresh_at = enter.index("await trust.refresh()")
    start_at = enter.index("hub.start(STATUS_REFRESH_MS);")
    assert refresh_at < start_at, "trust must be settled from the server before the refresh loop paints pills"
    # The countdown is a repaint, not a poll: it starts after the first answer.
    assert "trust.start()" in enter


def test_trust_refresh_is_driven_by_the_one_shared_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/").text)
    # Registered as a refresher, so refreshTopStatus() owns the polling cadence.
    assert "hub.register('trust', () => trust.refresh())" in js
    # Exactly one status loop, and it is still the hub's.
    calls = [ln.strip() for ln in js.splitlines() if ln.strip().startswith("hub.start(")]
    assert calls == ["hub.start(STATUS_REFRESH_MS);"], f"expected one status loop, got {calls}"
    # No third copy of a poll/backoff schedule for trust: no timer of its own.
    assert "setInterval(trust" not in js and "setTimeout(trust" not in js
    assert re.search(r"trust\.\w+\(\)\s*;?\s*setInterval", js) is None
    assert "Math.pow(" not in js, "trust must not hand-roll a backoff schedule"


def test_manual_verify_refreshes_both_sides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/").text)
    verify = _function_body(js, "async function verifyVoiceCheck")
    # The device identity is what binds the server's row to this browser.
    assert "form.append('device_id', trust.identity().device_id)" in verify
    assert "form.append('device_fingerprint', trust.identity().device_fingerprint)" in verify
    # The answer's own record first (so the mirror is right even if the
    # read-back cannot land), then the authoritative read-back.
    assert "trust.applyVerifyResult(d.trusted_session)" in verify
    assert "trust.refresh()" in verify
    assert verify.index("applyVerifyResult") < verify.index("trust.refresh()")
    # Every verify re-verifies; nothing short-circuits on the cached session.
    assert "await api('/auth/verify'" in verify
    assert "trust.status()" not in verify, "a cached grant must never skip the check"


def test_forget_control_clears_local_and_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/").text
        js = _inline_script(html)
    assert 'id="forgetTrustBtn"' in html
    assert "Forget trusted session" in html
    handler = _function_body(js, "$('forgetTrustBtn').addEventListener")
    assert "await trust.forget()" in handler
    assert "renderTrust(trust.status())" in handler, "forget must repaint the state it changed"


def test_health_panel_and_pill_surface_the_state_honestly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/").text
        js = _inline_script(html)
    # A pill for at-a-glance state, reusing the existing pill classes.
    assert 'id="sessionPill"' in html
    assert "'pill ' + (state_.trusted" in js
    assert "trustLabel(state_)" in js
    # A line in the Voice panel, and a card inside the existing health panel.
    assert 'id="trustStatus"' in html
    assert 'id="voiceHealth"' in html
    assert 'id="trustCard"' in js
    assert "data-trusted=" in js and "data-trust-reason=" in js and "data-trust-remaining-ms=" in js
    # Both "trusted" and the reason-when-not, plus the countdown.
    assert "formatRemaining(s.expiresInMs)" in js
    assert "escapeHtml(s.reasonText)" in js and "escapeHtml(s.reason)" in js
    # Every reason the server can answer has a sentence, and the page shows it.
    reasons = TRUST_MODULE.read_text(encoding="utf-8")
    for reason in ("active", "not_found", "expired", "rejected", "disabled"):
        assert f"{reason}: '" in reasons, f"no explanation for the {reason} verdict"
    health = _function_body(js, "async function refreshVoiceHealth")
    assert "trustCardHtml(trust.status())" in health
    assert "trustHtml + '<div class=\"health-card\"><div class=\"hc-title\">Voiceprint Health</div>'" in health
    # The countdown repaints only the trust card, never re-fetching the panels.
    assert "card.outerHTML = html" in js
    render = _function_body(js, "function renderTrust")
    assert "api(" not in render, "the countdown must not fetch"


def test_other_reasons_are_explained_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/").text)
    # A cache read and a pending server clear are states the user must be told
    # about, otherwise "forgotten" would look like it worked while it did not.
    assert "'server unreachable, showing the local cache'" in js
    assert "'server clear still pending'" in js


# --------------------------------------------------------------------------
# The trust model itself (node, no browser)
# --------------------------------------------------------------------------


@requires_node
def test_server_answer_wins_over_a_cached_grant(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();                       // server grants trust
  const granted = pick(h.trust.status());
  h.setStatus(untrusted('expired'));             // server revokes it
  const revoked = pick(await h.trust.refresh());
  h.setStatus(untrusted('rejected'));
  const rejected = pick(await h.trust.refresh());
  process.stdout.write(JSON.stringify({ granted, revoked, rejected, cached: h.cached() }));
})();
""",
        TRUST_MODULE,
    )
    assert out["granted"] == {**out["granted"], "trusted": True, "reason": "active", "source": "server"}
    # A reachable server that says no must beat a fresh localStorage grant.
    assert out["revoked"]["trusted"] is False and out["revoked"]["reason"] == "expired"
    assert out["revoked"]["source"] == "server"
    assert out["rejected"]["trusted"] is False and out["rejected"]["reason"] == "rejected"
    assert out["cached"]["trusted"] is False, "the cache must not keep the revoked grant"


@requires_node
def test_cache_is_consulted_only_when_the_server_cannot_answer(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();
  const before = h.calls.length;
  h.goOffline();
  const degraded = pick(await h.trust.refresh());
  const urls = h.calls.slice(before).map((c) => c.url);
  // A server that answers `not_found` is an answer: no cache lookup happens,
  // and the state comes from the server.
  h.comeOnline();
  h.setStatus(untrusted('not_found'));
  const denied = pick(await h.trust.refresh());
  process.stdout.write(JSON.stringify({ degraded, urls, denied }));
})();
""",
        TRUST_MODULE,
    )
    assert out["degraded"]["trusted"] is True
    assert out["degraded"]["source"] == "cache", "offline is the only case the cache may answer"
    assert out["denied"]["trusted"] is False and out["denied"]["source"] == "server"
    assert any(u.startswith("/session/status?") for u in out["urls"])


@requires_node
def test_the_server_is_asked_with_the_full_identity(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const storage = memStorage();
  // A profile that has already been here: the persisted ids must be reused.
  storage.setItem(T.DEVICE_KEY, 'dev-1');
  storage.setItem(T.FINGERPRINT_KEY, 'fp-1');
  const h = harness({ storage, status: active(600000) });
  await h.trust.refresh();
  process.stdout.write(JSON.stringify({
    url: h.calls[0].url,
    storageKeys: Object.keys(h.storage._dump()).sort(),
  }));
})();
""",
        TRUST_MODULE,
    )
    # user_id + session_id + device_id + device_fingerprint all address the row
    # /auth/verify wrote; omitting one would silently miss it.
    assert out["url"].startswith("/session/status?")
    for field in ("user_id=scott", "session_id=console", "device_id=dev-1", "device_fingerprint=fp-1"):
        assert field in out["url"], f"{field} missing from the status query"
    assert out["storageKeys"] == [
        "sophia_device_fingerprint",
        "sophia_device_id",
        "sophia_trusted_session",
    ]


@requires_node
def test_device_identity_is_generated_once_and_persisted(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const storage = memStorage();
  const first = T.createTrustedSession({ storage, now: () => 1, request: async () => untrusted('not_found'), tickMs: 0 });
  const a = first.identity();
  const second = T.createTrustedSession({ storage, now: () => 1, request: async () => untrusted('not_found'), tickMs: 0 });
  const b = second.identity();
  process.stdout.write(JSON.stringify({
    a, b, stable: a.device_id === b.device_id && a.device_fingerprint === b.device_fingerprint,
    stored: storage.getItem(T.DEVICE_KEY) === a.device_id && storage.getItem(T.FINGERPRINT_KEY) === a.device_fingerprint,
  }));
})();
""",
        TRUST_MODULE,
    )
    assert out["a"]["device_id"] and out["a"]["device_fingerprint"]
    assert out["stable"], "a regenerated id would orphan the server's row on every reload"
    assert out["stored"]


@requires_node
def test_cache_does_not_leak_across_identities(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const storage = memStorage();
  const mine = harness({ storage, status: active(600000), deviceId: 'dev-1', deviceFingerprint: 'fp-1' });
  await mine.trust.refresh();
  // Same browser profile, different device / user / session: no inheritance.
  // No status is configured, so the transport behaves like a dead server and
  // the cache is the only thing that *could* answer.
  const cases = {};
  for (const [name, opts] of [
    ['device', { deviceId: 'dev-2', deviceFingerprint: 'fp-2' }],
    ['user', { deviceId: 'dev-1', deviceFingerprint: 'fp-1', userId: () => 'scott2' }],
    ['session', { deviceId: 'dev-1', deviceFingerprint: 'fp-1', sessionId: 'mobile' }],
  ]) {
    const other = harness(Object.assign({ storage }, opts));
    cases[name] = pick(await other.trust.refresh());
  }
  process.stdout.write(JSON.stringify(cases));
})();
""",
        TRUST_MODULE,
    )
    for name, snapshot in out.items():
        assert snapshot["trusted"] is False, f"another {name} inherited a trusted session"
        assert snapshot["source"] == "cache"
        assert snapshot["reason"] == "unknown"


@requires_node
def test_expiry_is_honoured_without_a_request(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();
  const before = h.calls.length;
  h.clock.t += 599000;
  const almost = pick(h.trust.status());
  h.clock.t += 2000;                               // past the TTL, no request
  const expired = pick(h.trust.status());
  const cached = h.cached();
  h.clock.t += 60000;
  const stillExpired = pick(h.trust.status());
  process.stdout.write(JSON.stringify({
    before, almost, expired, cached, stillExpired,
    requests: h.calls.length - before,
    remainingText: T.formatRemaining(expired.remaining),
  }));
})();
""",
        TRUST_MODULE,
    )
    assert out["almost"]["trusted"] is True and 0 < out["almost"]["remaining"] <= 1000
    assert out["expired"]["trusted"] is False and out["expired"]["reason"] == "expired"
    assert out["expired"]["source"] == "local"
    assert out["stillExpired"]["trusted"] is False, "an expired mirror must stay expired"
    assert out["requests"] == 0, "expiry must not need a request"
    assert out["cached"]["trusted"] is False, "the dead cache entry must not survive as a grant"


@requires_node
def test_a_trusted_snapshot_without_a_ttl_fails_closed(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: { trusted: true, reason: 'active', expires_in_ms: 0, ttl_ms: 0 } });
  const s = pick(await h.trust.refresh());
  process.stdout.write(JSON.stringify(s));
})();
""",
        TRUST_MODULE,
    )
    assert out["trusted"] is False, "an unbounded session must not be treated as trusted"
    assert out["reason"] == "expired"


@requires_node
def test_verify_result_refreshes_the_mirror_and_a_rejection_drops_it(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  // The server keeps its own verdict in step with what the client just did.
  let granted = false;
  const h = harness({ status: () => (granted ? active(600000) : untrusted('not_found')) });
  const accepted = pick(h.trust.applyVerifyResult(
    { trusted: true, action: 'refreshed', expires_in_ms: 600000, expires_at_ms: 1700000600000, ttl_ms: 600000 }));
  granted = true;
  const afterAccepted = pick(await h.trust.refresh());
  const rejected = pick(h.trust.applyVerifyResult(
    { trusted: false, action: 'cleared', expires_in_ms: 0, ttl_ms: 600000 }));
  const cached = h.cached();
  granted = false;
  const afterRejection = pick(await h.trust.refresh());
  const missing = pick(h.trust.status());
  process.stdout.write(JSON.stringify({ accepted, afterAccepted, rejected, cached, afterRejection, missing }));
})();
""",
        TRUST_MODULE,
    )
    assert out["accepted"]["trusted"] is True and out["accepted"]["reason"] == "active"
    assert out["accepted"]["source"] == "server"
    assert out["afterAccepted"]["trusted"] is True, "the read-back must keep the refreshed grant"
    assert out["rejected"]["trusted"] is False and out["rejected"]["reason"] == "rejected"
    assert out["cached"]["trusted"] is False
    assert out["afterRejection"]["trusted"] is False, "a rejected verify drops trust on both sides"
    assert out["missing"]["trusted"] is False, "an answer without a block must not invent trust"


@requires_node
def test_forget_clears_local_and_server(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();
  const granted = pick(h.trust.status());
  const s = pick(await h.trust.forget());
  const clears = h.calls.filter((c) => c.url === '/session/clear');
  process.stdout.write(JSON.stringify({ granted, s, clears, cached: h.cached(), pending: h.trust.isPendingClear() }));
})();
""",
        TRUST_MODULE,
    )
    assert out["granted"]["trusted"] is True
    assert out["s"]["trusted"] is False and out["s"]["reason"] == "forgotten"
    assert len(out["clears"]) == 1 and out["clears"][0]["method"] == "POST"
    body = json.loads(out["clears"][0]["body"])
    assert set(body) == {"user_id", "session_id", "device_id", "device_fingerprint"}
    assert out["pending"] is False
    assert out["cached"] is None, "localStorage must be emptied, not left holding the grant"


@requires_node
def test_forget_offline_still_forgets_locally_and_replays(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();
  h.goOffline();
  const offline = pick(await h.trust.forget());
  const offlineCached = h.cached();
  const pendingOffline = h.trust.isPendingClear();
  const attempts = h.clears();
  // The server comes back still trusting the device: the owed clear is paid
  // on the next status read, not silently dropped.
  h.comeOnline();
  const replayed = pick(await h.trust.refresh());
  process.stdout.write(JSON.stringify({
    offline, offlineCached, pendingOffline, replayed, attempts, clears: h.clears(),
    pendingAfter: h.trust.isPendingClear(),
  }));
})();
""",
        TRUST_MODULE,
    )
    assert out["offline"]["trusted"] is False and out["offline"]["source"] == "local"
    assert out["offlineCached"]["trusted"] is False, "the local grant must be gone while offline"
    assert out["pendingOffline"] is True, "a forget that could not reach the server must stay pending"
    assert out["replayed"]["trusted"] is False and out["replayed"]["reason"] == "forgotten"
    assert out["clears"] == out["attempts"] + 1, "exactly one replay of the owed clear"
    assert out["pendingAfter"] is False


@requires_node
def test_an_in_flight_poll_cannot_resurrect_a_forgotten_session(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  // A status read that was already in flight when the user hit Forget must not
  // paint trust back on: it describes the world before the decision.
  let release = null;
  let gate = null;
  let mode = 'untrusted';
  const request = async (url, init) => {
    h.calls.push({ url: String(url), method: (init && init.method) || 'GET' });
    if (String(url).indexOf('/session/status') === 0) {
      if (gate) await gate;
      return mode === 'trusted' ? active(600000) : untrusted('not_found');
    }
    return { ok: true, cleared: true, cleared_count: 1 };
  };
  const h = harness({ request, status: () => untrusted('not_found') });
  await h.trust.refresh();
  mode = 'trusted';
  gate = new Promise((r) => { release = r; });
  const inflight = h.trust.refresh();      // starts, and waits inside the transport
  await h.trust.forget();                  // the user forgets while it is in flight
  release();
  await inflight;
  process.stdout.write(JSON.stringify({ after: pick(h.trust.status()), pending: h.trust.isPendingClear() }));
})();
""",
        TRUST_MODULE,
    )
    assert out["after"]["trusted"] is False, "a stale in-flight answer re-granted trust"
    assert out["after"]["reason"] == "forgotten"
    assert out["pending"] is False


@requires_node
def test_a_later_server_grant_wins_again_after_a_forget(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();
  h.goOffline();
  await h.trust.forget();
  h.comeOnline();
  const first = pick(await h.trust.refresh());
  const afterReplay = h.clears();
  // The server is authoritative again: if it (or another tab) grants a fresh
  // session, the client follows it rather than pinning a local veto.
  const second = pick(await h.trust.refresh());
  process.stdout.write(JSON.stringify({
    first, second, afterReplay, clears: h.clears(),
  }));
})();
""",
        TRUST_MODULE,
    )
    assert out["first"]["trusted"] is False and out["first"]["reason"] == "forgotten"
    assert out["clears"] == out["afterReplay"], "the replay happens once, not on every poll"
    assert out["second"]["trusted"] is True and out["second"]["source"] == "server"


@requires_node
def test_state_changes_reach_every_listener(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000), tickMs: 5 });
  const seen = [];
  h.trust.onChange((s) => seen.push([s.trusted, s.reason, s.source]));
  await h.trust.refresh();
  const requestsAfterRefresh = h.calls.length;
  h.clock.t += 700000;                              // expiry transition, no request
  h.trust.start();
  await new Promise((r) => setTimeout(r, 40));
  h.trust.stop();
  const duringTick = h.calls.length - requestsAfterRefresh;
  await h.trust.forget();
  h.trust.stop();
  process.stdout.write(JSON.stringify({ seen, duringTick }));
})();
""",
        TRUST_MODULE,
    )
    assert out["seen"][0] == [True, "active", "server"]
    assert [False, "expired", "local"] in out["seen"], "the local expiry must be announced"
    assert out["seen"][-1] == [False, "forgotten", "server"]
    assert out["duringTick"] == 0, "the countdown timer must never fetch"


@requires_node
def test_broken_listener_cannot_break_the_others(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  let reached = 0;
  h.trust.onChange(() => { throw new Error('panel blew up'); });
  h.trust.onChange(() => { reached += 1; });
  await h.trust.refresh();
  process.stdout.write(JSON.stringify({ reached }));
})();
""",
        TRUST_MODULE,
    )
    assert out["reached"] == 1


@requires_node
def test_a_broken_transport_falls_back_to_the_cache_and_recovers(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  const h = harness({ status: active(600000) });
  await h.trust.refresh();
  h.goOffline();
  const served = pick(await h.trust.refresh());
  h.comeOnline();
  const recovered = pick(await h.trust.refresh());
  process.stdout.write(JSON.stringify({ served, recovered, urls: h.calls.map((c) => c.url.split('?')[0]) }));
})();
""",
        TRUST_MODULE,
    )
    assert out["served"]["source"] == "cache"
    assert out["recovered"]["source"] == "server" and out["recovered"]["trusted"] is True
    assert out["urls"] == ["/session/status"] * 3


@requires_node
def test_countdown_format_is_shared_and_honest(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        _NODE_FIXTURE
        + """
(async () => {
  process.stdout.write(JSON.stringify({
    cases: [0, 1, 999, 1000, 59000, 60000, 60500, 3600000, 3660000, -5, NaN]
      .map((ms) => [ms, T.formatRemaining(ms)]),
    reasons: Object.keys(T.REASON_TEXT).sort(),
  }));
})();
""",
        TRUST_MODULE,
    )
    assert [out_cases[1] for out_cases in out["cases"]] == [
        "0:00", "0:00", "0:01", "0:01", "0:59", "1:00", "1:01", "1h 00m", "1h 01m", "0:00", "0:00",
    ]
    # Every reason the server can answer has a human sentence.
    assert out["reasons"] == ["active", "disabled", "expired", "forgotten", "not_found", "rejected", "unknown"]


# --------------------------------------------------------------------------
# Trust requests ride the shared status hub (no parallel error handling)
# --------------------------------------------------------------------------


@requires_node
def test_trust_requests_go_through_the_shared_hub(tmp_path: Path) -> None:
    out = _run_node(
        tmp_path,
        """
const mkEl = () => ({ className: '', textContent: '', attrs: {}, children: [],
  setAttribute(k, v) { this.attrs[k] = v; },
  insertBefore(node) { this.children.unshift(node); },
  removeChild(node) { this.children = this.children.filter((c) => c !== node); },
  get lastChild() { return this.children[this.children.length - 1]; },
  get firstChild() { return this.children[0]; } });
global.document = { createElement: () => mkEl() };
global.navigator = { onLine: true };
const log = mkEl();
const seen = [];
let offline = false;
global.fetch = async (url) => {
  seen.push(String(url));
  if (String(url).indexOf('/session/status') !== 0) throw new Error('unexpected ' + url);
  if (offline) throw new Error('network down');
  return { ok: true, status: 200, json: async () => ({
    trusted: true, reason: 'active', expires_in_ms: 600000, ttl_ms: 600000, server_time_ms: 1700000000000,
  }) };
};
const hub = m1.createStatusHub({ pill: mkEl(), log, intervalMs: 999999, autoConnect: false, isOnline: () => true });
const storage = Object.create(null);
const store = { getItem: (k) => (k in storage ? storage[k] : null), setItem: (k, v) => { storage[k] = String(v); }, removeItem: (k) => { delete storage[k]; } };
// No `request` seam: the hub is the transport, exactly as the console wires it.
const trust = m0.createTrustedSession({ hub, storage, now: () => 1700000000000, tickMs: 0, userId: () => 'scott' });
hub.register('trust', () => trust.refresh());
(async () => {
  const first = await hub.refreshTopStatus();
  const okState = hub.state();
  offline = true;
  await trust.refresh();
  const degraded = hub.state();
  const rows = log.children.map((c) => [c.attrs['data-log-kind'], c.attrs['data-log-scope'], c.textContent]);
  offline = false;
  await hub.refreshTopStatus();
  process.stdout.write(JSON.stringify({
    urls: seen.map((u) => u.split('?')[0]), failedFirst: first, okState, degraded,
    rows: rows.filter((r) => r[1] === 'trust'), recovered: hub.state(), logCount: hub.logCount(),
  }));
})();
""",
        TRUST_MODULE,
        STATUS_MODULE,
    )
    assert out["urls"] == ["/session/status"] * 3
    assert out["failedFirst"] == 0, "a working /session/status must not fail the refresh"
    assert out["okState"] == "connected"
    # A dead server is reported through the hub (state + diagnostics row), not
    # swallowed into a silent cache read.
    assert out["degraded"] in {"degraded", "offline"}
    assert any(kind == "error" and "network down" in text for kind, _scope, text in out["rows"])
    assert out["recovered"] == "connected", "a success must clear the degraded state"
    assert out["logCount"] >= 1


# --------------------------------------------------------------------------
# Endpoint contracts the client now depends on
# --------------------------------------------------------------------------


def test_client_uses_the_documented_session_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = TRUST_MODULE.read_text(encoding="utf-8")
    with _make_client(tmp_path, monkeypatch) as client:
        routes = {r.path for r in client.app.routes}
        console = client.get("/").text
    assert "/session/status" in routes and "/session/clear" in routes
    # GET for the verdict, POST for the forget — the methods the client assumes.
    assert "send(statusUrl(), {}" in module
    assert "method: 'POST'" in module
    code = _strip_js_comments(_inline_script(console))
    assert "/session/status" not in code and "/session/clear" not in code, "the paths live in the module, not duplicated per call"
    # The status endpoint always answers 200 with a reason, including unknown
    # identities, so the client can treat "no" as data rather than an error.
    with _make_client(tmp_path, monkeypatch) as client:
        r = client.get("/session/status", params={"user_id": "nobody", "session_id": "console"})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json()["trusted"] is False and r.json()["reason"] == "not_found"


def test_the_console_still_has_its_offline_queue_and_login_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The trust work must not regress the hardening from the previous round."""
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/").text
    js = _inline_script(html)
    assert "enqueueOffline(" in js and "flushOffline(" in js
    assert "hub.state() === 'offline'" in _function_body(js, "function updateNetPill")
    boot = _function_body(js, "async function boot")
    assert "hub.fetchJSON('/auth/session', { scope: 'auth session' })" in boot
    assert "hub.fail('auth session'" in boot
    calls = [ln.strip() for ln in js.splitlines() if ln.strip().startswith("hub.start(")]
    assert calls == ["hub.start(STATUS_REFRESH_MS);"]
    assert "pollEvents(); setInterval(pollEvents, 3000);" in js


def test_console_served_js_still_parses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/").text)
    script = tmp_path / "console.js"
    script.write_text(js, encoding="utf-8")
    if _NODE is None:
        pytest.skip("node is not installed")
    proc = subprocess.run([_NODE, "--check", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_template_and_module_are_not_left_with_a_stale_copy() -> None:
    """One implementation: the module is the only place the rules are written."""
    html = TEMPLATE.read_text(encoding="utf-8")
    module = TRUST_MODULE.read_text(encoding="utf-8")
    for duplicated in ("sophia_trusted_session", "/session/clear", "expires_in_ms"):
        assert duplicated not in html, f"{duplicated} belongs to sophia-trust.js only"
        assert duplicated in module

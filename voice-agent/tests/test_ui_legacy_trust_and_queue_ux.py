"""Two UI follow-ups on top of the trusted-session (P0.1) and bounded-meeting
queue (P1.2) work.

**A. The legacy page had no trusted-session client at all.** The console wires
``server/static/sophia-trust.js``; ``CAPTURE_PAGE`` (``GET /legacy``) verified
voice with no device identity (so the server keyed the row with an empty
``device_id``), never asked ``/session/status``, showed nothing, and offered no
way to forget. What is pinned here:

* the legacy page loads the *same* shared module (no second copy of the rules),
* the server is asked **first** on load — the localStorage mirror is read only
  when ``/session/status`` cannot answer, so a cache entry cannot grant trust the
  server withheld,
* ``/auth/verify`` carries the device identity, and every verify refreshes both
  sides (the answer's ``trusted_session`` block plus a read-back),
* "Forget trusted session" clears localStorage **and** ``POST /session/clear``,
* the state is surfaced honestly, including the countdown and the reason when it
  is not trusted,
* and none of it invents a second poll/backoff loop: ``'trust'`` is a refresher of
  the existing ``hub.start(REFRESH_MS)`` loop.

**B. A saturated meeting queue used to read as a generic error string.**
``/meeting/process`` now sheds with 429 + ``Retry-After`` and
``{"ok": false, "error": "meeting_queue_full", ...}``; ``/status`` exposes the
same depth. Both UIs must therefore:

* show depth/limits in the meeting view, so saturation is visible *before* an
  upload rather than only after a refusal,
* render a 429 as an honest "server busy — retry in Ns" affordance, and not as a
  failed upload (no task row exists, so nothing may be "forgotten"),
* and derive both from the ``/status`` read the shared loop already makes, rather
  than adding a third poll.

Pattern follows ``test_ui_status_hardening.py`` / ``test_ui_trusted_session_client.py``:
assertions on the *served* HTML/JS, plus the few behaviours that can be pinned in
node (the shared trust module with a page-supplied identity, and the queue copy
renderers) without a browser.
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
        + "".join(f"const m{i} = require(process.argv[{i + 2}]);\n" for i in range(len(modules)))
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


# --------------------------------------------------------------------------
# A. Legacy page (/legacy): the shared trusted-session client
# --------------------------------------------------------------------------


def test_legacy_loads_the_one_shared_trust_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        legacy = client.get("/legacy").text
        console = client.get("/").text
        served = client.get("/static/sophia-trust.js").text
    assert '<script src="/static/sophia-trust.js"></script>' in legacy
    assert '<script src="/static/sophia-trust.js"></script>' in console
    assert served == TRUST_MODULE.read_text(encoding="utf-8"), "a second copy of the rules would drift"
    # The rules live in the module, not re-implemented in the page.
    code = _strip_js_comments(_inline_script(legacy))
    for duplicated in ("sophia_trusted_session", "/session/clear", "/session/status", "expires_in_ms"):
        assert duplicated not in code, f"{duplicated} belongs to sophia-trust.js only"


def test_legacy_creates_the_trust_client_with_the_shared_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    assert "TrustApi.createTrustedSession({" in js
    block = _function_body(js, "const trust = TrustApi")
    # Requests go through the shared hub, so failures land in the debug log and
    # the state pill like every other refresh — no private transport here.
    assert "hub," in block
    # The page keeps the speaker and session in editable inputs: the client must
    # ask about *those*, or /session/status describes a row that does not exist.
    assert "userId: () => userId.value" in block
    assert "sessionId: () => sessionId.value" in block
    # A missing module degrades loudly instead of pretending to be untrusted.
    assert "Trusted-session module missing" in js


def test_legacy_asks_the_server_before_the_refresh_loop_paints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    boot = _function_body(js, "const startStatusLoops")
    assert "trust.refresh().then(startStatusLoops, startStatusLoops)" in js, "trust must settle from the server first"
    assert "trust.start()" in boot, "the countdown repaint timer starts after the first answer"
    # Registered, not hand-scheduled: the ONE loop refreshes trusted state too.
    assert "hub.register('trust', () => trust.refresh())" in js
    calls = [ln.strip() for ln in js.splitlines() if ln.strip().startswith("hub.start(")]
    assert calls == ["hub.start(REFRESH_MS);"], f"expected one status loop, got {calls}"
    # No third copy of a poll/backoff schedule for trust.
    assert "setInterval" not in js
    assert "setTimeout(trust" not in js and "setInterval(trust" not in js
    assert "Math.pow(" not in js, "trust must not hand-roll a backoff schedule"
    # The countdown repaint is local-only: renderTrust must never fetch.
    assert "fetch(" not in _function_body(js, "function renderTrust")


def test_legacy_verify_carries_the_device_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A verify with no ``device_id`` keys the server's row with an empty one."""
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    verify = _function_body(js, "async function verifyVoice")
    assert "form.append('device_id', trust.identity().device_id)" in verify
    assert "form.append('device_fingerprint', trust.identity().device_fingerprint)" in verify
    # Both sides on every verify: the answer's own record first (so the mirror is
    # right even if the read-back cannot land), then the authoritative read-back.
    assert "trust.applyVerifyResult(data.trusted_session)" in verify
    assert "trust.refresh()" in verify
    assert verify.index("applyVerifyResult") < verify.index("trust.refresh()")
    # A rejection is a loss of trust, not a no-op.
    assert "lastAuthResult" in verify


def test_legacy_forget_control_clears_local_and_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/legacy").text
    assert 'id="forgetTrustBtn"' in html
    assert "Forget trusted session" in html
    handler = _function_body(_inline_script(html), "forgetTrustBtn.onclick")
    assert "await trust.forget()" in handler
    assert "renderTrust(trust.status())" in handler, "forget must repaint the state it changed"


def test_legacy_surfaces_the_trusted_session_honestly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get("/legacy").text
    js = _inline_script(html)
    # A pill for at-a-glance state plus a line in the existing status area.
    assert 'id="sessionPill"' in html
    assert 'id="trustStatus"' in html
    # Both verdicts, and the countdown, spelled as the server's reasons are.
    assert "'session: ' + trustLabel(view)" in js
    assert "'trusted ' + TrustApi.formatRemaining(s.expiresInMs)" in js
    assert "'not trusted — ' + s.reason" in js
    # A cache read and a still-owed clear must be admitted, not hidden.
    assert "'server unreachable, showing the local cache'" in js
    assert "'server clear still pending'" in js
    # Machine-readable too, so a test (or a future panel) can read the verdict.
    render = _function_body(js, "function renderTrust")
    for attr in ("data-trusted", "data-trust-reason", "data-trust-source"):
        assert attr in render
    # Every reason the server can answer has a sentence (the module owns them).
    reasons = TRUST_MODULE.read_text(encoding="utf-8")
    for reason in ("active", "not_found", "expired", "rejected", "disabled", "forgotten"):
        assert f"{reason}: '" in reasons, f"no explanation for the {reason} verdict"


def test_legacy_rereads_when_the_identity_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust is keyed by (speaker, session, device): editing either must re-ask."""
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get("/legacy").text)
    block = _function_body(js, "[userId, sessionId].forEach")
    assert "addEventListener('change'" in block
    assert "hub.refreshNow('trust')" in block, "re-read through the shared refresher, not a private fetch"


@requires_node
def test_shared_module_follows_a_page_supplied_identity(tmp_path: Path) -> None:
    """The legacy page's inputs drive ``/session/status`` and the cache scope.

    Behavioural half of the legacy wiring: if the client asked about a hard-coded
    session, every read would miss the row ``/auth/verify`` just wrote.
    """
    out = _run_node(
        tmp_path,
        """
const T = m0;
(async () => {
  const store = Object.create(null);
  const storage = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  storage.setItem(T.DEVICE_KEY, 'dev-1');
  storage.setItem(T.FINGERPRINT_KEY, 'fp-1');
  const speaker = { value: 'scott' };
  const session = { value: 'mobile' };
  const urls = [];
  const active = () => ({
    trusted: true, reason: 'active', expires_in_ms: 600000, ttl_ms: 600000,
    server_time_ms: 1700000000000, session: { expires_at_ms: 1700000006000 },
  });
  let answer = active();
  const trust = T.createTrustedSession({
    storage,
    now: () => 1700000000000,
    tickMs: 0,
    userId: () => speaker.value,
    sessionId: () => session.value,
    request: async (url) => { urls.push(String(url)); return answer; },
  });
  await trust.refresh();
  const first = urls[0];
  const cachedAfterFirst = JSON.parse(storage.getItem(T.STORAGE_KEY) || '{}');
  // The page's session input is the source of truth for the query.
  session.value = 'kitchen';
  await trust.refresh();
  const second = urls[urls.length - 1];
  // The mirror left behind by another session must not be inherited here.
  storage.setItem(T.STORAGE_KEY, JSON.stringify(cachedAfterFirst));
  const inherited = trust.readCache();
  // ...and the server's grant for this identity still stands after the switch.
  answer = Object.assign(active(), { trusted: false, reason: 'not_found', expires_in_ms: 0 });
  process.stdout.write(JSON.stringify({
    first, second, trusted: cachedAfterFirst.trusted, cachedSession: cachedAfterFirst.session_id,
    inheritedAfterSwitch: inherited,
    status: trust.status(),
  }));
})();
""",
        TRUST_MODULE,
    )
    assert "session_id=mobile" in out["first"] and "user_id=scott" in out["first"]
    for field in ("device_id=dev-1", "device_fingerprint=fp-1"):
        assert field in out["first"], f"{field} missing from the status query"
    assert "session_id=kitchen" in out["second"], "the page's session input must drive the query"
    assert out["cachedSession"] == "mobile"
    assert out["inheritedAfterSwitch"] is None, "a cache entry from another session must not be inherited"
    assert out["status"]["sessionId"] == "kitchen"
    assert out["status"]["trusted"] is True, "the server's grant still stands"


# --------------------------------------------------------------------------
# B. Meeting-queue saturation UX (429 + depth), both UIs
# --------------------------------------------------------------------------

QUEUE_FUNCTIONS = (
    "function meetingQueueDepthText",
    "function renderMeetingQueue",
    "function meetingBusySeconds",
    "function meetingBusyNotice",
    # P1.2 follow-up: the pre-submit affordance is rendered by the same function
    # that draws the depth, so it is part of what the harness has to exercise.
    "function syncMeetingSubmitAffordance",
)


@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_meeting_view_shows_the_queue_depth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get(path).text
    assert 'id="meetingQueue"' in html, "the meeting view needs a place to show depth"
    js = _inline_script(html)
    assert "meetingQueueDepthText" in js and "renderMeetingQueue" in js
    # Depth and limits are rendered from /status, from inside the refresher that
    # already fetches it: saturation costs no second poll.
    assert js.count("fetchJSON('/status'") == 1, "the queue line must ride the existing /status read"
    assert "meeting_queue" in js
    # Saturation is stated, not implied.
    assert "'data-queue-saturated'" in js
    assert "retry_after_seconds" in js


@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_a_429_is_a_busy_affordance_not_a_failed_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    process = _function_body(js, "async function processMeeting")
    assert "res.status === 429" in process, "the shed envelope must be recognised, not thrown as an error"
    branch = process.split("res.status === 429", 1)[1].split("if (!res.ok)", 1)[0]
    assert "meetingBusyNotice(init, res)" in branch, "the panel must get the affordance, not an Error"
    assert "'server busy — retry in '" in js
    # Both honest sources of the wait: the body and the header.
    assert "meetingBusySeconds(init, res)" in process
    assert "retry_after_seconds" in js and "Retry-After" in js
    assert "meeting_queue_full" in js, "the meeting-specific reason must be named"
    # Nothing was uploaded, so nothing may be "forgotten" — a meeting this page
    # is already watching must survive another upload being refused.
    assert "forgetMeetingTask()" not in branch
    assert "showMeetingFailure" not in branch and "'Error: '" not in branch
    # The button comes back so the retry is one click, and the depth is re-read.
    # Ownership of the submit button moved to syncMeetingSubmitAffordance() when the
    # pre-submit affordance landed, so the reset is asserted where it now happens.
    assert "syncMeetingSubmitAffordance()" in process
    assert "meetingSubmitting = false" in process
    assert "renderMeetingQueue(init)" in branch
    assert re.search(r"refresh(QueueDepth|Status)\(\)", branch), "the depth must be re-read after a shed"


@requires_node
@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_queue_copy_is_honest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """Behavioural half: the depth line and the 429 message, as a user sees them."""
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    extracted = tmp_path / f"queue-{path.strip('/') or 'root'}.js"
    extracted.write_text("\n".join(_function_body(js, name) for name in QUEUE_FUNCTIONS), encoding="utf-8")
    out = _run_node(
        tmp_path,
        """
const fs = require('fs');
// Both pages render into one node: the console via $('meetingQueue') and its
// `state` object, the legacy page via its own element references and globals.
// Everything either renderer touches is defined here, so the same extracted
// source is exercised whichever page it came from.
const box = { textContent: '', style: {}, title: '', disabled: false, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } };
const btn = { title: '', disabled: false, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; } };
const $ = (id) => (id === 'meetingQueue' ? box : (id === 'processMeetingBtn' ? btn : null));
const meetingQueue = box;
const processMeetingBtn = btn;
const meetingFile = { files: [{ name: 'standup.wav' }] };
let meetingSubmitting = false;
// The console keeps these on `state`, the legacy page as page globals.
const state = { meetingSubmitting: false, meetingQueueSaturated: false, meetingQueueSnapshot: null };
let meetingQueueSaturated = false, meetingQueueSnapshot = null;
const api = eval(fs.readFileSync(process.argv[2], 'utf8')
  + '\\n;({ meetingQueueDepthText, renderMeetingQueue, meetingBusySeconds, meetingBusyNotice, syncMeetingSubmitAffordance })');
const idle = { in_flight: 0, max_concurrency: 1, queued: 0, max_queue: 2, capacity: 3, accepting: true, saturated: false, retry_after_seconds: 30 };
const full = { in_flight: 1, max_concurrency: 1, queued: 2, max_queue: 2, capacity: 3, accepting: false, saturated: true, retry_after_seconds: 30 };
const shed = { ok: false, error: 'meeting_queue_full', in_flight: 1, max_concurrency: 1, queued: 2, max_queue: 2, retry_after_seconds: 45 };
const limited = { ok: false, error: 'rate_limited', detail: 'Too many requests for /meeting/process; retry later.', retry_after_seconds: 120 };
const out = {};
renderMeetingQueue(idle, true);
out.idle = box.textContent; out.idleAttr = box.attrs['data-queue-saturated'];
out.idleLimits = box.attrs['data-queue-limits'];
// Pre-submit affordance: an idle queue leaves the button alone.
out.idleTitle = btn.title; out.idleBlocked = btn.attrs['data-queue-saturated'] || null; out.idleDisabled = btn.disabled;
renderMeetingQueue(full, true);
out.full = box.textContent; out.fullAttr = box.attrs['data-queue-saturated'];
out.fullLimits = box.attrs['data-queue-limits'];
// The saturation a click would meet is on the control *before* the click.
out.fullTitle = btn.title; out.fullBlocked = btn.attrs['data-queue-saturated'] || null; out.fullDisabled = btn.disabled;
renderMeetingQueue({}, true);
out.missing = box.textContent;
renderMeetingQueue(full, true);
renderMeetingQueue(limited);
out.keptAfter429 = box.textContent;
out.depth = api.meetingQueueDepthText(full);
out.shedSeconds = api.meetingBusySeconds(shed, null);
out.shedNotice = api.meetingBusyNotice(shed, null);
out.headerSeconds = api.meetingBusySeconds({}, { headers: { get: () => '17' } });
out.headerNotice = api.meetingBusyNotice({}, { headers: { get: () => '17' } });
out.limitedNotice = api.meetingBusyNotice(limited, null);
process.stdout.write(JSON.stringify(out));
""",
        extracted,
    )
    # Depth before submitting: how full, and against which limits.
    assert out["depth"] == "1/1 running · 2/2 queued"
    assert "0/3 in use" in out["idle"] and "accepting" in out["idle"]
    assert out["idleAttr"] == "false"
    assert out["idleLimits"] == "1+2", "the configured limits must be on the line, not just the depth"
    assert "3/3 in use" in out["full"] and "refused" in out["full"] and "retry in 30s" in out["full"]
    assert out["fullAttr"] == "true"
    assert out["fullLimits"] == "1+2"
    # Pre-submit: saturation is on the submit control too, before any 429 — but it
    # is a warning, not a lock. A stale depth must not refuse an upload the server
    # would accept, so the button stays enabled and the reason rides on the title.
    assert out["fullBlocked"] == "true"
    assert "queue is full" in out["fullTitle"].lower()
    assert "1/1 running" in out["fullTitle"] and "2/2 queued" in out["fullTitle"]
    assert "30s" in out["fullTitle"], "the affordance must name the wait, not just the state"
    assert out["fullDisabled"] is False, "a snapshot must never lock the user out of an upload"
    assert out["idleBlocked"] is None and out["idleTitle"] == ""
    assert out["idleDisabled"] is False
    # A server that reports no depth says so rather than showing a made-up 0.
    assert "not reported" in out["missing"]
    # A 429 body without depth must not erase a line that is still true.
    assert "in use" in out["keptAfter429"]
    # The shed envelope names the wait, the reason and the fact nothing ran.
    assert out["shedSeconds"] == 45
    assert out["shedNotice"].startswith("server busy — retry in 45s")
    assert "meeting worker queue is full" in out["shedNotice"]
    assert "Nothing was uploaded" in out["shedNotice"]
    # `Retry-After` is the fallback when the body is silent about the wait.
    assert out["headerSeconds"] == 17 and "retry in 17s" in out["headerNotice"]
    # The rate limiter shares the envelope, so it gets the same affordance.
    assert out["limitedNotice"].startswith("server busy — retry in 120s")
    assert "shedding load" in out["limitedNotice"]


def test_status_reports_the_queue_the_uis_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The endpoint contract both pages now depend on."""
    with _make_client(tmp_path, monkeypatch) as client:
        body = client.get("/status").json()
        routes = {r.path for r in client.app.routes}
    queue = body["meeting_queue"]
    for key in ("in_flight", "queued", "max_concurrency", "max_queue", "capacity", "accepting", "saturated", "retry_after_seconds"):
        assert key in queue, f"/status no longer reports {key}"
    assert queue["max_concurrency"] >= 1 and queue["max_queue"] >= 0
    assert queue["capacity"] == queue["max_concurrency"] + queue["max_queue"]
    assert "/meeting/process" in routes and "/status" in routes


def test_a_saturated_queue_sheds_the_envelope_the_uis_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real 429, against a queue that is genuinely full.

    Everything the two pages read out of a shed body must be in the body the
    route actually sends — this is the drift guard for the affordance.
    """
    monkeypatch.setenv("SOPHIA_APP_PASSWORD", "test-pass")
    monkeypatch.setenv("SOPHIA_SESSION_SECRET", "test-secret")
    config = AppConfig(
        paths=PathsConfig(
            artifacts_dir=str(tmp_path / "runs"),
            workspace_dir=str(tmp_path / "workspace"),
        )
    )
    with TestClient(create_app(config)) as client:
        tasks = client.app.state.meeting_tasks
        # Durable active rows are part of the admission bound, so these fill it
        # without needing a real meeting to run.
        capacity = client.app.state.meeting_queue.capacity
        for n in range(capacity):
            tasks.create(f"busy-{n}")
        assert client.app.state.meeting_queue.saturated() is True
        before = tasks.summary()["counts"]["total"]

        response = client.post(
            "/meeting/process",
            files={"audio": ("meeting.wav", b"RIFF$\x00\x00\x00WAVEfmt ", "audio/wav")},
            data={"summarize": "true"},
        )
        payload = response.json()
        # A shed request is not a task: no new row, and nothing left staged.
        assert tasks.summary()["counts"]["total"] == before, "a refused upload must not create a task row"
        assert list((tmp_path / "runs" / "tmp").glob("meeting_*")) == []
        assert client.app.state.meeting_queue.snapshot()["rejected"] >= 1
        console = _inline_script(client.get("/").text)
        legacy = _inline_script(client.get("/legacy").text)

    assert response.status_code == 429
    assert response.headers["retry-after"] == str(payload["retry_after_seconds"])
    assert payload["ok"] is False and payload["error"] == "meeting_queue_full"
    assert payload["retry_after_seconds"] > 0
    # Exactly what the renderers need; capacity/saturated/accepting are optional
    # because both pages fall back (sum the limits, and read `error`).
    required = {"error", "retry_after_seconds", "in_flight", "max_concurrency", "queued", "max_queue"}
    assert required <= set(payload), f"the shed body lost {sorted(required - set(payload))}"
    # And the pages really do read those names (no invented/renamed fields).
    for js in (console, legacy):
        for key in required - {"error", "retry_after_seconds"}:
            assert f"snap.{key}" in js or f".{key}" in js, f"the UI reads a field the body does not send: {key}"
        assert "meeting_queue_full" in js and "retry_after_seconds" in js


# --------------------------------------------------------------------------
# C. User-facing cancel (POST /meeting/cancel) in both UIs
# --------------------------------------------------------------------------


# `renderMeetingCancel` is the whole behavioural surface of the affordance and is
# run in node below; `cancelMeetingTask` is only asserted on, never executed.
CANCEL_FUNCTIONS = ("function renderMeetingCancel",)
CANCEL_FLOW = "async function cancelMeetingTask"


@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_both_meeting_views_expose_a_cancel_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        html = client.get(path).text
        routes = {r.path for r in client.app.routes}
    assert 'id="cancelMeetingBtn"' in html, "a running meeting needs a way to stop it"
    assert html.count('id="cancelMeetingBtn"') == 1, "one control, not one per panel"
    # Hidden by default: cancel is only offered for a task that exists and is live.
    button = html.split('id="cancelMeetingBtn"', 1)[1].split(">", 1)[0]
    assert "hidden" in button, f"the cancel control must start hidden, got: {button}"
    assert "/meeting/cancel" in routes, "the page offers a cancel the server does not serve"


@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_cancel_is_wired_to_the_meeting_task_being_watched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    cancel = _function_body(js, CANCEL_FLOW)
    # The task id comes from the watch, not from a second source of truth, and is
    # posted as the route's body.
    assert "/meeting/cancel" in cancel
    assert "JSON.stringify({ task_id:" in cancel
    assert "'/meeting/cancel'" in cancel or '"/meeting/cancel"' in cancel
    # Cancellable states only: queued/processing, not a settled one.
    renderer = _function_body(js, "function renderMeetingCancel")
    assert "meetingTaskActive" in renderer, "cancel must be tied to the live-task predicate"
    assert "cancel_requested" in renderer, "a cancel already in flight is not re-offered"
    assert "record.task_id === taskId" in renderer, "only the task on screen may be cancelled"
    assert "btn.hidden = !taskId" in renderer or "cancelMeetingBtn.hidden = !taskId" in renderer
    # Disabled while the request is in flight, and the flag follows the disabled
    # state so a test (or a user) never sees "cancellable" on a dead button.
    assert ".disabled = !offerable" in renderer
    assert "offerable = live && !" in renderer
    # And the button is offered as soon as a task is being followed.
    follow = _function_body(js, "async function followMeetingTask")
    assert "renderMeetingCancel({" in follow, "following a task must offer the cancel"
    assert "renderMeetingCancel(null)" in follow, "settling must take the affordance away again"


@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_cancel_handles_every_answer_the_route_can_give(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """202/200 accepted, 404 gone, 409 already finished, anything else reported.

    None of these may be reported as a plain error string: 404 and 409 are normal
    outcomes of a client whose task moved on without it.
    """
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    cancel = _function_body(js, CANCEL_FLOW)
    assert "res.status === 404" in cancel, "a pruned task is not an error"
    assert "res.status === 409" in cancel, "an already-terminal task must settle, not throw"
    assert "!res.ok" in cancel, "a real failure still has to be reported"
    # The honest split: a queued task is already gone, a running one is not yet.
    assert "body.settled" in cancel
    assert "next checkpoint" in cancel, "a running cancel must not claim to be instant"
    # The id comes from the single owner of the running task (never a second
    # source of truth), and a second click while one is in flight is refused.
    assert "state.meetingTaskId" in cancel or "meetingTaskWatching" in cancel
    assert "state.meetingCancelling" in cancel or "meetingCancelling" in cancel


@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_the_meeting_view_settles_from_the_cancel_terminal_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """`WS /meeting/ws/{task_id}` closes the cancel; the panel must follow it.

    Two halves: the stream treats `cancelled` as terminal (a third step beside
    `done`/`error`), and the settled record is rendered as a cancellation rather
    than as "Error:".
    """
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    watch = _function_body(js, "function watchMeetingTask")
    assert "p.cancelled" in watch, "the terminal frame must close the stream"
    assert "err.cancelled" in watch, "the settled record must say *why* it stopped"
    assert "rec.cancel_requested === true" in watch and "rec.step === 'cancelled'" in watch
    follow = _function_body(js, "async function followMeetingTask")
    assert "showMeetingCancelled" in follow
    # A cancel is not a failure: it must not be painted as one.
    cancelled = _function_body(js, "function showMeetingCancelled")
    assert "'Error: '" not in cancelled
    assert "forgetMeetingTask()" in cancelled, "a cancelled task will never progress again"
    assert "renderMeetingCancel(null)" in cancelled, "the affordance goes when the task settles"
    # Re-attaching after a reload finds a cancelled task settled, not failed.
    resume = _function_body(js, "async function resumeMeetingTask")
    assert "t.cancel_requested === true" in resume or "t.step === 'cancelled'" in resume
    assert "showMeetingCancelled" in resume


@requires_node
@pytest.mark.parametrize("path", ["/", "/legacy"])
def test_cancel_affordance_renders_the_states_a_user_can_see(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Behavioural half: which states offer cancel, and is it enabled."""
    with _make_client(tmp_path, monkeypatch) as client:
        js = _inline_script(client.get(path).text)
    extracted = tmp_path / f"cancel-{path.strip('/') or 'root'}.js"
    # renderMeetingCancel reads `meetingTaskActive`, the task predicate both pages
    # share, so it is extracted alongside it.
    extracted.write_text(
        "\n".join(
            _function_body(js, name)
            for name in ("const meetingTaskActive", *CANCEL_FUNCTIONS)
        ),
        encoding="utf-8",
    )
    out = _run_node(
        tmp_path,
        """
const fs = require('fs');
const btn = { hidden: true, disabled: true, textContent: '', attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } };
// The console reaches the control through $(), the legacy page through its own
// element reference; both resolve to the same stub node.
const $ = (id) => (id === 'cancelMeetingBtn' ? btn : null);
const cancelMeetingBtn = btn;
// The console keeps the watched task on `state`, the legacy page in a page global.
// Both names resolve to the same watched id so the extracted renderer runs either way.
const state = { meetingTaskId: 't1', meetingCancelling: false };
let meetingTaskWatching = 't1', meetingCancelling = false;
const api = eval(fs.readFileSync(process.argv[2], 'utf8')
  + '\\n;({ renderMeetingCancel })');
const out = {};
// No task being watched: nothing to cancel, and no control on screen.
state.meetingTaskId = null; meetingTaskWatching = null;
api.renderMeetingCancel({ task_id: 't1', status: 'processing' });
out.noTask = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
// A live task: offered and enabled.
state.meetingTaskId = 't1'; meetingTaskWatching = 't1';
api.renderMeetingCancel({ task_id: 't1', status: 'processing' });
out.live = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
api.renderMeetingCancel({ task_id: 't1', status: 'queued' });
out.queued = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
// A settled task: never cancellable, whatever the caller passes.
api.renderMeetingCancel({ task_id: 't1', status: 'completed' });
out.completed = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
api.renderMeetingCancel({ task_id: 't1', status: 'interrupted' });
out.interrupted = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
// A cancel already in flight: the record says so, and the control must not offer
// a second one.
api.renderMeetingCancel({ task_id: 't1', status: 'processing', cancel_requested: true });
out.inFlight = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
// And while the request is out, the control is disabled even on a live record.
state.meetingCancelling = true; meetingCancelling = true;
api.renderMeetingCancel({ task_id: 't1', status: 'processing' });
out.pendingRequest = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
state.meetingCancelling = false; meetingCancelling = false;
// Someone else's task must not be cancellable through this panel.
api.renderMeetingCancel({ task_id: 't2', status: 'processing' });
out.foreign = { hidden: btn.hidden, disabled: btn.disabled, attr: btn.attrs['data-cancellable'] };
process.stdout.write(JSON.stringify(out));
""",
        extracted,
    )
    assert out["noTask"] == {"hidden": True, "disabled": True, "attr": "false"}
    assert out["live"] == {"hidden": False, "disabled": False, "attr": "true"}
    assert out["queued"] == {"hidden": False, "disabled": False, "attr": "true"}
    # A finished meeting offers nothing, in either settled shape.
    assert out["completed"]["attr"] == "false" and out["completed"]["disabled"] is True
    assert out["interrupted"]["attr"] == "false" and out["interrupted"]["disabled"] is True
    # In flight or not this panel's task: not offered.
    assert out["inFlight"]["disabled"] is True and out["inFlight"]["attr"] == "false"
    assert out["foreign"]["disabled"] is True and out["foreign"]["attr"] == "false"
    # A live task, but a cancel request already out: visible, disabled, no second.
    assert out["pendingRequest"]["hidden"] is False
    assert out["pendingRequest"]["disabled"] is True
    assert out["pendingRequest"]["attr"] == "false"

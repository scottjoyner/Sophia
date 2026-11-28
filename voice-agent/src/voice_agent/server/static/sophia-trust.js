/* Sophia trusted-session client (reliability plan P0.1 — browser half).
 *
 * The *server* owns trust: it writes a row on an accepted `/auth/verify`,
 * answers `GET /session/status`, and forgets one on `POST /session/clear`.
 * This file is only the browser's mirror of that, and the mirror is
 * deliberately asymmetric:
 *
 *   server answered   -> the answer is the truth; it is cached and shown
 *   server silent     -> the cache may be shown, but only until it expires
 *
 * So a localStorage entry can never *add* trust the server did not grant, and
 * one that timed out stops counting as trusted without waiting for a request.
 * A cached record is also scoped to the (user, session, device) identity that
 * wrote it, so a different user or browser profile cannot inherit it.
 *
 *   const trust = SophiaTrust.createTrustedSession({ hub, userId: () => id });
 *   hub.register('trust', () => trust.refresh());   // driven by the ONE loop
 *   await trust.refresh();                          // server-first on load
 *   trust.onChange(renderTrustCard); trust.start();  // countdown repaint
 *   trust.forget();                                 // localStorage + server
 *
 * `userId` and `sessionId` each accept a value or a getter, so a page that keeps
 * either in an input asks about the identity its last `/auth/verify` used.
 *
 * There is deliberately no polling or backoff in here: every request goes
 * through the shared status hub (SophiaStatus), so this file owns no loop of
 * its own apart from the 1s repaint that drives the countdown. That timer only
 * re-reads local state — it never fetches, so it cannot grant trust.
 */
(function (global) {
  'use strict';

  var STORAGE_KEY = 'sophia_trusted_session';
  var DEVICE_KEY = 'sophia_device_id';
  var FINGERPRINT_KEY = 'sophia_device_fingerprint';
  var STATUS_PATH = '/session/status';
  var CLEAR_PATH = '/session/clear';
  var SCOPE = 'trust';
  var FORGET_SCOPE = 'trust forget';
  var CACHE_VERSION = 1;

  var REASON_TEXT = {
    active: 'server trusts this device',
    not_found: 'no trusted session on the server for this device',
    expired: 'the trusted session expired',
    rejected: 'the last voice verification was rejected',
    disabled: 'trusted sessions are disabled on the server',
    forgotten: 'forgotten on this device',
    unknown: 'not verified yet',
  };

  function num(value) {
    var n = Number(value);
    return isFinite(n) ? n : 0;
  }

  function text(value) {
    return value === null || value === undefined ? '' : String(value);
  }

  function defaultNow() {
    return Date.now();
  }

  /* "9:58" / "1h 04m" — one countdown format for every surface that shows one. */
  function formatRemaining(ms) {
    var total = Math.max(0, Math.round(num(ms) / 1000));
    var hours = Math.floor(total / 3600);
    var mins = Math.floor((total % 3600) / 60);
    var secs = total % 60;
    if (hours) return hours + 'h ' + (mins < 10 ? '0' : '') + mins + 'm';
    return mins + ':' + (secs < 10 ? '0' : '') + secs;
  }

  /* localStorage throws in private mode / blocked third-party storage; the UI
   * must still run, it just cannot cache. */
  function defaultStorage() {
    try {
      if (global.localStorage) {
        var probe = '__sophia_probe__';
        global.localStorage.setItem(probe, '1');
        global.localStorage.removeItem(probe);
        return global.localStorage;
      }
    } catch (err) {
      /* fall through to memory */
    }
    var mem = Object.create(null);
    return {
      getItem: function (k) { return Object.prototype.hasOwnProperty.call(mem, k) ? mem[k] : null; },
      setItem: function (k, v) { mem[k] = text(v); },
      removeItem: function (k) { delete mem[k]; },
    };
  }

  function readKey(storage, key) {
    try { return text(storage.getItem(key)).trim(); } catch (err) { return ''; }
  }

  function writeKey(storage, key, value) {
    try { storage.setItem(key, value); } catch (err) { /* caching is optional */ }
  }

  function dropKey(storage, key) {
    try { storage.removeItem(key); } catch (err) { /* nothing to do */ }
  }

  /* FNV-1a: a device *tag* for the session key, not a secret and not a
   * credential — the server only bounds it and hashes the composite key. */
  function hash32(input) {
    var h = 0x811c9dc5;
    for (var i = 0; i < input.length; i++) {
      h ^= input.charCodeAt(i);
      h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
    }
    return ('00000000' + h.toString(16)).slice(-8);
  }

  function randomId() {
    if (global.crypto && typeof global.crypto.randomUUID === 'function') return global.crypto.randomUUID();
    return Date.now().toString(36) + Math.random().toString(36).slice(2, 12);
  }

  /* Stable for the life of the browser profile: a random id that survives
   * reloads, so `/auth/verify` and `/session/status` address the same row. */
  function ensureDeviceId(storage) {
    var id = readKey(storage, DEVICE_KEY);
    if (id) return id;
    id = 'web-' + randomId();
    writeKey(storage, DEVICE_KEY, id);
    return id;
  }

  /* Computed once and then pinned: a UA/OS update must not silently orphan the
   * server row (the next status read would then report `not_found` for a device
   * the server still trusts, which reads to the user as "forgotten"). */
  function ensureFingerprint(storage) {
    var fp = readKey(storage, FINGERPRINT_KEY);
    if (fp) return fp;
    var nav = global.navigator || {};
    var tz = '';
    try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (err) { /* unknown tz */ }
    fp = hash32([text(nav.userAgent), text(nav.language), text(nav.platform), tz].join('|'));
    writeKey(storage, FINGERPRINT_KEY, fp);
    return fp;
  }

  function createTrustedSession(options) {
    var opts = options || {};
    var hub = opts.hub || null;
    var storage = opts.storage || defaultStorage();
    var now = typeof opts.now === 'function' ? opts.now : defaultNow;
    var tickMs = opts.tickMs == null ? 1000 : num(opts.tickMs);
    var request = typeof opts.request === 'function' ? opts.request : null;

    /* Both identity fields take a value *or* a getter. The console passes
     * constants, but the legacy page keeps the speaker and session in editable
     * inputs, and `/session/status` has to ask about the same identity the last
     * `/auth/verify` wrote — otherwise the answer describes a row that does not
     * exist and trust always reads as `not_found`. */
    function identityField(name, fallback) {
      var given = typeof opts[name] === 'function' ? opts[name]() : opts[name];
      return text(given).trim() || fallback;
    }

    function userId() {
      return identityField('userId', 'scott');
    }

    function sessionId() {
      return identityField('sessionId', 'console');
    }

    var deviceId = text(opts.deviceId).trim() || ensureDeviceId(storage);
    var fingerprint = text(opts.deviceFingerprint).trim() || ensureFingerprint(storage);

    function identity() {
      return {
        user_id: userId(),
        session_id: sessionId(),
        device_id: deviceId,
        device_fingerprint: fingerprint,
      };
    }

    function statusUrl() {
      var id = identity();
      var parts = [];
      Object.keys(id).forEach(function (key) {
        parts.push(encodeURIComponent(key) + '=' + encodeURIComponent(id[key]));
      });
      return STATUS_PATH + '?' + parts.join('&');
    }

    /* Every request is the hub's, so a failure lands in the diagnostics log and
     * the shared state pill exactly like every other refresh. */
    function send(url, init, scope) {
      if (request) return request(url, init);
      if (!hub) return Promise.reject(new Error('no transport'));
      var body = init || {};
      body.scope = scope;
      return hub.fetchJSON(url, body);
    }

    var state = {
      trusted: false,
      reason: 'unknown',
      source: 'none',
      expiresInMs: 0,
      expiresAtMs: 0,
      ttlMs: 0,
      serverTimeMs: 0,
      syncedAtMs: 0,
      action: '',
    };
    var pendingClear = false;
    /* Bumped by every local decision the user made. A status read that was
     * already in flight when the decision was taken describes the world *before*
     * it, so its answer must not be applied — otherwise a poll that started just
     * before "Forget" could paint trust back on for one refresh cycle. */
    var generation = 0;
    var listeners = [];
    var ticker = null;

    function emit() {
      var view = status();
      for (var i = 0; i < listeners.length; i++) {
        try { listeners[i](view); } catch (err) { /* a broken panel must not stop the others */ }
      }
      return view;
    }

    function onChange(fn) {
      if (typeof fn === 'function') listeners.push(fn);
      return fn;
    }

    /* Honour the TTL without a request. The anchor is the *client* clock at the
     * moment the server said `expires_in_ms`, so a skewed device clock cannot
     * stretch or collapse the session. */
    function expireIfDue(t) {
      if (!state.trusted) return false;
      var deadline = num(state.syncedAtMs) + num(state.expiresInMs);
      if (state.syncedAtMs && deadline > t) return false;
      state.trusted = false;
      state.reason = 'expired';
      state.source = 'local';
      state.expiresInMs = 0;
      // A dead cache entry is exactly what a later reader could mistake for
      // trust, so it goes with the state that killed it.
      writeCache(state);
      return true;
    }

    function status() {
      var t = now();
      expireIfDue(t);
      return {
        trusted: state.trusted,
        reason: state.reason,
        reasonText: REASON_TEXT[state.reason] || state.reason,
        source: state.source,
        expiresInMs: state.trusted ? Math.max(0, num(state.syncedAtMs) + num(state.expiresInMs) - t) : 0,
        expiresAtMs: num(state.expiresAtMs),
        ttlMs: num(state.ttlMs),
        serverTimeMs: num(state.serverTimeMs),
        syncedAtMs: num(state.syncedAtMs),
        action: state.action,
        pendingClear: pendingClear,
        userId: userId(),
        sessionId: sessionId(),
        deviceId: deviceId,
        deviceFingerprint: fingerprint,
      };
    }

    function sameIdentity(entry) {
      return !!entry
        && text(entry.session_id) === sessionId()
        && text(entry.device_id) === deviceId
        && text(entry.device_fingerprint) === fingerprint
        && text(entry.user_id) === userId();
    }

    function readCache() {
      var raw = '';
      try { raw = text(storage.getItem(STORAGE_KEY)); } catch (err) { return null; }
      if (!raw) return null;
      var entry;
      try { entry = JSON.parse(raw); } catch (err) { return null; }
      if (!entry || entry.version !== CACHE_VERSION) return null;
      // Another user / device / session must never inherit this record.
      return sameIdentity(entry) ? entry : null;
    }

    function writeCache(snapshot) {
      var id = identity();
      writeKey(storage, STORAGE_KEY, JSON.stringify({
        version: CACHE_VERSION,
        user_id: id.user_id,
        session_id: id.session_id,
        device_id: id.device_id,
        device_fingerprint: id.device_fingerprint,
        trusted: !!snapshot.trusted,
        reason: snapshot.reason,
        expires_in_ms: num(snapshot.expiresInMs),
        expires_at_ms: num(snapshot.expiresAtMs),
        ttl_ms: num(snapshot.ttlMs),
        server_time_ms: num(snapshot.serverTimeMs),
        synced_at_ms: now(),
        cached_at_ms: now(),
      }));
    }

    function clearCache() {
      dropKey(storage, STORAGE_KEY);
    }

    function adopt(entry, source, action) {
      state = {
        trusted: entry.trusted === true,
        reason: text(entry.reason) || 'unknown',
        source: source,
        expiresInMs: num(entry.expires_in_ms),
        expiresAtMs: num(entry.expires_at_ms),
        ttlMs: num(entry.ttl_ms),
        serverTimeMs: num(entry.server_time_ms),
        syncedAtMs: num(entry.synced_at_ms) || now(),
        action: action || text(entry.action),
      };
      // A snapshot with no TTL cannot be trusted: fail closed rather than
      // inherit an unbounded session from a malformed answer.
      if (state.trusted && !(state.expiresInMs > 0)) {
        state.trusted = false;
        state.reason = 'expired';
      }
      expireIfDue(now());
      return state;
    }

    /* /session/status is authoritative. `reason: 'active'` is the only one that
     * grants trust; expired/rejected/not_found/disabled all deny it. */
    function applyServerStatus(body) {
      var answer = body || {};
      var reason = text(answer.reason) || (answer.trusted === true ? 'active' : 'not_found');
      var trusted = answer.trusted === true && reason === 'active';
      adopt({
        trusted: trusted,
        reason: reason,
        expires_in_ms: answer.expires_in_ms,
        expires_at_ms: (answer.session && answer.session.expires_at_ms) || answer.expires_at_ms,
        ttl_ms: answer.ttl_ms,
        server_time_ms: answer.server_time_ms,
      }, 'server');
      writeCache(state);
      return state;
    }

    /* The `trusted_session` block on an /auth/verify answer: the server's own
     * record of what it just did, so the cache is right even if the read-back
     * below cannot reach it. */
    function applyVerifyResult(block) {
      if (!block || typeof block !== 'object') return null;
      generation += 1;
      var accepted = block.trusted === true;
      var reason = accepted ? 'active'
        : (text(block.action) === 'disabled' ? 'disabled' : 'rejected');
      adopt({
        trusted: accepted,
        reason: reason,
        expires_in_ms: block.expires_in_ms,
        expires_at_ms: block.expires_at_ms,
        ttl_ms: block.ttl_ms,
        server_time_ms: 0,
      }, 'server', text(block.action));
      writeCache(state);
      return emit();
    }

    /* A successful clear, or a server that agrees there is nothing to forget.
     * Callers decide what the cache holds: nothing at all once the server has
     * agreed, a `trusted: false` tombstone while a clear is still owed. */
    function adoptForgotten(source) {
      adopt({ trusted: false, reason: 'forgotten', expires_in_ms: 0, ttl_ms: state.ttlMs }, source, 'cleared');
      return state;
    }

    async function clearOnServer() {
      var id = identity();
      var body = await send(CLEAR_PATH, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(id),
      }, FORGET_SCOPE);
      return body;
    }

    /* "Forget" while offline must still land later, so the pending clear is
     * replayed through the shared backoff and again on the next status read. */
    function scheduleReplay() {
      if (!hub || typeof hub.retry !== 'function') return;
      try {
        hub.retry('trust forget', function () {
          return clearOnServer().then(function () {
            pendingClear = false;
            clearCache();
            adoptForgotten('server');
            if (hub) hub.note('info', SCOPE, 'forgot the trusted session on the server (replayed)');
            emit();
          });
        }, { label: 'forget trusted session', maxAttempts: 4 })
          .catch(function () { pendingClear = true; });
      } catch (err) {
        /* the hub rejected the retry; the next refresh replays it instead */
      }
    }

    /* Server-first. The local cache is consulted only when the server could not
     * answer, and then only as far as its own expiry. */
    async function refresh(refreshOpts) {
      var o = refreshOpts || {};
      var mine = generation;
      var answer = null;
      try {
        answer = await send(statusUrl(), {}, SCOPE);
      } catch (err) {
        var cached = readCache();
        if (cached) adopt(cached, 'cache');
        else adopt({ trusted: false, reason: 'unknown', expires_in_ms: 0 }, 'cache');
        emit();
        if (o.requireServer) throw err;
        return status();
      }
      if (mine !== generation) return status();  // superseded by a local decision
      applyServerStatus(answer);
      if (pendingClear) {
        // The server is answering again, so a clear that was owed can be paid.
        var settled = !state.trusted;
        if (state.trusted) {
          try {
            await clearOnServer();
            settled = true;
          } catch (err) {
            pendingClear = true;
            if (hub) hub.report(FORGET_SCOPE, 'warn', 'forget trusted session still pending: ' + (err.message || err));
          }
        }
        if (settled) {
          pendingClear = false;
          clearCache();
          adoptForgotten('server');
        }
      }
      emit();
      if (o.note && hub) hub.note('info', SCOPE, o.note);
      return status();
    }

    /* Clear localStorage AND the server. Local first: while the network is down
     * the device must stop claiming trust, and the server clear is replayed. */
    async function forget() {
      generation += 1;
      clearCache();
      pendingClear = true;
      adoptForgotten('local');
      // The tombstone is what survives a reload while the clear is owed: it can
      // never grant trust, but it remembers that the user asked for a forget.
      writeCache(state);
      emit();
      try {
        var cleared = await clearOnServer();
      } catch (err) {
        if (hub) hub.report(FORGET_SCOPE, 'warn', 'server forget failed (' + (err.message || err) + '); will retry');
        scheduleReplay();
        return status();
      }
      pendingClear = false;
      clearCache();
      adoptForgotten('server');
      if (hub) {
        hub.note('info', SCOPE, cleared && cleared.cleared_count
          ? 'forgot ' + cleared.cleared_count + ' trusted session(s) (local + server)'
          : 'forgot the trusted session (local + server; nothing was stored server-side)');
      }
      return emit();
    }

    /* Repaint-only timer. It re-reads local state once a second so the countdown
     * and the expiry transition are visible without a request; it cannot grant
     * trust because it never touches the network. */
    function tick() {
      if (expireIfDue(now())) emit();
      else if (state.trusted || pendingClear) emit();
    }

    function start() {
      if (ticker || !(tickMs > 0)) return;
      ticker = setInterval(tick, tickMs);
    }

    function stop() {
      if (ticker) clearInterval(ticker);
      ticker = null;
    }

    return {
      SCOPE: SCOPE,
      STORAGE_KEY: STORAGE_KEY,
      DEVICE_KEY: DEVICE_KEY,
      FINGERPRINT_KEY: FINGERPRINT_KEY,
      STATUS_PATH: STATUS_PATH,
      CLEAR_PATH: CLEAR_PATH,
      identity: identity,
      statusUrl: statusUrl,
      status: status,
      refresh: refresh,
      forget: forget,
      applyVerifyResult: applyVerifyResult,
      onChange: onChange,
      start: start,
      stop: stop,
      clearCache: clearCache,
      readCache: readCache,
      isPendingClear: function () { return pendingClear; },
    };
  }

  var api = {
    STORAGE_KEY: STORAGE_KEY,
    DEVICE_KEY: DEVICE_KEY,
    FINGERPRINT_KEY: FINGERPRINT_KEY,
    STATUS_PATH: STATUS_PATH,
    CLEAR_PATH: CLEAR_PATH,
    REASON_TEXT: REASON_TEXT,
    formatRemaining: formatRemaining,
    createTrustedSession: createTrustedSession,
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (global) global.SophiaTrust = api;
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this));

/* Sophia shared UI status + backoff layer.
 *
 * Both UIs need the same things and used to each hand-roll them: one visible
 * state, one failure log, one retry schedule, and one loop that refreshes the
 * top status icons. This file is the single implementation, loaded by
 * /static/sophia-status.js in the new console (templates/index.html) and in the
 * legacy page (CAPTURE_PAGE in server/app.py).
 *
 *   const hub = SophiaStatus.createStatusHub({ pill, log });
 *   hub.register('graph', refreshGraphPill);
 *   hub.start();                       // starts the ONE refreshTopStatus() loop
 *   await hub.fetchJSON('/status', { scope: 'status' }); // fetch that records its own failures
 *   hub.retry('meeting poll', pollFn); // exponential backoff, shared schedule
 */
(function (global) {
  'use strict';

  var STATES = ['connected', 'degraded', 'offline', 'auth needed', 'processing', 'retrying'];

  var STATE_RANK = {
    'connected': 0,
    'processing': 1,
    'degraded': 2,
    'retrying': 3,
    'auth needed': 4,
    'offline': 5,
  };

  var DEFAULT_BACKOFF = { baseMs: 1000, factor: 2, maxMs: 30000, jitter: 0.25 };

  function backoffDelay(attempt, opts) {
    var o = opts || {};
    var base = o.baseMs == null ? DEFAULT_BACKOFF.baseMs : o.baseMs;
    var factor = o.factor == null ? DEFAULT_BACKOFF.factor : o.factor;
    var maxMs = o.maxMs == null ? DEFAULT_BACKOFF.maxMs : o.maxMs;
    var jitter = o.jitter == null ? DEFAULT_BACKOFF.jitter : o.jitter;
    var n = Math.max(0, Number(attempt) || 0);
    var raw = base * Math.pow(factor, n);
    var capped = Math.min(maxMs, Math.max(0, raw));
    if (!jitter) return Math.round(capped);
    var spread = capped * jitter;
    return Math.round(capped - spread + Math.random() * 2 * spread);
  }

  function stateClass(name) {
    if (name === 'connected') return 'ok';
    if (name === 'offline') return 'bad';
    if (name === 'degraded' || name === 'retrying' || name === 'auth needed') return 'warn';
    return 'busy';
  }

  function text(value) {
    if (value === null || value === undefined) return '';
    if (typeof value === 'string') return value;
    return String(value);
  }

  function reasonOf(err) {
    if (!err) return 'unknown error';
    if (err.message) return String(err.message);
    return String(err);
  }

  function createStatusHub(options) {
    var opts = options || {};
    var pill = opts.pill || null;
    var logEl = opts.log || null;
    var logLimit = opts.logLimit == null ? 60 : opts.logLimit;
    var intervalMs = opts.intervalMs == null ? 15000 : opts.intervalMs;
    var backoff = opts.backoff || DEFAULT_BACKOFF;
    var onlineFn = opts.isOnline || defaultIsOnline;

    var scopes = Object.create(null);
    var refreshers = Object.create(null);
    var order = [];
    var timer = null;
    var running = false;
    var forced = 'connected';
    var forcedDetail = '';
    var current = 'connected';
    var currentDetail = '';
    var logCount = 0;
    var lastSummary = '';
    var lastRow = null;
    var lastKey = '';
    var retries = Object.create(null);

    function defaultIsOnline() {
      if (typeof navigator === 'undefined' || navigator.onLine == null) return true;
      return navigator.onLine !== false;
    }

    function element() {
      if (typeof document === 'undefined') return null;
      return document.createElement('div');
    }

    function resolveState() {
      var best = 'connected';
      for (var i = 0; i < order.length; i++) {
        var s = scopes[order[i]];
        if (!s || s.health === 'ok') continue;
        var name = s.state || 'degraded';
        if (STATE_RANK[name] > STATE_RANK[best]) best = name;
      }
      return best;
    }

    function resolveDetail() {
      var worst = null;
      for (var i = 0; i < order.length; i++) {
        var s = scopes[order[i]];
        if (!s || s.health === 'ok') continue;
        if (!worst || STATE_RANK[s.state || 'degraded'] > STATE_RANK[worst.state || 'degraded']) worst = s;
      }
      return worst ? worst.name + ': ' + worst.detail : '';
    }

    function render() {
      var next = resolveState();
      var detail = resolveDetail();
      current = next;
      currentDetail = detail;
      if (pill) {
        var cls = (opts.pillClass || 'pill') + ' ' + (opts.classFor || stateClass)(next);
        pill.className = cls;
        pill.textContent = (opts.pillPrefix || 'state: ') + next + (detail ? ' — ' + detail : '');
        if (pill.setAttribute) pill.setAttribute('title', detail || next);
        if (pill.setAttribute) pill.setAttribute('data-state', next);
      }
      if (typeof opts.onState === 'function') opts.onState(next, detail);
    }

    function write(kind, scope, message) {
      if (!logEl) return;
      var msg = text(message);
      var line = new Date().toLocaleTimeString() + '  ' + (scope ? '[' + scope + '] ' : '') + msg;
      // A 3s poller would otherwise stack 20 identical rows during an outage:
      // collapse a repeat of the newest row into a "×N" counter instead.
      if (lastRow && lastKey === kind + '|' + (scope || '') + '|' + msg) {
        lastRow._repeats = (lastRow._repeats || 1) + 1;
        lastRow.textContent = line + '  ×' + lastRow._repeats;
        return;
      }
      var row = element();
      if (row) {
        // Replace the panel's "nothing to report yet" placeholder with real rows.
        if (!logCount) while (logEl.firstChild) logEl.removeChild(logEl.firstChild);
        row.className = 'sophia-log-row sophia-log-' + kind;
        row.setAttribute('data-log-kind', kind);
        if (scope) row.setAttribute('data-log-scope', scope);
        row.textContent = line;
        logEl.insertBefore(row, logEl.firstChild);
        lastRow = row;
        lastKey = kind + '|' + (scope || '') + '|' + msg;
      }
      logCount += 1;
      while (logCount > logLimit && logEl.lastChild && logEl.lastChild.parentNode === logEl) {
        logEl.removeChild(logEl.lastChild);
        logCount -= 1;
      }
      // If the newest row was itself evicted (tiny logLimit), forget it so the
      // repeat-collapsing above cannot update a detached node.
      if (lastRow && !lastRow.parentNode) { lastRow = null; lastKey = ''; }
    }

    function hub_note(kind, scope, message) {
      write(kind, scope, message);
      if (opts.onNote) opts.onNote(kind, scope, message);
      return message;
    }

    function report(name, health, message) {
      var entry = scopes[name];
      if (!entry) {
        entry = { name: name, health: 'ok', state: 'connected', detail: '' };
        scopes[name] = entry;
        order.push(name);
      }
      entry.health = health || 'ok';
      if (health === 'ok') {
        entry.state = 'connected';
        entry.detail = '';
      } else if (health === 'warn') {
        entry.state = opts.warnState || 'degraded';
        entry.detail = text(message);
      } else if (health === 'busy') {
        entry.state = 'processing';
        entry.detail = text(message);
      } else if (health === 'retrying') {
        entry.state = 'retrying';
        entry.detail = text(message);
      } else if (health === 'auth') {
        entry.state = 'auth needed';
        entry.detail = text(message);
      } else if (health === 'offline') {
        entry.state = 'offline';
        entry.detail = text(message);
      } else {
        entry.state = opts.errorState || 'degraded';
        entry.detail = text(message);
      }
      render();
      return entry;
    }

    function fail(scope, message, kind) {
      report(scope, 'error', message);
      hub_note(kind || 'error', scope, message);
    }

    function warn(scope, message) {
      report(scope, 'warn', message);
      hub_note('warn', scope, message);
    }

    function ok(scope) {
      report(scope, 'ok', '');
    }

    function setState(name, message) {
      forced = STATES.indexOf(name) === -1 ? 'connected' : name;
      forcedDetail = text(message);
      current = forced;
      currentDetail = forcedDetail;
      if (pill) {
        pill.className = (opts.pillClass || 'pill') + ' ' + (opts.classFor || stateClass)(forced);
        pill.textContent = (opts.pillPrefix || 'state: ') + forced + (forcedDetail ? ' — ' + forcedDetail : '');
        if (pill.setAttribute) pill.setAttribute('data-state', forced);
      }
      if (typeof opts.onState === 'function') opts.onState(forced, forcedDetail);
      return forced;
    }

    function busy(scope, message) {
      report(scope, 'busy', message);
    }

    function retrying(scope, message) {
      report(scope, 'retrying', message);
    }

    function authNeeded(scope, message) {
      report(scope, 'auth', message);
    }

    function wentOffline(message) {
      report('connection', 'offline', message || 'browser reports no network');
      setState('offline', message || 'browser reports no network');
    }

    function cameOnline() {
      report('connection', 'ok', '');
      refreshTopStatus();
    }

    // One fetch that cannot fail silently: HTTP and network errors are recorded
    // against `fetchOpts.scope` (the owning refresher, so the shared loop clears
    // it again on the next success) and re-thrown to the caller.
    async function fetchJSON(path, fetchOpts) {
      var options = fetchOpts || {};
      var scope = options.scope || ('http ' + path);
      var body = options;
      delete body.scope;
      try {
        var res = await fetch(path, body);
        if (!onlineFn()) {
          report('connection', 'ok', '');
        } else if (scopes.connection && scopes.connection.health === 'offline') {
          report('connection', 'ok', '');
        }
        if (!res.ok) {
          var detail = '';
          try {
            var payload = await res.json();
            detail = payload && payload.detail ? String(payload.detail) : '';
          } catch (e) {
            detail = '';
          }
          var msg = path + ' returned HTTP ' + res.status + (detail ? ': ' + detail : '');
          fail(scope, msg, 'error');
          var err = new Error(msg);
          err.status = res.status;
          throw err;
        }
        var data = await res.json();
        report(scope, 'ok', '');
        return data;
      } catch (err) {
        if (err && err.status) throw err;
        var reason = reasonOf(err);
        wentOffline(reason);
        fail(scope, reason);
        throw err;
      }
    }

    function register(name, fn) {
      if (typeof fn !== 'function') throw new Error('refresher must be a function');
      if (!scopes[name]) {
        scopes[name] = { name: name, health: 'ok', state: 'connected', detail: '' };
        order.push(name);
      }
      refreshers[name] = fn;
      render();
      return name;
    }

    async function refreshNow(name) {
      var fn = refreshers[name];
      if (!fn) return undefined;
      try {
        var out = await fn(hub);
        if (scopes[name] && scopes[name].health === 'error') ok(name);
        return out;
      } catch (err) {
        fail(name, reasonOf(err));
        throw err;
      }
    }

    async function refreshTopStatus() {
      if (running) return;
      running = true;
      var failed = 0;
      var total = 0;
      for (var i = 0; i < order.length; i++) {
        var name = order[i];
        if (!refreshers[name]) continue;
        total += 1;
        try {
          await refreshers[name](hub);
          if (scopes[name] && scopes[name].health === 'error') ok(name);
        } catch (err) {
          failed += 1;
          fail(name, reasonOf(err));
        }
      }
      running = false;
      var summary = failed
        ? failed + ' of ' + total + ' status refreshes failed; next attempt in ' + Math.round(intervalMs / 1000) + 's'
        : 'all ' + total + ' status refreshes ok';
      if (summary !== lastSummary) {
        lastSummary = summary;
        hub_note(failed ? 'warn' : 'info', 'refresh', summary);
      }
      if (typeof opts.onRefreshed === 'function') opts.onRefreshed(failed);
      return failed;
    }

    function start(ms) {
      var every = ms == null ? intervalMs : ms;
      if (timer) clearInterval(timer);
      timer = setInterval(refreshTopStatus, every);
      return refreshTopStatus();
    }

    function stop() {
      if (timer) clearInterval(timer);
      timer = null;
    }

    function cancelRetry(name) {
      var entry = retries[name];
      if (entry && entry.timer) clearTimeout(entry.timer);
      delete retries[name];
    }

    function retry(name, fn, retryOpts) {
      var o = retryOpts || {};
      var maxAttempts = o.maxAttempts == null ? 6 : o.maxAttempts;
      var label = o.label || name;
      cancelRetry(name);
      var entry = retries[name] = { attempt: 0, timer: null, cancelled: false };
      return new Promise(function (resolve, reject) {
        function attempt() {
          entry.attempt += 1;
          // The first attempt is immediate, so only a *subsequent* attempt is
          // "retrying" in the shared state — a success never has to flash red.
          if (entry.attempt > 1) retrying(name, label + ' (attempt ' + entry.attempt + '/' + maxAttempts + ')');
          Promise.resolve()
            .then(function () { return fn(hub, entry.attempt); })
            .then(function (value) {
              if (entry.cancelled) return;
              delete retries[name];
              ok(name);
              if (typeof o.onState === 'function') o.onState('connected', label);
              resolve(value);
            })
            .catch(function (err) {
              if (entry.cancelled) return;
              var reason = reasonOf(err);
              if (entry.attempt >= maxAttempts) {
                delete retries[name];
                fail(name, label + ' gave up after ' + entry.attempt + ' attempts: ' + reason);
                if (typeof o.onState === 'function') o.onState('degraded', label);
                if (typeof o.onGiveUp === 'function') o.onGiveUp(err);
                reject(err);
                return;
              }
              var wait = backoffDelay(entry.attempt, backoff);
              hub_note('warn', name, label + ' failed (' + reason + '); retrying in ' + Math.round(wait) + 'ms');
              if (typeof o.onRetry === 'function') o.onRetry(entry.attempt, wait, err);
              entry.timer = setTimeout(attempt, wait);
            });
        }
        attempt();
      });
    }

    function retryDelay(attempt) {
      return backoffDelay(attempt, backoff);
    }

    var hub = {
      STATES: STATES,
      DEFAULT_BACKOFF: DEFAULT_BACKOFF,
      note: hub_note,
      report: report,
      fail: fail,
      warn: warn,
      ok: ok,
      busy: busy,
      retrying: retrying,
      authNeeded: authNeeded,
      setState: setState,
      state: function () { return current; },
      detail: function () { return currentDetail; },
      fetchJSON: fetchJSON,
      register: register,
      refreshNow: refreshNow,
      refreshTopStatus: refreshTopStatus,
      start: start,
      stop: stop,
      retry: retry,
      cancelRetry: cancelRetry,
      retryDelay: retryDelay,
      wentOffline: wentOffline,
      cameOnline: cameOnline,
      isOnline: onlineFn,
      scopes: scopes,
      logCount: function () { return logCount; },
    };

    if (typeof opts.autoConnect !== false && typeof global !== 'undefined' && global.addEventListener) {
      global.addEventListener('offline', function () { wentOffline('browser went offline'); });
      global.addEventListener('online', function () { cameOnline(); });
    }

    render();
    return hub;
  }

  var api = {
    STATES: STATES,
    DEFAULT_BACKOFF: DEFAULT_BACKOFF,
    stateClass: stateClass,
    backoffDelay: backoffDelay,
    createStatusHub: createStatusHub,
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  if (global) global.SophiaStatus = api;
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this));
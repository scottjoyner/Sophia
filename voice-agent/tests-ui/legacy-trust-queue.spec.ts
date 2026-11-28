import { test, expect } from '@playwright/test';

/**
 * Legacy page (/legacy) follow-ups, browser half:
 *
 *  - the shared trusted-session client (static/sophia-trust.js) is wired in,
 *    asks the server first, and offers a real forget;
 *  - a saturated bounded meeting queue reads as "server busy — retry in Ns" with
 *    the depth shown up front, not as a failed upload.
 *
 * Complements tests/test_ui_legacy_trust_and_queue_ux.py (no browser needed).
 *
 * Everything here runs on /legacy, which needs no login — deliberately, because
 * /auth/login is rate limited to 10/min and repeated full browser runs would trip
 * it. The console's equivalent wiring is covered by tests-ui/trusted-session.spec.ts.
 */

test.use({ serviceWorkers: 'block' });

const STATUS_GLOB = '**/session/status*';
const MEETING_PROCESS = '**/meeting/process';
/** /status only — /session/status is a live verdict and must not be faked here. */
const isStatusProbe = (url: URL) => url.pathname === '/status';

/** The /status shape the bounded queue reports when it is full (P1.2). */
const SATURATED_QUEUE = {
  llm: { provider: 'mock', assistant_configured: false },
  meeting_queue: {
    max_concurrency: 1, max_queue: 2, capacity: 3,
    in_flight: 1, queued: 2, durable_active: 3,
    accepting: false, saturated: true, retry_after_seconds: 30,
    started: 3, rejected: 1,
  },
};

const serverTrustsUs = () => ({
  ok: true,
  source: 'server',
  enabled: true,
  trusted: true,
  reason: 'active',
  expires_in_ms: 600000,
  ttl_ms: 600000,
  server_time_ms: Date.now(),
  session: { expires_at_ms: Date.now() + 600000, device_id: 'web-test' },
});

const serverRevokesUs = (reason: string) => ({
  ok: true, source: 'server', enabled: true,
  trusted: false, reason,
  expires_in_ms: 0, ttl_ms: 600000, server_time_ms: Date.now(), session: null,
});

/** A real (tiny) wav so the file input accepts it; /meeting/process is mocked. */
const clip = (name: string) => ({
  name,
  mimeType: 'audio/wav',
  buffer: Buffer.from('RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x44\xac\x00\x00\x88X\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00', 'binary'),
});

test.describe('legacy page trusted session', () => {
  test('an unverified device is shown as untrusted, with the reason', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto('/legacy');

    // Server-first: the pill settles from /session/status, not from localStorage.
    await expect(page.locator('#sessionPill')).toContainText('session: not trusted');
    await expect(page.locator('#trustStatus')).toHaveAttribute('data-trusted', 'false');
    await expect(page.locator('#trustStatus')).toHaveAttribute('data-trust-reason', /not_found|disabled/);
    expect(errors).toEqual([]);
  });

  test('a grant shows a countdown that needs no request, and a revocation beats the cache', async ({ page }) => {
    let verdict = serverTrustsUs();
    let requests = 0;
    await page.route(STATUS_GLOB, (route) => {
      requests += 1;
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(verdict) });
    });
    await page.goto('/legacy');
    await expect(page.locator('#sessionPill')).toContainText('session: trusted');

    const first = await page.locator('#trustStatus').getAttribute('data-trusted');
    expect(first).toBe('true');
    const asked = requests;
    expect(asked).toBeGreaterThan(0);
    // The countdown is a repaint: it must not keep asking the server.
    await page.waitForTimeout(2500);
    await expect(page.locator('#sessionPill')).toContainText('session: trusted');
    expect(requests).toBe(asked);

    // The local mirror now says trusted; the server says it expired. The reload
    // asks the server first, so the grant must be dropped.
    expect(JSON.parse((await page.evaluate(() => localStorage.getItem('sophia_trusted_session'))) || '{}').trusted).toBe(true);
    verdict = serverRevokesUs('expired');
    await page.reload();
    await expect(page.locator('#trustStatus')).toHaveAttribute('data-trusted', 'false');
    await expect(page.locator('#sessionPill')).toContainText('session: not trusted');
  });

  test('forget clears localStorage and asks the server to clear', async ({ page }) => {
    let verdict = serverTrustsUs();
    await page.route(STATUS_GLOB, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(verdict) })
    );
    await page.goto('/legacy');
    await expect(page.locator('#sessionPill')).toContainText('session: trusted');

    const requested = page.waitForRequest((r) => r.url().includes('/session/clear') && r.method() === 'POST');
    const answered = page.waitForResponse((r) => r.url().includes('/session/clear') && r.request().method() === 'POST');
    await page.locator('#forgetTrustBtn').click();
    const body = JSON.parse((await requested).postData() || '{}');
    expect(body).toMatchObject({ user_id: expect.any(String), session_id: expect.any(String) });
    expect(body.device_id).toBeTruthy();
    expect(body.device_fingerprint).toBeTruthy();
    await answered;

    await expect(page.locator('#trustStatus')).toHaveAttribute('data-trusted', 'false');
    await expect(page.locator('#sessionPill')).toContainText('session: not trusted');
    // Nothing left behind locally that a later reader could mistake for trust.
    expect(await page.evaluate(() => localStorage.getItem('sophia_trusted_session'))).toBeNull();

    // And a later poll agrees: the device is not trusted.
    verdict = serverRevokesUs('not_found');
    await page.reload();
    await expect(page.locator('#trustStatus')).toHaveAttribute('data-trusted', 'false');
  });

  test('the device identity is sent with /auth/verify', async ({ page }) => {
    await page.goto('/legacy');
    const posted = page.waitForRequest((r) => r.url().includes('/auth/verify') && r.method() === 'POST');
    await page.route('**/auth/verify', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, accepted: false, score: 0.31, device_id: 'headset', trusted_session: { trusted: false, action: 'cleared', expires_in_ms: 0 } }),
      })
    );
    await page.locator('#audioFile').setInputFiles(clip('clip.wav'));
    const body = (await posted).postData() || '';
    // A verify without device_id keys the server's row with an empty one, and
    // every later /session/status read then misses it.
    expect(body).toContain('name="device_id"');
    expect(body).toContain('name="device_fingerprint"');
    await expect(page.locator('#trustStatus')).toHaveAttribute('data-trust-reason', /rejected|not_found|expired/);
  });
});

test.describe('legacy page meeting queue saturation', () => {
  test('depth is shown before submitting', async ({ page }) => {
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...SATURATED_QUEUE, retry_after_seconds: 30 }) })
    );
    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    const queue = page.locator('#meetingQueue');
    await expect(queue).toContainText('1/1 running');
    await expect(queue).toContainText('2/2 queued');
    await expect(queue).toHaveAttribute('data-queue-saturated', 'true');
    await expect(queue).toContainText('retry in 30s');
  });

  test('a 429 reads as "server busy", not as a failed upload', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    // The server really is full, so /status and the shed body agree.
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...SATURATED_QUEUE, retry_after_seconds: 45 }) })
    );
    await page.route(MEETING_PROCESS, (route) =>
      route.fulfill({
        status: 429,
        headers: { 'Retry-After': '45', 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ok: false, error: 'meeting_queue_full',
          detail: 'Meeting processing is saturated (1/1 running, 2/2 queued); retry in 45s',
          retry_after_seconds: 45, in_flight: 1, max_concurrency: 1, queued: 2, max_queue: 2,
        }),
      })
    );
    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();

    const status = page.locator('#meetingStatus');
    await expect(status).toContainText('server busy — retry in 45s');
    await expect(status).toContainText('Nothing was uploaded');
    await expect(status).not.toContainText('Error:');
    // The depth from the shed body lands on the queue line, marked saturated.
    await expect(page.locator('#meetingQueue')).toHaveAttribute('data-queue-saturated', 'true');
    // The button is usable again: retrying is one click.
    await expect(page.locator('#processMeetingBtn')).toBeEnabled();
    // A shed request creates no task, so nothing may be remembered (or forgotten).
    expect(await page.evaluate(() => localStorage.getItem('sophia_meeting_task_id'))).toBeNull();
    // Backpressure, not a failure: the shed is reported as `busy`, so it never
    // lands in the debug log as an HTTP error row.
    await expect(page.locator('#statusLog')).not.toContainText('HTTP 429');
    await expect(page.locator('#statusPill')).not.toHaveAttribute('data-state', /offline/);
    expect(errors).toEqual([]);
  });
});

/** The 429 `/meeting/process` answers with a saturated bounded queue (P1.2). */
const shedResponse = (seconds: number) => ({
  status: 429,
  headers: { 'Retry-After': String(seconds), 'Content-Type': 'application/json' },
  body: JSON.stringify({
    ok: false,
    error: 'meeting_queue_full',
    detail: `Meeting processing is saturated (1/1 running, 2/2 queued); retry in ${seconds}s`,
    retry_after_seconds: seconds,
    in_flight: 1, max_concurrency: 1, queued: 2, max_queue: 2,
  }),
});

test.describe('console meeting queue saturation', () => {
  test('the meetings panel shows depth, and a 429 is a busy affordance', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    // /auth/session is mocked instead of logging in: this file must not spend
    // the 10/min /auth/login budget (the console specs do, once per worker).
    await page.route('**/auth/session', (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ authenticated: true, user_id: 'scott' }) })
    );
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...SATURATED_QUEUE, retry_after_seconds: 45 }) })
    );
    await page.route(MEETING_PROCESS, (route) => route.fulfill(shedResponse(45)));

    await page.goto('/');
    await expect(page.locator('#app')).toBeVisible();
    await page.locator('.nav-item[data-tab="meetings"]').first().click();

    // Saturation is visible before anything is submitted.
    const queue = page.locator('#meetingQueue');
    await expect(queue).toContainText('1/1 running');
    await expect(queue).toContainText('2/2 queued');
    await expect(queue).toHaveAttribute('data-queue-saturated', 'true');

    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();

    const status = page.locator('#meetingStatus');
    await expect(status).toContainText('server busy — retry in 45s');
    await expect(status).toContainText('Nothing was uploaded');
    await expect(status).not.toContainText('Error:');
    await expect(page.locator('#processMeetingBtn')).toBeEnabled();
    // A shed request creates no task, so nothing is remembered (or forgotten).
    expect(await page.evaluate(() => localStorage.getItem('sophia_meeting_task_id'))).toBeNull();
    await expect(page.locator('#diagLog')).not.toContainText('HTTP 429');
    expect(errors).toEqual([]);
  });
});

import { test as base, expect, type Page } from '@playwright/test';

/**
 * Reliability plan P0.1, browser half: the server owns the trusted voice
 * session. The console must ask it on load, believe it over localStorage, and
 * offer a real forget.
 *
 * Complements tests/test_ui_trusted_session_client.py (no browser needed).
 *
 * /auth/login is rate limited to 10/min, and localStorage must start empty for
 * each test, so `consolePage` logs in through the real form once per worker and
 * then replays only the session cookie.
 */

// The page registers a service worker; a cached /session/status could answer a
// trust question from disk, which is exactly what these tests must not allow.
base.use({ serviceWorkers: 'block' });

const STATUS_GLOB = '**/session/status*';
const PASSWORD = 'ci-password';

const serverTrustsUs = () => ({
  trusted: true,
  reason: 'active',
  expires_in_ms: 600000,
  ttl_ms: 600000,
  server_time_ms: Date.now(),
  session: { expires_at_ms: Date.now() + 600000, device_id: 'web-test' },
});

const serverRevokesUs = (reason: string) => ({
  trusted: false,
  reason,
  expires_in_ms: 0,
  ttl_ms: 600000,
  server_time_ms: Date.now(),
  session: null,
});

let sessionCookies: Awaited<ReturnType<Page['context']>['storageState']>['cookies'] | null = null;

const test = base.extend<{ consolePage: Page }>({
  consolePage: async ({ page }, use) => {
    if (sessionCookies) {
      await page.context().addCookies(sessionCookies);
    } else {
      await page.goto('/');
      await page.locator('#pass').fill(PASSWORD);
      await page.locator('#loginBtn').click();
      await expect(page.locator('#app')).toBeVisible();
      sessionCookies = (await page.context().storageState()).cookies;
    }
    await use(page);
  },
});

/** Load the console (already authenticated) with the Voice panel showing. */
async function openVoicePanel(page: Page) {
  await page.goto('/');
  await expect(page.locator('#app')).toBeVisible();
  await page.locator('.nav-item[data-tab="voice"]').first().click();
  await expect(page.locator('#trustCard')).toBeVisible();
}

test.describe('server-owned trusted voice session', () => {
  test('an unverified device is shown as untrusted, with the reason', async ({ consolePage: page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await openVoicePanel(page);

    // A fresh browser profile has no server-side session: say so honestly
    // rather than showing a placeholder or an optimistic local grant.
    await expect(page.locator('#sessionPill')).toContainText('session: not trusted');
    await expect(page.locator('#trustCard')).toHaveAttribute('data-trusted', 'false');
    await expect(page.locator('#trustCard')).toHaveAttribute('data-trust-reason', /not_found|disabled/);
    await expect(page.locator('#trustStatus')).toContainText('Not trusted');
    expect(errors).toEqual([]);
  });

  test('a grant is shown with a countdown that needs no request, and a revocation beats the cache', async ({ consolePage: page }) => {
    let verdict = serverTrustsUs();
    let requests = 0;
    await page.route(STATUS_GLOB, (route) => {
      requests += 1;
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(verdict) });
    });
    await openVoicePanel(page);

    await expect(page.locator('#sessionPill')).toContainText('session: trusted');
    const card = page.locator('#trustCard');
    await expect(card).toHaveAttribute('data-trusted', 'true');
    await expect(card).toHaveAttribute('data-trust-reason', 'active');

    const first = Number(await card.getAttribute('data-trust-remaining-ms'));
    expect(first).toBeGreaterThan(0);
    // Boot asks twice by design (an explicit server-first read, then the shared
    // loop's own first pass). Let both land, then require the count to hold:
    // the countdown is a repaint and must never fetch.
    await page.waitForTimeout(1200);
    const asked = requests;
    await page.waitForTimeout(2500);
    const second = Number(await card.getAttribute('data-trust-remaining-ms'));
    expect(second).toBeLessThan(first);
    expect(requests).toBe(asked);

    // The cache now says trusted; the server says it expired. The reload asks
    // the server first, so the console must drop the grant.
    const cached = await page.evaluate(() => localStorage.getItem('sophia_trusted_session'));
    expect(JSON.parse(cached || '{}').trusted).toBe(true);
    verdict = serverRevokesUs('expired');

    await openVoicePanel(page);
    await expect(page.locator('#trustCard')).toHaveAttribute('data-trusted', 'false');
    await expect(page.locator('#trustCard')).toHaveAttribute('data-trust-reason', 'expired');
    await expect(page.locator('#sessionPill')).toContainText('session: not trusted');
    const after = await page.evaluate(() => JSON.parse(localStorage.getItem('sophia_trusted_session') || '{}'));
    expect(after.trusted).toBe(false);
  });

  test('forget clears localStorage and asks the server to clear', async ({ consolePage: page }) => {
    let verdict = serverTrustsUs();
    await page.route(STATUS_GLOB, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(verdict) })
    );
    await openVoicePanel(page);
    await expect(page.locator('#trustCard')).toHaveAttribute('data-trusted', 'true');

    // From here on the mock behaves like a server that is about to be cleared.
    // The shared loop's first pass can land a /session/status read right after
    // the click, and believing it is correct client behaviour (a later server
    // grant wins) — so flip the verdict first rather than racing it.
    verdict = serverRevokesUs('not_found');
    const requested = page.waitForRequest((r) => r.url().includes('/session/clear') && r.method() === 'POST');
    const answered = page.waitForResponse((r) => r.url().includes('/session/clear') && r.request().method() === 'POST');
    await page.locator('#forgetTrustBtn').click();
    const body = JSON.parse((await requested).postData() || '{}');
    expect(body).toMatchObject({ user_id: expect.any(String), session_id: 'console' });
    expect(body.device_id).toBeTruthy();
    expect(body.device_fingerprint).toBeTruthy();
    await answered;

    await expect(page.locator('#trustCard')).toHaveAttribute('data-trusted', 'false');
    await expect(page.locator('#sessionPill')).toContainText('session: not trusted');
    // Nothing left behind locally to be mistaken for trust.
    expect(await page.evaluate(() => localStorage.getItem('sophia_trusted_session'))).toBeNull();

    // And a later poll still agrees: the device is not trusted.
    await openVoicePanel(page);
    await expect(page.locator('#trustCard')).toHaveAttribute('data-trusted', 'false');
  });
});

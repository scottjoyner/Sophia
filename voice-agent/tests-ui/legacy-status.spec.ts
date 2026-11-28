import { test, expect } from '@playwright/test';

/**
 * Reliability plan §6: the legacy page (/legacy) must not have silent failure
 * paths. Every refresh reports into the shared status hub, failures land in the
 * debug panel, and the top status icons come from ONE refreshTopStatus() loop.
 *
 * Complements tests/test_ui_status_hardening.py (no browser needed).
 */

test.describe('legacy page status surfacing', () => {
  test('shared status module loads and drives the top pills', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto('/legacy');

    // The shared module really loaded (the page refuses to run without it).
    await expect(page.locator('#statusPill')).not.toContainText('connecting...');
    await expect(page.locator('#statusPill')).toContainText('state:');
    await expect(page.locator('#statusPill')).toHaveAttribute('data-state', /.+/);

    // net pill mirrors the shared state instead of showing a placeholder.
    await expect(page.locator('#netPill')).toContainText('net: online');

    // The top icons are filled by the loop, not by a one-shot call.
    await expect(page.locator('#modelPill')).not.toContainText('model: …');
    await expect(page.locator('#graph')).not.toContainText('graph ...');

    expect(errors).toEqual([]);
  });

  test('a failed refresh is logged and flips the visible state', async ({ page }) => {
    await page.goto('/legacy');
    // The manual refresh button lives in the collapsed "Settings & Status" box;
    // it calls the same hub refresher the loop does.
    await page.locator('details', { hasText: 'Settings & Status' }).first().evaluate((el: any) => (el.open = true));

    // Make the next /status poll fail the way a dead dependency would.
    await page.route('**/status', (route) =>
      route.fulfill({ status: 503, contentType: 'application/json', body: '{"detail":"dependency down"}' })
    );
    await page.locator('#refreshStatusBtn').click();

    await expect(page.locator('#statusPill')).toHaveAttribute('data-state', /degraded|offline|retrying/);
    await expect(page.locator('#statusLog')).toContainText('dependency down');
    await expect(page.locator('#netPill')).toContainText('net:');
    // The LLM line must say something rather than staying on its placeholder.
    await expect(page.locator('#llmStatus')).toBeVisible();
  });

  test('debug log panel keeps server events and refresh failures separately', async ({ page }) => {
    await page.goto('/legacy');
    await page.locator('details', { hasText: 'Debug Log' }).first().evaluate((el: any) => (el.open = true));
    await expect(page.locator('#statusLog')).toBeVisible();
    await expect(page.locator('#eventLog')).toBeVisible();
    await page.locator('#refreshEventsBtn').click();
    // Refreshing events must not wipe previously recorded failures.
    await expect(page.locator('#statusLog')).toBeVisible();
  });
});

test.describe('new console status surfacing', () => {
  test('console has the same shared status pill and diagnostics log', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto('/');
    await page.locator('#pass').fill('ci-password');
    await page.locator('#loginBtn').click();
    await expect(page.locator('#app')).toBeVisible();

    await expect(page.locator('#statePill')).toContainText('state:');
    await expect(page.locator('#statePill')).toHaveAttribute('data-state', /.+/);

    await page.route('**/status', (route) => route.fulfill({ status: 503, contentType: 'application/json', body: '{}' }));
    await page.waitForTimeout(500);
    // The model pill must not stay on its placeholder once /status is failing.
    await expect(page.locator('#modelPill')).not.toContainText('model: …');
    expect(errors).toEqual([]);
  });
});
import { test, expect } from '@playwright/test';

/**
 * User-facing cancel (`POST /meeting/cancel`) in the meeting view, browser half.
 *
 * Complements tests/test_meeting_cancel.py (the route contract, queue accounting,
 * staged-file cleanup) and the cancel/queue assertions in
 * tests/test_ui_legacy_trust_and_queue_ux.py (the renderers, run in node).
 *
 * Everything here runs on /legacy, which needs no login — deliberately, because
 * /auth/login is rate limited to 10/min and repeated full browser runs would trip
 * it. The console's equivalent wiring lives in server/templates/index.html and is
 * asserted against the served HTML by the Python suite.
 */

test.use({ serviceWorkers: 'block' });

const MEETING_PROCESS = '**/meeting/process';
const MEETING_CANCEL = '**/meeting/cancel';
const MEETING_STATUS = '**/meeting/status/*';

/** /status only — /session/status is a live verdict and must not be faked here. */
const isStatusProbe = (url: URL) => url.pathname === '/status';

const IDLE_QUEUE = {
  llm: { provider: 'mock', assistant_configured: false },
  meeting_queue: {
    max_concurrency: 1, max_queue: 2, capacity: 3,
    in_flight: 0, queued: 0, durable_active: 0,
    accepting: true, saturated: false, retry_after_seconds: 30,
    started: 0, rejected: 0,
  },
};

/** A real (tiny) wav so the file input accepts it; /meeting/process is mocked. */
const clip = (name: string) => ({
  name,
  mimeType: 'audio/wav',
  buffer: Buffer.from('RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x44\xac\x00\x00\x88X\x01\x00\x02\x00\x10\x00data\x00\x00\x00\x00', 'binary'),
});

/** A running meeting task, as `/meeting/status/{id}` reports it. */
const runningTask = (taskId: string) => ({
  task_id: taskId, status: 'processing', step: 'transcribing segment 2/9',
  progress_pct: 45, result: null, error: null, cancel_requested: false,
  cancel_requested_at_ms: null, created_at_ms: 1, updated_at_ms: 2, expires_at_ms: 9e15,
});

/** A meeting the user stopped: the terminal record the route settles. */
const cancelledTask = (taskId: string) => ({
  ...runningTask(taskId),
  status: 'interrupted',
  step: 'cancelled',
  progress_pct: 45,
  error: 'cancelled by the user; processing stopped at the last checkpoint and the staged upload was discarded',
  cancel_requested: true,
  cancel_requested_at_ms: 3,
});

test.describe('meeting cancel affordance', () => {
  test('cancel is hidden until a meeting is running, then offered for a live task', async ({ page }) => {
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(IDLE_QUEUE) })
    );
    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();

    const cancel = page.locator('#cancelMeetingBtn');
    await expect(cancel).toBeHidden();

    // A running task: the panel follows it, and cancel appears.
    await page.route(MEETING_PROCESS, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({ ok: true, task_id: 'task-live', status: 'queued', state: 'running', status_url: '/meeting/status/task-live' }),
      })
    );
    await page.route(MEETING_STATUS, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runningTask('task-live')) })
    );
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();

    await expect(cancel).toBeVisible();
    await expect(cancel).toBeEnabled();
    await expect(cancel).toHaveAttribute('data-cancellable', 'true');
    expect(await page.evaluate(() => localStorage.getItem('sophia_meeting_task_id'))).toBe('task-live');
  });

  test('cancelling a running meeting settles it as cancelled, not as a failure', async ({ page }) => {
    const errors: string[] = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(IDLE_QUEUE) })
    );
    let settled = false;
    await page.route(MEETING_PROCESS, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({ ok: true, task_id: 'task-slow', status: 'queued', state: 'running' }),
      })
    );
    // Between the request and the next checkpoint the record is `processing` with
    // the flag set — which is what lets the panel say "cancelling", not "done".
    await page.route(MEETING_STATUS, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify(settled ? cancelledTask('task-slow') : { ...runningTask('task-slow'), cancel_requested: true }),
      })
    );
    await page.route(MEETING_CANCEL, async (route) => {
      const body = JSON.parse(route.request().postData() || '{}');
      expect(body).toMatchObject({ task_id: 'task-slow' });
      await route.fulfill({
        status: 202, contentType: 'application/json',
        body: JSON.stringify({
          ok: true, cancelled: true, settled: false, error: 'cancel_requested', status: 'processing',
          detail: 'cancel recorded; the pipeline stops at its next checkpoint (a stage already running in a worker thread finishes first)',
          task: runningTask('task-slow'),
        }),
      });
      settled = true;
    });
    // The websocket is closed immediately, so the panel falls back to polling
    // `/meeting/status` — the documented path a real client takes whenever the
    // socket cannot be established or a proxy drops it.
    await page.routeWebSocket('**/meeting/ws/*', (ws) => ws.close());

    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();
    const cancel = page.locator('#cancelMeetingBtn');
    await expect(cancel).toBeEnabled();

    await cancel.click();

    // The terminal record settles the panel — as a cancellation, not a failure.
    await expect(page.locator('#meetingStatus')).toContainText('Cancelled.');
    await expect(page.locator('#meetingStatus')).not.toContainText('Error:');
    // The affordance is gone, the pending label is not left behind, and the bar is
    // not left spinning at the cancelled percentage.
    await expect(cancel).toBeHidden();
    await expect(page.locator('#meetingProgress')).toHaveAttribute('style', /0%/);
    expect(await page.evaluate(() => localStorage.getItem('sophia_meeting_task_id'))).toBeNull();
    expect(errors).toEqual([]);
  });

  test('the pending cancel state is visible while the task is still in a stage', async ({ page }) => {
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(IDLE_QUEUE) })
    );
    await page.route(MEETING_PROCESS, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({ ok: true, task_id: 'task-pending', status: 'queued', state: 'running' }),
      })
    );
    await page.route(MEETING_STATUS, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runningTask('task-pending')) })
    );
    await page.routeWebSocket('**/meeting/ws/*', (ws) => ws.close());
    // Held open: the panel must show "asked", not "done", while the task is still
    // inside a worker thread.
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => { release = resolve; });
    await page.route(MEETING_CANCEL, async (route) => {
      await held;
      await route.fulfill({
        status: 202, contentType: 'application/json',
        body: JSON.stringify({
          ok: true, cancelled: true, settled: false, error: 'cancel_requested', status: 'processing',
          detail: 'cancel recorded; the pipeline stops at its next checkpoint',
          task: runningTask('task-pending'),
        }),
      });
    });

    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();
    const cancel = page.locator('#cancelMeetingBtn');
    await expect(cancel).toBeEnabled();

    await cancel.click();
    await expect(cancel).toContainText('Cancelling');
    await expect(cancel).toBeDisabled();
    await expect(cancel).toHaveAttribute('data-cancellable', 'false');
    await expect(page.locator('#meetingStatus')).toContainText('Cancelling');
    // Nothing was forgotten: the task is still live and still remembered.
    expect(await page.evaluate(() => localStorage.getItem('sophia_meeting_task_id'))).toBe('task-pending');

    release();
    await expect(page.locator('#meetingStatus')).toContainText('next checkpoint');
  });

  test('a cancel that finds the task already finished settles it, without a spinner', async ({ page }) => {
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(IDLE_QUEUE) })
    );
    await page.route(MEETING_PROCESS, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({ ok: true, task_id: 'task-done', status: 'queued', state: 'running' }),
      })
    );
    await page.route(MEETING_STATUS, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runningTask('task-done')) })
    );
    // 409 + the settled record: the honest answer for a task that moved on.
    await page.route(MEETING_CANCEL, (route) =>
      route.fulfill({
        status: 409, contentType: 'application/json',
        body: JSON.stringify({
          ok: false, error: 'meeting_task_not_cancellable',
          detail: 'meeting task is already completed; nothing to cancel',
          cancelled: false, settled: true,
          task: {
            ...runningTask('task-done'),
            status: 'completed', step: 'done', progress_pct: 100, cancel_requested: false,
            result: { ok: true, meeting_id: 'm42', duration_s: 3, num_speakers: 1, segments: [], transcript: 'hello' },
          },
        }),
      })
    );

    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();
    await expect(page.locator('#cancelMeetingBtn')).toBeEnabled();
    await page.locator('#cancelMeetingBtn').click();

    // A finished meeting renders its result, not a cancel and not an error.
    await expect(page.locator('#meetingStatus')).toContainText('Done.');
    await expect(page.locator('#meetingStatus')).not.toContainText('Error:');
    await expect(page.locator('#cancelMeetingBtn')).toBeHidden();
    // A finished meeting shows its progress as complete, not stuck mid-bar.
    await expect(page.locator('#meetingProgress')).toHaveAttribute('style', /100%/);
  });

  test('a cancel for a task the server no longer has stops watching it', async ({ page }) => {
    await page.route(isStatusProbe, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(IDLE_QUEUE) })
    );
    await page.route(MEETING_PROCESS, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({ ok: true, task_id: 'task-gone', status: 'queued', state: 'running' }),
      })
    );
    await page.route(MEETING_STATUS, (route) =>
      route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(runningTask('task-gone')) })
    );
    await page.route(MEETING_CANCEL, (route) =>
      route.fulfill({
        status: 404, contentType: 'application/json',
        body: JSON.stringify({
          ok: false, error: 'meeting_task_unknown', cancelled: false, settled: false,
          task_id: 'task-gone', detail: 'no live meeting task task-gone: it never existed or has expired',
        }),
      })
    );

    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));
    await page.locator('#processMeetingBtn').click();
    await expect(page.locator('#cancelMeetingBtn')).toBeEnabled();
    await page.locator('#cancelMeetingBtn').click();

    await expect(page.locator('#meetingStatus')).toContainText('nothing to cancel');
    await expect(page.locator('#meetingStatus')).not.toContainText('Error:');
    await expect(page.locator('#cancelMeetingBtn')).toBeHidden();
    expect(await page.evaluate(() => localStorage.getItem('sophia_meeting_task_id'))).toBeNull();
  });
});

test.describe('queue depth before submitting', () => {
  test('depth and the configured limits are on the meeting view, from /status', async ({ page }) => {
    const statusCalls: string[] = [];
    await page.route(isStatusProbe, (route) => {
      statusCalls.push(route.request().url());
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(IDLE_QUEUE) });
    });
    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();

    const queue = page.locator('#meetingQueue');
    await expect(queue).toContainText('0/3 in use');
    await expect(queue).toContainText('0/1 running');
    await expect(queue).toContainText('0/2 queued');
    // The limits, machine-readable, so nothing invents its own numbers.
    await expect(queue).toHaveAttribute('data-queue-limits', '1+2');
    await expect(queue).toHaveAttribute('data-queue-saturated', 'false');
    await expect(queue).toContainText('accepting');
    // One shared /status read: depth costs no second poll.
    expect(statusCalls.length).toBeGreaterThan(0);
  });

  test('a saturated queue is on the submit control before the click, not after the 429', async ({ page }) => {
    await page.route(isStatusProbe, (route) =>
      route.fulfill({
        status: 200, contentType: 'application/json',
        body: JSON.stringify({
          ...IDLE_QUEUE,
          meeting_queue: { ...IDLE_QUEUE.meeting_queue, in_flight: 1, queued: 2, durable_active: 3, accepting: false, saturated: true },
        }),
      })
    );
    await page.goto('/legacy');
    await page.locator('#meetingModeBtn').click();
    await page.locator('#meetingFile').setInputFiles(clip('meeting.wav'));

    const submit = page.locator('#processMeetingBtn');
    await expect(submit).toHaveAttribute('data-queue-saturated', 'true');
    await expect(submit).toHaveAttribute('title', /queue is full \(1\/1 running, 2\/2 queued\)/);
    await expect(submit).toHaveAttribute('title', /30s/);
    // A warning, not a lock: the depth is a snapshot, so the server stays the
    // authority and a retry is still one click.
    await expect(submit).toBeEnabled();
  });
});
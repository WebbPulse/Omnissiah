/**
 * The Chat screen against a mocked chat API: the routes it calls are not served by the
 * fixture, so each test answers them, including the event stream, from the page.
 */

import type { Page, Route } from '@playwright/test';

import { expect, screenshot, test } from './harness';

const NOW = '2026-12-11T10:00:00Z';

interface Frame {
  id: string;
  event: string;
  data: Record<string, unknown>;
}

interface MockOptions {
  rootState?: 'active' | 'paused';
  frames: Frame[];
}

interface MockState {
  posted: string[];
  stops: number;
  resumedFrom: (string | null)[];
}

/**
 * Encodes frames as an event-stream body.
 *
 * @param frames - The events to send, with their ids.
 * @param retryMs - The reconnect delay the browser should use.
 * @returns The body.
 */
function sse(frames: readonly Frame[], retryMs: number): string {
  const body = frames
    .map((frame) => `id: ${frame.id}\nevent: ${frame.event}\ndata: ${JSON.stringify(frame.data)}`)
    .join('\n\n');
  return `retry: ${retryMs}\n\n${body}${body === '' ? '' : '\n\n'}`;
}

/**
 * Answers a request with JSON.
 *
 * @param route - The intercepted request.
 * @param body - The body.
 * @param status - The HTTP status.
 */
async function json(route: Route, body: unknown, status = 200): Promise<void> {
  await route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
}

/**
 * Reads the text of a posted message.
 *
 * @param body - The decoded request body.
 * @returns Its `text` member, or an empty string.
 */
function postedText(body: unknown): string {
  if (typeof body !== 'object' || body === null || !('text' in body)) {
    return '';
  }
  return typeof body.text === 'string' ? body.text : '';
}

/**
 * Serves the chat API for one page: a single thread whose stream sends the given frames
 * once a message is posted, then records where each reconnect resumes from.
 *
 * @param page - The page.
 * @param options - The root's state and the frames to stream.
 * @returns What the page sent, filled in as it runs.
 */
async function mockChat(page: Page, options: MockOptions): Promise<MockState> {
  const state: MockState = { posted: [], stops: 0, resumedFrom: [] };
  let served = false;
  const created = { id: 't-1', title: 'Refunds', created_at: NOW, updated_at: NOW };
  const tree = {
    id: 'root',
    name: 'Omnissiah',
    kind: 'root',
    state: options.rootState ?? 'active',
    state_reason: options.rootState === 'paused' ? 'Budget reached' : null,
    children: [
      {
        id: 'team-pay',
        name: 'Payments',
        kind: 'team',
        state: 'active',
        children: [{ id: 'proj-checkout', name: 'Checkout API', kind: 'project', state: 'active' }],
      },
    ],
  };

  await page.route('**/api/chat/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api\/chat/, '');
    const method = request.method();
    if (path === '/tree') {
      await json(route, tree);
    } else if (path === '/threads' && method === 'GET') {
      await json(route, state.posted.length === 0 ? [] : [created]);
    } else if (path === '/threads' && method === 'POST') {
      await json(route, created, 201);
    } else if (path === '/threads/t-1/messages' && method === 'GET') {
      await json(route, []);
    } else if (path === '/threads/t-1/messages' && method === 'POST') {
      state.posted.push(postedText(request.postDataJSON()));
      await json(route, { turn_id: 'turn-1' }, 202);
    } else if (path === '/threads/t-1/stop') {
      state.stops += 1;
      await route.fulfill({ status: 204 });
    } else if (path === '/threads/t-1/events') {
      if (served) {
        const header = await request.headerValue('last-event-id');
        state.resumedFrom.push(header ?? url.searchParams.get('last_event_id'));
      }
      const ready = state.posted.length > 0 && !served;
      served = served || ready;
      await route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' },
        body: sse(ready ? options.frames : [], ready ? 150 : served ? 600_000 : 150),
      });
    } else {
      await route.fulfill({ status: 404, contentType: 'application/problem+json', body: '{}' });
    }
  });
  return state;
}

const DELEGATED_TURN: Frame[] = [
  { id: '1', event: 'turn.started', data: { turn_id: 'turn-1' } },
  {
    id: '2',
    event: 'message.delta',
    data: { turn_id: 'turn-1', text: 'Let me ask the **Payments** team.' },
  },
  {
    id: '3',
    event: 'delegation.started',
    data: {
      turn_id: 'turn-1',
      delegation_id: 'del-1',
      sme: { id: 'team-pay', name: 'Payments', kind: 'team' },
      task: 'Find why refunds fail',
    },
  },
  {
    id: '4',
    event: 'tool.call',
    data: {
      turn_id: 'turn-1',
      delegation_id: 'del-1',
      call_id: 'c1',
      name: 'Bash',
      input_summary: 'git push --force',
    },
  },
  {
    id: '5',
    event: 'tool.decision',
    data: {
      turn_id: 'turn-1',
      delegation_id: 'del-1',
      call_id: 'c1',
      decision: 'denied',
      reason: 'Force pushes are not allowed',
    },
  },
  {
    id: '6',
    event: 'delegation.completed',
    data: {
      turn_id: 'turn-1',
      delegation_id: 'del-1',
      result_summary: 'A missing idempotency key',
    },
  },
  {
    id: '7',
    event: 'message.delta',
    data: { turn_id: 'turn-1', text: '\n\nThe refunds lacked an idempotency key.' },
  },
  {
    id: '8',
    event: 'turn.completed',
    data: {
      turn_id: 'turn-1',
      usage: { input_tokens: 1200, output_tokens: 300 },
      cost_usd: 0.05,
    },
  },
];

test('talks to one assistant and shows delegated work on demand', async ({ page }, testInfo) => {
  const mock = await mockChat(page, { frames: DELEGATED_TURN });
  await page.goto('/');
  await expect(page.getByText('What should we work on?')).toBeVisible();

  const composer = page.getByLabel('Message', { exact: true });
  await composer.fill('Why do refunds fail?');
  await composer.press('Enter');

  const line = page.getByRole('button', { name: /Consulted Payments/ });
  await expect(line).toBeVisible();
  await expect(line).toHaveAttribute('aria-expanded', 'false');
  await expect(line).toContainText('call denied by policy');
  await expect(page.getByLabel('Turn usage')).toContainText('$0.0500 · 1.2k in · 300 out');
  expect(mock.posted).toEqual(['Why do refunds fail?']);

  await line.click();
  const payments = page.getByRole('region', { name: 'Payments' });
  await expect(payments).toContainText('Find why refunds fail');
  await expect(payments.getByRole('note')).toContainText('Force pushes are not allowed');
  await expect(payments).toContainText('A missing idempotency key');

  await expect.poll(() => mock.resumedFrom[0]).toBe('8');
  await expect(page.getByLabel('Turn usage')).toHaveCount(1);

  await screenshot(page, testInfo, 'chat');
});

test('stops a running turn', async ({ page }) => {
  const mock = await mockChat(page, {
    frames: [
      { id: '1', event: 'turn.started', data: { turn_id: 'turn-1' } },
      {
        id: '2',
        event: 'delegation.started',
        data: {
          turn_id: 'turn-1',
          delegation_id: 'del-1',
          sme: { id: 'proj-checkout', name: 'Checkout API', kind: 'project' },
          task: 'Run the suite',
        },
      },
    ],
  });
  await page.goto('/');
  const composer = page.getByLabel('Message', { exact: true });
  await composer.fill('Run everything');
  await composer.press('Enter');

  await expect(page.getByRole('button', { name: /Asking Checkout API/ })).toBeVisible();
  await page.getByRole('button', { name: 'Stop' }).click();
  await expect.poll(() => mock.stops).toBe(1);
});

test('locks the composer while paused and reveals the experts on request', async ({ page }) => {
  await mockChat(page, { rootState: 'paused', frames: [] });
  await page.goto('/');

  await expect(page.getByRole('status').filter({ hasText: 'is paused' })).toContainText(
    'Reason: Budget reached',
  );
  await expect(page.getByLabel('Message', { exact: true })).toBeDisabled();

  await expect(page.getByRole('tree')).toHaveCount(0);
  await page.getByRole('button', { name: 'Show experts' }).click();
  const panel = page.getByRole('complementary', { name: 'Who Omnissiah can consult' });
  await expect(panel.getByRole('treeitem', { name: 'Payments' })).toBeVisible();
  await panel.getByRole('button', { name: 'Hide experts' }).click();
  await expect(page.getByRole('tree')).toHaveCount(0);
});

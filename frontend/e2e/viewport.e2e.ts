/**
 * The shell at a tall viewport: it fills the window on every page, the sidebar runs the
 * full height, and a long conversation scrolls inside its own pane above a composer that
 * stays at the bottom. The long thread's history is answered from the page.
 */

import type { Locator, Page, Route } from '@playwright/test';

import { expect, test } from './harness';

const VIEWPORT = { width: 1400, height: 1500 };

const THREAD_ID = 't-long';

const TURNS = 40;

const LAST_ANSWER = 'The final answer closes the long conversation.';

const NOW = '2026-12-11T10:00:00Z';

/**
 * Answers a request with JSON.
 *
 * @param route - The intercepted request.
 * @param body - The body.
 */
async function json(route: Route, body: unknown): Promise<void> {
  await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
}

/**
 * Builds the history of a conversation far taller than the viewport.
 *
 * @returns The messages, oldest first, ending with {@link LAST_ANSWER}.
 */
function longHistory(): Record<string, unknown>[] {
  const messages: Record<string, unknown>[] = [];
  for (let index = 1; index <= TURNS; index += 1) {
    const base = {
      tool: null,
      delegation: null,
      delegation_id: null,
      created_at: NOW,
      turn_id: `turn-${String(index)}`,
      usage: null,
      cost_usd: null,
    };
    messages.push({
      ...base,
      id: `m-${String(index)}-user`,
      role: 'user',
      text: `Question ${String(index)}`,
    });
    messages.push({
      ...base,
      id: `m-${String(index)}-assistant`,
      role: 'assistant',
      text:
        index === TURNS
          ? LAST_ANSWER
          : `Answer ${String(index)}.\n\nA second paragraph keeps each turn tall.\n\nAnd a third.`,
    });
  }
  return messages;
}

/**
 * Serves one long thread for the page: listed in the sidebar, its history, and an event
 * stream that sends nothing.
 *
 * @param page - The page.
 */
async function mockLongThread(page: Page): Promise<void> {
  const thread = {
    id: THREAD_ID,
    title: 'Long conversation',
    created_at: NOW,
    updated_at: NOW,
    last_message_preview: LAST_ANSWER,
  };
  await page.route('**/api/chat/threads**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname.replace(/^\/api\/chat/, '');
    if (path === '/threads' && request.method() === 'GET') {
      await json(route, [thread]);
    } else if (path === `/threads/${THREAD_ID}/messages` && request.method() === 'GET') {
      await json(route, longHistory());
    } else if (path === `/threads/${THREAD_ID}/events`) {
      await route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' },
        body: 'retry: 600000\n\n',
      });
    } else {
      await route.fallback();
    }
  });
}

/**
 * Measures where an element's box ends.
 *
 * @param locator - The element.
 * @returns The bottom edge in viewport pixels, or null when it has no box.
 */
async function bottomEdge(locator: Locator): Promise<number | null> {
  const box = await locator.boundingBox();
  return box === null ? null : box.y + box.height;
}

/**
 * Checks that the shell fills the viewport: the sidebar and the main area run to its
 * bottom edge and the document itself does not scroll.
 *
 * @param page - The page.
 */
async function expectShellFillsViewport(page: Page): Promise<void> {
  const sidebar = page.getByRole('complementary', { name: 'Sidebar' });
  await expect(sidebar).toBeVisible();
  await expect.poll(async () => (await sidebar.boundingBox())?.height).toBe(VIEWPORT.height);
  await expect.poll(() => bottomEdge(page.locator('main#main'))).toBe(VIEWPORT.height);
  const documentHeight = await page.evaluate(() => document.documentElement.scrollHeight);
  expect(documentHeight).toBe(VIEWPORT.height);
}

test.use({ viewport: VIEWPORT });

for (const path of ['/overview', '/agents']) {
  test(`fills a tall viewport on ${path}`, async ({ page }) => {
    await page.goto(path);
    await expectShellFillsViewport(page);
  });
}

test('scrolls a long conversation inside its pane with the composer pinned', async ({ page }) => {
  await mockLongThread(page);
  await page.goto(`/chat/${THREAD_ID}`);

  const log = page.getByRole('log', { name: 'Conversation' });
  await expect(log.getByText('Question 1', { exact: true })).toBeAttached();
  await expectShellFillsViewport(page);

  const composer = page.getByLabel('Message', { exact: true });
  await expect(composer).toBeInViewport();

  const sizes = await log.evaluate((element) => ({
    scrollHeight: element.scrollHeight,
    clientHeight: element.clientHeight,
  }));
  expect(sizes.clientHeight).toBeLessThan(VIEWPORT.height);
  expect(sizes.scrollHeight).toBeGreaterThan(sizes.clientHeight);

  const logBox = await log.boundingBox();
  const composerBox = await composer.boundingBox();
  expect(logBox).not.toBeNull();
  expect(composerBox).not.toBeNull();
  if (logBox !== null && composerBox !== null) {
    expect(logBox.y + logBox.height).toBeLessThanOrEqual(composerBox.y);
    expect(composerBox.y + composerBox.height).toBeLessThanOrEqual(VIEWPORT.height);
  }

  await log.evaluate((element) => {
    element.scrollTop = 0;
  });
  const last = log.getByText(LAST_ANSWER);
  await expect(last).not.toBeInViewport();

  await last.scrollIntoViewIfNeeded();
  await expect(last).toBeInViewport();
  await expect(composer).toBeInViewport();
  const scrolled = await log.evaluate((element) => element.scrollTop);
  expect(scrolled).toBeGreaterThan(0);
  const pageScroll = await page.evaluate(() => document.scrollingElement?.scrollTop ?? 0);
  expect(pageScroll).toBe(0);
  const mainScroll = await page.locator('main#main').evaluate((element) => element.scrollTop);
  expect(mainScroll).toBe(0);
});

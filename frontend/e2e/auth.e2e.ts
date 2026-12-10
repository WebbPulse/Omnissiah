/**
 * Requests without the session cookie, or from another origin, are refused and change
 * nothing on disk.
 */

import { request as playwrightRequest } from '@playwright/test';

import { configText, expect, origin, test } from './harness';

test('refuses an unauthenticated read and write', async () => {
  const before = configText();
  const anonymous = await playwrightRequest.newContext({ baseURL: origin });
  try {
    expect((await anonymous.get('/api/scopes')).status()).toBe(401);
    const write = await anonymous.put('/api/global-cap', { data: { daily_budget_usd: 1 } });
    expect(write.status()).toBe(401);
    expect((await anonymous.get('/session?token=not-the-token')).status()).toBe(401);
  } finally {
    await anonymous.dispose();
  }
  expect(configText()).toBe(before);
});

test('refuses a signed-in write from another origin', async ({ page }) => {
  const before = configText();
  const write = await page.request.put(`${origin}/api/global-cap`, {
    data: { daily_budget_usd: 1 },
    headers: { Origin: 'https://attacker.invalid' },
  });
  expect(write.status()).toBe(403);
  expect(configText()).toBe(before);
});

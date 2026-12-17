/**
 * The overview page: today's spend from the fake runtime, the running agent, the latest
 * recorded actions and the server's health.
 */

import { cli, expect, screenshot, test } from './harness';

test('summarises spend, running agents and the latest actions', async ({ page }, testInfo) => {
  await page.goto('/overview');
  await expect(page.getByRole('heading', { level: 2, name: 'Overview' })).toBeVisible();
  await expect(page.getByText('Server answering')).toBeVisible();
  await expect(page.getByText(/Kill switch off/)).toBeVisible();

  const spend = page.getByRole('region', { name: 'Spend today' });
  await expect(spend.getByRole('definition').first()).toHaveText('$1.25');
  await expect(spend).toContainText('$0.50');
  const ceiling = /^global: \$[\d.,]+ of (\$[\d.,]+)/m.exec(cli('budgets'))?.[1];
  expect(ceiling).toBeDefined();
  await expect(spend).toContainText(`Daily cap${ceiling ?? ''}`);

  const running = page.getByRole('list', { name: 'Running now' });
  await expect(running.getByRole('link', { name: 'Omnissiah' })).toBeVisible();

  const latest = page.getByRole('list', { name: 'Latest actions' });
  await expect(latest).toContainText('open_pull_request');

  await screenshot(page, testInfo, 'overview');
});

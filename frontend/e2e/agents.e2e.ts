/**
 * The Agents screen shows the seeded running SME and the spend the fake runtime reported.
 */

import { cli, evidence, expect, screenshot, test } from './harness';

test('shows the seeded running agent and its spend from the fake runtime', async ({
  page,
}, testInfo) => {
  const served = evidence();
  expect(served.runtime).toBe('ScriptedRuntime');
  expect(served.runtime_turns).toBe(1);
  expect(served.model_guard).toBe(true);
  expect(served.turn_cost_micro_usd).toBe(1_250_000);

  await page.goto('/agents');
  await expect(page.getByRole('heading', { level: 2, name: 'Agents' })).toBeVisible();
  const row = page.getByRole('row', { name: /project-OMNI/ });
  await expect(row).toContainText('Omnissiah');
  await expect(row).toContainText('Running');
  await expect(row).toContainText('fake-runtime');
  await expect(row).toContainText('$1.25');
  await expect(row).toContainText('open_pull_request');
  await expect(page.getByRole('navigation').getByRole('link', { name: 'Activity' })).toBeVisible();
  await expect(page.getByRole('row', { name: /project-WEB/ })).toContainText('Dormant');

  const spend = page.getByRole('region', { name: /Spend today/ });
  await expect(spend.getByRole('definition').first()).toHaveText('$1.25');
  await expect(spend).toContainText('$0.50');
  await expect(spend).toContainText('$20.00');

  const status = cli('status');
  expect(status).toMatch(/project-OMNI\s+running\s+propose\s+\d+\s+fake-runtime/);
  expect(cli('budgets')).toContain('global: $1.75 of $20.00');

  await screenshot(page, testInfo, 'agents');
});

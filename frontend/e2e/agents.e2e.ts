/**
 * The agents pages show the seeded running SME, its lease and spend from the fake runtime,
 * its recorded activity, and the size of the swarm with the subagents it spawned.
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

  await page.goto('/agents?view=table');
  await expect(page.getByRole('heading', { level: 2, name: 'Agents' })).toBeVisible();
  const swarm = page.getByLabel('Swarm');
  await expect(swarm).toContainText(/Swarm\s*\d+/);
  await expect(swarm).toContainText(/SMEs\s*\d+/);
  await expect(swarm).toContainText(/Subagents\s*\d+/);
  await expect(swarm).toContainText(/Running\s*\d+/);
  await expect(page.getByRole('columnheader', { name: /Subagents/ })).toBeVisible();
  const row = page.getByRole('row', { name: /project-OMNI/ });
  await expect(row).toContainText('Omnissiah');
  await expect(row).toContainText('Running');
  await expect(row).toContainText('fake-runtime');
  await expect(row).toContainText('$1.25');
  await expect(row).toContainText('open_pull_request');
  await expect(page.getByRole('navigation').getByRole('link', { name: 'Activity' })).toBeVisible();
  await expect(page.getByRole('row', { name: /project-WEB/ })).toContainText('Dormant');
  await screenshot(page, testInfo, 'agents');

  await page.getByRole('tab', { name: 'Tree' }).click();
  await expect(page.getByRole('treeitem', { name: 'Omnissiah' })).toBeVisible();

  await page.goto('/agents#agent-project-OMNI');
  await expect(page).toHaveURL(/\/agents\/project-OMNI$/);
  await expect(page.getByRole('heading', { level: 2, name: 'Omnissiah' })).toBeVisible();
  const lease = page.getByRole('region', { name: 'Lease' });
  await expect(lease).toContainText('fake-runtime');
  await expect(page.getByRole('region', { name: 'Subagents' })).toBeVisible();
  await page.getByRole('tab', { name: 'Activity' }).click();
  await expect(page).toHaveURL(/tab=activity/);
  await expect(page.getByRole('table', { name: 'Activity' })).toContainText('open_pull_request');

  const status = cli('status');
  expect(status).toMatch(/project-OMNI\s+running\s+propose\s+\d+\s+\S+\s+fake-runtime/);
  expect(status).toMatch(
    /Swarm: \d+ agents, \d+ SMEs and \d+ subagents \(\d+ queued, \d+ running, \d+ finished, \d+ failed\)/,
  );
  expect(cli('budgets')).toContain('global: $1.75 of $20.00');
});

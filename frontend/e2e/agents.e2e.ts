/**
 * The agents pages show the seeded running SME, its lease and spend from the fake runtime,
 * its recorded activity, the size of the swarm, and the subagents it spawned as rows under
 * it in the tree and the table.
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
  const row = page
    .getByRole('row')
    .filter({ has: page.getByRole('link', { name: 'Omnissiah', exact: true }) });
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

test('shows the running subagent as a row under the SME that spawned it', async ({ page }) => {
  await page.goto('/agents');
  const sme = page.getByRole('treeitem', { name: 'Omnissiah', exact: true });
  await expect(sme).toBeVisible();
  await expect(sme).toHaveAttribute('aria-expanded', 'true');
  await expect(sme.getByLabel('2 subagents')).toBeVisible();

  const running = page.getByRole('treeitem', { name: 'fix-login', exact: true });
  await expect(running).toBeVisible();
  const level = Number(await sme.getAttribute('aria-level'));
  await expect(running).toHaveAttribute('aria-level', String(level + 1));
  await expect(running).toContainText('Running');
  await expect(running).toContainText('OMNI-7');
  await expect(running).toContainText('$0.42');

  const finished = page.getByRole('treeitem', { name: '1 finished', exact: true });
  await expect(finished).toBeVisible();
  await expect(page.getByRole('treeitem', { name: 'docs-pass', exact: true })).toBeHidden();
  const expand = page.getByRole('button', { name: 'Expand 1 finished', exact: true });
  await expect(expand).toBeVisible();
  await expand.click();
  await expect(page.getByRole('treeitem', { name: 'docs-pass', exact: true })).toBeVisible();

  await page.goto('/agents?view=table&kind=subagent');
  const row = page
    .getByRole('row')
    .filter({ has: page.getByRole('link', { name: 'fix-login', exact: true }) });
  await expect(row).toBeVisible();
  await expect(row).toContainText('Omnissiah');
  await expect(row).toContainText('Running');
  await expect(row).toContainText('$0.42');
  const done = page
    .getByRole('row')
    .filter({ has: page.getByRole('link', { name: 'docs-pass', exact: true }) });
  await expect(done).toContainText('Finished');

  await page.goto('/agents');
  const link = page
    .getByRole('treeitem', { name: 'fix-login', exact: true })
    .getByRole('link', { name: 'fix-login', exact: true });
  await expect(link).toBeVisible();
  await link.click();
  await expect(page).toHaveURL(
    /\/agents\/project-OMNI#subagent-WebbPulse%2FOmnissiah%2Ffix-login$/,
  );
  const target = page
    .getByRole('region', { name: 'Subagents' })
    .getByRole('listitem', { name: 'fix-login', exact: true });
  await expect(target).toBeVisible();
  await expect(target).toHaveAttribute('aria-current', 'true');
});

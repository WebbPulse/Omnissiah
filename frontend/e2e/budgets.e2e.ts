/**
 * The Budgets screen: a scope's daily budget and the global ceiling, written to disk.
 */

import { cli, configText, expect, screenshot, test } from './harness';

test("charges a settled turn to its scope's budget", async ({ page }) => {
  await page.goto('/budgets');
  const table = page.getByRole('table', { name: 'Scope daily budgets' });
  const link = page.getByRole('link', { name: 'omnissiah', exact: true });
  const row = table.getByRole('row').filter({ has: link });
  const cells = row.getByRole('cell');
  await expect(cells.nth(2)).toHaveText('$1.25');
  await expect(cells.nth(3)).toHaveText('$1.75');
  await expect(cells.nth(4)).toContainText('$3.25');
  expect(cli('budgets')).toMatch(/^ {2}omnissiah: \$1\.75 of \$5\.00$/m);
  await expect(page.getByRole('table', { name: 'Spend by agent' })).toBeVisible();
});

test('sets and removes a scope budget, writing the manifest', async ({ page }) => {
  await page.goto('/budgets');
  await page.getByRole('link', { name: 'Edit budget for site' }).click();
  const editor = page.getByRole('dialog', { name: 'Daily budget for site' });
  await editor.getByLabel('Daily budget for site in US dollars').fill('2.5');
  await editor.getByRole('button', { name: 'Save' }).click();
  await expect(editor).toBeHidden();
  const table = page.getByRole('table', { name: 'Scope daily budgets' });
  const link = page.getByRole('link', { name: 'site', exact: true });
  const row = table.getByRole('row').filter({ has: link });
  await expect(row).toContainText('$2.50');
  await expect.poll(() => cli('budgets')).toMatch(/^ {2}site: \$0\.00 of \$2\.50$/m);

  await page.getByRole('button', { name: 'Remove budget for site' }).click();
  const confirm = page.getByRole('dialog', { name: 'Remove the budget for site?' });
  await confirm.getByRole('button', { name: 'Remove budget' }).click();
  await expect(confirm).toBeHidden();
  await expect(row).toContainText('No budget');
  await expect.poll(() => cli('budgets')).toMatch(/^ {2}site: \$0\.00, no budget$/m);
});

test('sets the global ceiling, writing the config file', async ({ page }, testInfo) => {
  await page.goto('/budgets');
  const ceiling = page.getByRole('region', { name: 'Global daily ceiling' });
  await expect(ceiling).toContainText('$20.00');

  await ceiling.getByRole('link', { name: 'Edit ceiling' }).click();
  const editor = page.getByRole('dialog', { name: 'Global daily ceiling' });
  await editor.getByLabel('Global daily ceiling in US dollars').fill('25');
  await editor.getByRole('button', { name: 'Save' }).click();
  await expect(editor).toBeHidden();
  await expect(ceiling.getByRole('definition').first()).toHaveText('$25.00');
  expect(configText()).toMatch(/^daily_budget_usd = 25(\.0)?$/m);
  expect(cli('budgets')).toContain('of $25.00');

  await screenshot(page, testInfo, 'budgets');

  await ceiling.getByRole('link', { name: 'Edit ceiling' }).click();
  await editor.getByLabel('Global daily ceiling in US dollars').fill('20');
  await editor.getByRole('button', { name: 'Save' }).click();
  await expect(editor).toBeHidden();
  await expect(ceiling.getByRole('definition').first()).toHaveText('$20.00');
  expect(configText()).toMatch(/^daily_budget_usd = 20(\.0)?$/m);
});

/**
 * The Budgets screen: a scope's daily budget and the global ceiling, written to disk.
 */

import { cli, configText, expect, screenshot, test } from './harness';

test("charges a settled turn to its scope's budget", async ({ page }) => {
  await page.goto('/budgets');
  const row = page.getByRole('row', { name: /omnissiah/ });
  const cells = row.getByRole('cell');
  await expect(cells.nth(2)).toHaveText('$1.25');
  await expect(cells.nth(3)).toHaveText('$1.75');
  await expect(cells.nth(4)).toContainText('$3.25');
  expect(cli('budgets')).toMatch(/^ {2}omnissiah: \$1\.75 of \$5\.00$/m);
});

test('sets a scope budget, writing the manifest', async ({ page }) => {
  await page.goto('/budgets');
  const toggle = page.getByRole('switch', { name: 'Daily budget for site' });
  await expect(toggle).toHaveAttribute('aria-checked', 'false');

  await toggle.click();
  await page.getByLabel('Daily budget for site in US dollars').fill('2.5');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(page.getByRole('row', { name: /site/ })).toContainText('$2.50');
  await expect.poll(() => cli('budgets')).toMatch(/^ {2}site: \$0\.00 of \$2\.50$/m);

  await toggle.click();
  await expect(toggle).toHaveAttribute('aria-checked', 'false');
  await expect.poll(() => cli('budgets')).toMatch(/^ {2}site: \$0\.00, no budget$/m);
});

test('sets the global ceiling, writing the config file', async ({ page }, testInfo) => {
  await page.goto('/budgets');
  const ceiling = page.getByRole('region', { name: 'Global daily ceiling' });
  await expect(ceiling).toContainText('$20.00');

  await ceiling.getByRole('button', { name: 'Edit ceiling' }).click();
  await page.getByLabel('Global daily ceiling in US dollars').fill('25');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(ceiling.getByRole('definition').first()).toHaveText('$25.00');
  expect(configText()).toMatch(/^daily_budget_usd = 25(\.0)?$/m);
  expect(cli('budgets')).toContain('of $25.00');

  await screenshot(page, testInfo, 'budgets');

  await ceiling.getByRole('button', { name: 'Edit ceiling' }).click();
  await page.getByLabel('Global daily ceiling in US dollars').fill('20');
  await page.getByRole('button', { name: 'Save' }).click();
  await expect(ceiling.getByRole('definition').first()).toHaveText('$20.00');
  expect(configText()).toMatch(/^daily_budget_usd = 20(\.0)?$/m);
});

/**
 * A CLI round-trip: what the CLI writes, a reload of the running UI shows.
 */

import { cli, expect, test } from './harness';

test('shows a CLI edit after a reload', async ({ page }) => {
  await page.goto('/budgets');
  await expect(page.getByRole('row', { name: /omnissiah/ })).toContainText('Off');

  cli('scope', 'budget', 'omnissiah', '3');
  await page.reload();
  await expect(page.getByRole('row', { name: /omnissiah/ })).toContainText('$3.00');

  cli('autonomy', 'site', 'shadow');
  await page.goto('/scopes');
  await expect(page.getByLabel('Autonomy for site')).toHaveValue('shadow');

  cli('autonomy', 'site', 'manifest');
  cli('scope', 'budget', 'omnissiah', 'off');
  await page.reload();
  await expect(page.getByLabel('Autonomy for site')).toHaveValue('manifest');
});

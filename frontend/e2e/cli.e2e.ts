/**
 * A CLI round-trip: what the CLI writes, a reload of the running UI shows.
 */

import { cli, expect, test } from './harness';

test('shows a CLI edit after a reload', async ({ page }) => {
  await page.goto('/budgets');
  await expect(page.getByRole('row', { name: /omnissiah/ })).toContainText('$5.00');

  cli('scope', 'budget', 'omnissiah', '3');
  await page.reload();
  await expect(page.getByRole('row', { name: /omnissiah/ })).toContainText('$3.00');

  cli('autonomy', 'site', 'shadow');
  await page.goto('/scopes/site');
  const autonomy = page.getByRole('group', { name: 'Autonomy for site' });
  await expect(autonomy.getByRole('button', { name: 'Shadow' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );

  cli('autonomy', 'site', 'manifest');
  cli('scope', 'budget', 'omnissiah', '5');
  await page.reload();
  await expect(page.getByText('Set by the manifest.')).toBeVisible();
});

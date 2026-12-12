/**
 * The Constraints screen: the recorded constraints read through the local API, offered
 * read-only when no ownership config names the person as a writer.
 */

import { expect, screenshot, test } from './harness';

test('lists the constraints read-only and switches tabs', async ({ page }, testInfo) => {
  await page.goto('/constraints');
  await expect(page.getByRole('heading', { name: 'Constraints', exact: true })).toBeVisible();
  await expect(page.getByText(/Only the ownership config's owner/)).toBeVisible();
  await expect(page.getByRole('link', { name: 'New constraint' })).toHaveCount(0);

  const tabs = page.getByRole('tablist', { name: 'Constraint state' });
  await tabs.getByRole('tab', { name: /^All/ }).click();
  await expect(page).toHaveURL(/\?state=all$/);
  await expect(tabs.getByRole('tab', { name: /^All/ })).toHaveAttribute('aria-selected', 'true');

  await screenshot(page, testInfo, 'constraints');
});

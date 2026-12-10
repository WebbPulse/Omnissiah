/**
 * The Scopes screen: opting a scope out and in, raising autonomy to act behind its
 * confirmation, and the standing directive read from the fake tracker.
 */

import { cli, evidence, expect, scopeRow, screenshot, test } from './harness';

test('opts a scope out and back in, writing the manifest', async ({ page }) => {
  await page.goto('/scopes');
  const optIn = page.getByRole('switch', { name: 'Opt site in' });
  await expect(optIn).toBeChecked();

  await optIn.click();
  await expect(optIn).not.toBeChecked();
  await expect.poll(() => scopeRow('site')[1]).toBe('no');
  expect(cli('budgets')).toMatch(/site: .*\(opted out\)/);

  await optIn.click();
  await expect(optIn).toBeChecked();
  await expect.poll(() => scopeRow('site')[1]).toBe('yes');
});

test('raises autonomy to act only once the confirmation is accepted', async ({ page }) => {
  await page.goto('/scopes');
  const autonomy = page.getByLabel('Autonomy for omnissiah');
  const confirm = page.getByRole('alertdialog', { name: 'Confirm act for omnissiah' });

  await autonomy.selectOption('act');
  await expect(confirm).toBeVisible();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toBeHidden();
  expect(scopeRow('omnissiah').slice(2, 4)).toEqual(['propose', 'manifest']);

  await autonomy.selectOption('act');
  await confirm.getByRole('button', { name: 'Allow merging' }).click();
  await expect(confirm).toBeHidden();
  await expect(page.getByRole('row', { name: /omnissiah/ })).toContainText('runtime override');
  await expect.poll(() => scopeRow('omnissiah').slice(2, 4)).toEqual(['act', 'override']);

  cli('autonomy', 'omnissiah', 'manifest');
});

test('shows each standing directive from the fake tracker', async ({ page }, testInfo) => {
  await page.goto('/scopes');
  const trusted = page.locator('td[data-slot="standing-directive"][data-scope-id="omnissiah"]');
  await expect(trusted).toContainText('From Standupless (project OMNI)');
  await expect(trusted.locator('blockquote')).toHaveText(
    'Keep the local UI covered by the Playwright suite.',
  );
  await expect(trusted.getByRole('link', { name: 'Edit in Standupless' })).toBeVisible();

  const untrusted = page.locator('td[data-slot="standing-directive"][data-scope-id="site"]');
  await expect(untrusted.getByRole('note')).toContainText('Not followed');

  const served = evidence();
  expect(served.tracker).toBe('InMemoryTracker');
  expect(served.directive_reads).toEqual(expect.arrayContaining(['OMNI', 'WEB']));

  await screenshot(page, testInfo, 'scopes');
});

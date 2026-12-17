/**
 * The Scopes screens: opting a scope out and in from the list, raising autonomy to act
 * behind its confirmation and resetting it on the detail page, and the standing directive
 * read from the fake tracker.
 */

import { cli, evidence, expect, scopeRow, screenshot, test } from './harness';

test('opts a scope out and back in, writing the manifest', async ({ page }) => {
  await page.goto('/scopes');
  const enabled = page.getByRole('switch', { name: 'Enable site' });
  await expect(enabled).toHaveAttribute('aria-checked', 'true');

  await enabled.click();
  await expect(enabled).toHaveAttribute('aria-checked', 'false');
  await expect.poll(() => scopeRow('site')[1]).toBe('no');
  expect(cli('budgets')).toMatch(/site: .*\(opted out\)/);

  await enabled.click();
  await expect(enabled).toHaveAttribute('aria-checked', 'true');
  await expect.poll(() => scopeRow('site')[1]).toBe('yes');
});

test('raises autonomy to act only once the confirmation is accepted', async ({ page }) => {
  await page.goto('/scopes');
  await page.getByRole('link', { name: 'omnissiah', exact: true }).click();
  await expect(page).toHaveURL(/\/scopes\/omnissiah$/);
  const autonomy = page.getByRole('group', { name: 'Autonomy for omnissiah' });
  const confirm = page.getByRole('dialog', { name: 'Allow omnissiah to merge?' });

  await autonomy.getByRole('button', { name: 'Act' }).click();
  await expect(confirm).toBeVisible();
  await confirm.getByRole('button', { name: 'Cancel' }).click();
  await expect(confirm).toBeHidden();
  expect(scopeRow('omnissiah').slice(2, 4)).toEqual(['propose', 'manifest']);

  await autonomy.getByRole('button', { name: 'Act' }).click();
  await confirm.getByRole('button', { name: 'Allow merging' }).click();
  await expect(confirm).toBeHidden();
  await expect(page.getByText('Runtime override.')).toBeVisible();
  await expect.poll(() => scopeRow('omnissiah').slice(2, 4)).toEqual(['act', 'override']);

  await page.getByRole('button', { name: 'Reset to manifest (Propose)' }).click();
  await expect(page.getByText('Set by the manifest.')).toBeVisible();
  await expect.poll(() => scopeRow('omnissiah').slice(2, 4)).toEqual(['propose', 'manifest']);
});

test('shows each standing directive from the fake tracker', async ({ page }, testInfo) => {
  await page.goto('/scopes/omnissiah');
  const trusted = page.locator('[data-slot="standing-directive"][data-scope-id="omnissiah"]');
  await expect(trusted).toContainText('From Standupless (project OMNI)');
  await expect(trusted.locator('blockquote')).toHaveText(
    'Keep the local UI covered by the Playwright suite.',
  );
  await expect(trusted.getByRole('link', { name: 'Edit in Standupless' })).toBeVisible();
  await screenshot(page, testInfo, 'scope-detail');

  await page.goto('/scopes/site');
  const untrusted = page.locator('[data-slot="standing-directive"][data-scope-id="site"]');
  await expect(untrusted.getByRole('note')).toContainText('Not followed');

  const served = evidence();
  expect(served.tracker).toBe('InMemoryTracker');
  expect(served.directive_reads).toEqual(expect.arrayContaining(['OMNI', 'WEB']));

  await page.goto('/scopes');
  await expect(page.getByRole('table', { name: 'Scopes', exact: true })).toBeVisible();
  await screenshot(page, testInfo, 'scopes');
});

/**
 * The shell around every page: the command palette, the keyboard shortcuts, the theme,
 * a full reload of each route, the screen an ended session shows, the session link's
 * `next` redirect and the sidebar's conversation rename.
 */

import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import type { Page } from '@playwright/test';

import { expect, home, origin, test } from './harness';

/** Each route a reload must land on, with the section its breadcrumb starts with. */
const ROUTES: readonly { path: string; section: string }[] = [
  { path: '/chat', section: 'Chat' },
  { path: '/overview', section: 'Overview' },
  { path: '/agents', section: 'Agents' },
  { path: '/agents/project-OMNI', section: 'Agents' },
  { path: '/activity', section: 'Activity' },
  { path: '/scopes', section: 'Scopes' },
  { path: '/scopes/omnissiah', section: 'Scopes' },
  { path: '/budgets', section: 'Budgets' },
  { path: '/constraints', section: 'Constraints' },
  { path: '/settings', section: 'Settings' },
];

/**
 * Waits for the shell to render a section.
 *
 * @param page - The page.
 * @param section - The section the breadcrumb should start with.
 */
async function expectSection(page: Page, section: string): Promise<void> {
  const trail = page.getByRole('list', { name: 'Breadcrumb' });
  await expect(trail.getByRole('listitem').first()).toHaveText(section);
  await expect(page.getByRole('heading', { name: 'Page not found' })).toHaveCount(0);
}

/**
 * Follows the session link the fixture wrote with a `next` target, outside the browser
 * so the token never reaches a trace.
 *
 * @param next - The `next` query value.
 * @returns The redirect's status, its target and the cookie it sets.
 */
async function exchange(
  next: string,
): Promise<{ status: number; location: string | null; cookie: string | undefined }> {
  const url = new URL(readFileSync(join(home, 'session-url'), 'utf8').trim());
  url.searchParams.set('next', next);
  const response = await fetch(url, { redirect: 'manual' });
  return {
    status: response.status,
    location: response.headers.get('location'),
    cookie: response.headers.getSetCookie()[0]?.split(';')[0],
  };
}

test('opens the palette and runs a command from it', async ({ page }) => {
  await page.goto('/overview');
  await expectSection(page, 'Overview');

  await page.keyboard.press('ControlOrMeta+k');
  const palette = page.getByRole('dialog', { name: 'Command palette' });
  await expect(palette).toBeVisible();
  const search = palette.getByRole('combobox', { name: 'Command' });
  await expect(search).toBeFocused();

  await search.fill('constraints');
  await palette
    .getByRole('option', { name: /Constraints/ })
    .first()
    .click();
  await expect(palette).toBeHidden();
  await expect(page).toHaveURL(/\/constraints$/);
  await expectSection(page, 'Constraints');

  await page.getByRole('button', { name: /Search or run a command/ }).click();
  await expect(palette).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(palette).toBeHidden();
});

test('answers the keyboard shortcuts', async ({ page }) => {
  await page.goto('/overview');
  await expectSection(page, 'Overview');

  await page.keyboard.press('?');
  const help = page.getByRole('dialog', { name: 'Keyboard shortcuts' });
  await expect(help).toBeVisible();
  await expect(help.getByRole('region', { name: 'Navigation' })).toContainText('Go to Agents');
  await page.keyboard.press('Escape');
  await expect(help).toBeHidden();

  await page.keyboard.press('g');
  await page.keyboard.press('a');
  await expect(page).toHaveURL(/\/agents$/);
  await expectSection(page, 'Agents');

  await page.keyboard.press('g');
  await page.keyboard.press('b');
  await expect(page).toHaveURL(/\/budgets$/);
  await expectSection(page, 'Budgets');
});

test('switches the theme and keeps it across a reload', async ({ page }) => {
  await page.goto('/overview');
  const root = page.locator('html');
  await expect(root).toHaveAttribute('data-theme', 'dark');
  await expectSection(page, 'Overview');

  await page.keyboard.press('ControlOrMeta+k');
  const palette = page.getByRole('dialog', { name: 'Command palette' });
  await expect(palette).toBeVisible();
  await palette.getByRole('combobox', { name: 'Command' }).fill('switch theme');
  await palette.getByRole('option', { name: /Switch theme/ }).click();
  await expect(root).toHaveAttribute('data-theme', 'light');

  await page.reload();
  await expect(root).toHaveAttribute('data-theme', 'light');

  await page.goto('/settings');
  const theme = page.getByRole('group', { name: 'Theme' });
  await expect(theme.getByRole('button', { name: 'Light' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await theme.getByRole('button', { name: 'Dark' }).click();
  await expect(root).toHaveAttribute('data-theme', 'dark');
});

for (const route of ROUTES) {
  test(`reloads ${route.path} in place`, async ({ page }) => {
    await page.goto(route.path);
    await expectSection(page, route.section);
    await page.reload();
    await expect(page).toHaveURL(`${origin}${route.path}`);
    await expectSection(page, route.section);
  });
}

test('shows the ended session screen once the API refuses the session', async ({
  page,
  context,
}) => {
  await page.goto('/overview');
  await expectSection(page, 'Overview');

  await context.clearCookies();
  await page.reload();
  const ended = page.getByRole('alertdialog', { name: 'This session ended' });
  await expect(ended).toBeVisible();
  await expect(ended).toContainText('omnissiah ui');
});

test('lands on the page the session link names', async ({ page, context }) => {
  const sent = await exchange('/agents?view=table');
  expect(sent.status).toBe(303);
  expect(sent.location).toBe('/agents?view=table');
  expect(sent.cookie).toBeDefined();

  const offsite = await exchange('//attacker.invalid/agents');
  expect(offsite.status).toBe(303);
  expect(offsite.location).toBe('/');

  await context.clearCookies();
  const pair = sent.cookie ?? '';
  const separator = pair.indexOf('=');
  await context.addCookies([
    { name: pair.slice(0, separator), value: pair.slice(separator + 1), url: `${origin}/` },
  ]);
  await page.goto(sent.location ?? '/');
  await expectSection(page, 'Agents');
  await expect(page.getByRole('alertdialog', { name: 'This session ended' })).toHaveCount(0);
});

test('renames a conversation from the sidebar', async ({ page }) => {
  const title = `Shell rename ${String(Date.now())}`;
  const created = await page.request.post(`${origin}/api/chat/threads`, {
    data: { title },
    headers: { Origin: origin },
  });
  expect(created.status()).toBe(201);

  await page.goto('/overview');
  const recent = page.getByRole('region', { name: 'Recent conversations' });
  await expect(recent.getByRole('link', { name: title })).toBeVisible();

  await recent.getByRole('button', { name: `Rename ${title}` }).click();
  const field = recent.getByRole('textbox', { name: 'Conversation title' });
  await expect(field).toBeFocused();
  await field.fill(`${title} renamed`);
  await field.press('Enter');
  await expect(recent.getByRole('link', { name: `${title} renamed` })).toBeVisible();

  await recent.getByRole('button', { name: `Rename ${title} renamed` }).click();
  await recent.getByRole('textbox', { name: 'Conversation title' }).fill('Discarded');
  await page.keyboard.press('Escape');
  await expect(recent.getByRole('link', { name: `${title} renamed` })).toBeVisible();
  await expect(recent.getByRole('link', { name: 'Discarded' })).toHaveCount(0);
});

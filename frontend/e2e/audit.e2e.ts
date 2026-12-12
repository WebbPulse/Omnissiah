/**
 * The activity page: filtering to one turn shows the actions `omnissiah logs --audit
 * --turn` prints for it, newest first.
 */

import { cli, expect, screenshot, test } from './harness';

/**
 * Parses `omnissiah logs --audit` lines into each action's turn and tool.
 *
 * @param output - What the command printed.
 * @returns The actions, oldest first.
 */
function auditActions(output: string): { turn: string; tool: string }[] {
  return output
    .split('\n')
    .filter((line) => line.trim() !== '')
    .map((line) => {
      const [, turnField = '', , tool = ''] = line.split(' ');
      return { turn: turnField.replace('turn=', ''), tool };
    });
}

test('filters to one turn, matching logs --audit --turn', async ({ page }, testInfo) => {
  const turns = [
    ...new Set(auditActions(cli('logs', '--audit', '--sme', 'project-OMNI')).map((a) => a.turn)),
  ];
  expect(turns).toHaveLength(2);
  const turn = turns[0] ?? '';
  const expected = auditActions(cli('logs', '--audit', '--turn', turn)).map((a) => a.tool);
  expect(expected).toEqual(['get_issue', 'add_comment']);

  await page.goto('/activity');
  await expect(page.getByRole('heading', { level: 2, name: 'Activity' })).toBeVisible();
  const table = page.getByRole('table', { name: 'Activity' });
  await expect(table).toBeVisible();
  await screenshot(page, testInfo, 'audit');

  await page
    .getByRole('button', { name: `Only turn ${turn}` })
    .first()
    .click();
  await expect(page).toHaveURL(new RegExp(`turn=${turn}`));
  await expect(page.getByRole('textbox', { name: 'Turn' })).toHaveValue(turn);
  await expect(table.locator('button[data-entry]')).toHaveText([...expected].reverse());

  await table.locator('button[data-entry]').first().click();
  const drawer = page.getByRole('dialog');
  await expect(drawer).toContainText(expected[expected.length - 1] ?? '');
  await expect(drawer.getByRole('link', { name: 'Open turn in chat' })).toBeVisible();
});

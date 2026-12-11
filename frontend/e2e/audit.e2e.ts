/**
 * The Audit screen: filtering to one turn shows the actions `omnissiah logs --audit
 * --turn` prints for it.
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

  await page.goto('/audit');
  await expect(page.getByRole('heading', { level: 2, name: 'Audit' })).toBeVisible();
  await expect(page.locator('tbody')).toHaveCount(3);
  await screenshot(page, testInfo, 'audit');

  await page.getByRole('button', { name: `Only turn ${turn}` }).click();
  await expect(page.getByRole('textbox', { name: 'Turn' })).toHaveValue(turn);
  const group = page.locator('tbody');
  await expect(group).toHaveCount(1);
  await expect(group).toHaveAttribute('aria-label', `project-OMNI turn ${turn}`);
  const tools = group.locator('tr:not(.audit-turn) th code');
  await expect(tools).toHaveText([...expected].reverse());
});

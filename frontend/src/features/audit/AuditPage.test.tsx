import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { renderWithApp, type JsonRoutes } from '../../test/renderWithApp';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { entry } from './fixtures';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
});

const ENTRIES = [
  entry({
    seq: 5,
    at: '2026-12-10T12:00:04Z',
    tool: 'comment',
    outcome: 'denied',
    writes: true,
    detail: 'observe only',
    turn: 'bbbbbbbbbbbb',
    cause: ['e2'],
    agent_id: 'project-CAR',
    issue: 'CAR-3',
    target: 'CAR-3',
  }),
  entry({
    seq: 4,
    at: '2026-12-10T12:00:03Z',
    tool: 'set_issue_status',
    outcome: 'shadowed',
    writes: true,
    shadow: true,
  }),
  entry({ seq: 3, at: '2026-12-10T12:00:02Z', tool: 'get_issue' }),
];

const AGENTS = {
  as_of: '2026-12-10T12:00:00Z',
  kill_switch: null,
  agents: [],
  swarm: { smes: 0, subagents: 0, queued: 0, running: 0, finished: 0, failed: 0, total: 0 },
};

const ROUTES: JsonRoutes = {
  '/agents': AGENTS,
  '/audit': { entries: ENTRIES, next_before: 3 },
  '/audit/latest': { entries: [ENTRIES[0]] },
};

/**
 * Reads the entry buttons in the activity table, in order.
 *
 * @returns Each button's accessible name.
 */
function openers(): (string | null)[] {
  const table = screen.getByRole('table', { name: 'Activity' });
  const buttons = [...table.querySelectorAll('button[data-entry]')];
  return buttons.map((button) => button.getAttribute('aria-label'));
}

describe('AuditPage', () => {
  it('lists the recorded actions newest first and asks the server for the filters', async () => {
    const { calls } = renderWithApp('/activity?agent=project-CAR', { routes: ROUTES });

    expect(await screen.findByRole('heading', { level: 2, name: 'Activity' })).toBeTruthy();
    await screen.findByRole('table', { name: 'Activity' });
    expect(openers()).toEqual([
      'Open entry 5, comment',
      'Open entry 4, set_issue_status',
      'Open entry 3, get_issue',
    ]);
    expect(calls.find((url) => url.includes('/audit?'))).toContain('agent=project-CAR');
    expect(screen.getByRole('button', { name: 'Remove Agent project-CAR' })).toBeTruthy();
  });

  it('filters to one turn from a row', async () => {
    const { router } = renderWithApp('/activity', { routes: ROUTES });

    fireEvent.click(await screen.findByRole('button', { name: 'Only turn bbbbbbbbbbbb' }));

    await waitFor(() => {
      expect(router.state.location.search).toBe('?turn=bbbbbbbbbbbb');
    });
    const turn = screen.getByRole('textbox', { name: 'Turn' });
    expect(turn).toHaveProperty('value', 'bbbbbbbbbbbb');
  });

  it('keeps only the outcome in the query string', async () => {
    renderWithApp('/activity?outcome=denied', { routes: ROUTES });

    await screen.findByRole('table', { name: 'Activity' });
    expect(screen.getAllByRole('button', { name: /^Open entry/ })).toHaveLength(1);
    expect(screen.getByRole('button', { name: 'Open entry 5, comment' })).toBeTruthy();
  });

  it('opens an entry with its detail and cause chain', async () => {
    const { router } = renderWithApp('/activity', { routes: ROUTES });

    fireEvent.click(await screen.findByRole('button', { name: 'Open entry 5, comment' }));

    const drawer = await screen.findByRole('dialog', { name: 'Entry 5' });
    expect(router.state.location.search).toBe('?entry=5');
    expect(within(drawer).getByText('observe only')).toBeTruthy();
    const chain = within(drawer).getByRole('list', { name: 'Cause chain' });
    expect(within(chain).getByText('e2')).toBeTruthy();
    expect(within(drawer).getByRole('link', { name: 'Open turn in chat' })).toBeTruthy();
  });

  it('offers older entries and newer ones as they arrive', async () => {
    renderWithApp('/activity', {
      routes: { ...ROUTES, '/audit/latest': { entries: [entry({ seq: 9 })] } },
    });

    expect(await screen.findByRole('button', { name: 'Load older' })).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Show new entries' })).toBeTruthy();
  });

  it('says when nothing is recorded yet', async () => {
    renderWithApp('/activity', {
      routes: { ...ROUTES, '/audit': { entries: [], next_before: null } },
    });

    expect(await screen.findByText('No activity yet')).toBeTruthy();
  });

  it('offers a retry when the activity cannot be read', async () => {
    renderWithApp('/activity', { routes: { '/agents': AGENTS } });

    expect(await screen.findByRole('button', { name: 'Retry' })).toBeTruthy();
  });
});

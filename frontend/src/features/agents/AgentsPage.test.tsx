import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { renderWithApp } from '../../test/renderWithApp';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { entry } from '../audit/fixtures';
import { AS_OF, agent, spend, subagent, swarmOf } from './fixtures';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
});

const LISTED = [
  agent(),
  agent({
    agent_id: 'project-CAR',
    name: 'CarModPicker',
    status: 'paused',
    paused_by: 'operator',
    pending_events: 0,
    last_wake: null,
    spent_today_usd: 0,
  }),
];

const AGENTS = { as_of: AS_OF, kill_switch: null, agents: LISTED, swarm: swarmOf(LISTED) };

const ROUTES = {
  '/agents': AGENTS,
  '/spend': spend(),
  '/audit/latest': { entries: [entry({ seq: 7, tool: 'open_pull_request' })] },
};

/**
 * Finds the table row that links to an agent.
 *
 * @param name - The agent's display name.
 * @returns The row.
 */
async function rowOf(name: string): Promise<HTMLElement> {
  const link = await screen.findByRole('link', { name });
  const row = link.closest('tr');
  if (row === null) {
    throw new Error(`no row for ${name}`);
  }
  return row;
}

describe('AgentsPage', () => {
  it('lists each agent in the table view with its state, queue and spend', async () => {
    renderWithApp('/agents?view=table', { routes: ROUTES });

    expect(await screen.findByRole('heading', { level: 2, name: 'Agents' })).toBeTruthy();
    const row = await rowOf('Omnissiah');
    expect(within(row).getByText('project-OMNI')).toBeTruthy();
    expect(within(row).getByText('Dormant')).toBeTruthy();
    expect(within(row).getByText('2')).toBeTruthy();
    expect(within(row).getByText('$1.50')).toBeTruthy();
    expect(await within(row).findByText('open_pull_request')).toBeTruthy();

    const paused = await rowOf('CarModPicker');
    expect(within(paused).getByText('By operator')).toBeTruthy();
    expect(within(paused).getByText('Never')).toBeTruthy();
  });

  it('counts the whole swarm, subagents included, in the header and the table', async () => {
    const spawning = [
      agent({
        subagents: [
          subagent(),
          subagent({ name: 'queued-one', status: 'queued', state: 'queued', branch: null }),
          subagent({ name: 'docs', status: 'done', state: 'finished' }),
          subagent({ name: 'broken', status: 'failed', state: 'failed', error: 'boom' }),
        ],
      }),
      agent({ agent_id: 'project-OLD', name: 'Old', status: 'retired' }),
    ];
    renderWithApp('/agents?view=table', {
      routes: {
        ...ROUTES,
        '/agents': {
          as_of: AS_OF,
          kill_switch: null,
          agents: spawning,
          swarm: swarmOf(spawning),
        },
      },
    });

    const summary = await screen.findByLabelText('Swarm');
    expect(summary.textContent).toContain('Swarm5');
    expect(summary.textContent).toContain('SMEs1');
    expect(summary.textContent).toContain('Subagents4');
    expect(summary.textContent).toContain('Queued1');
    expect(summary.textContent).toContain('Running1');
    expect(summary.textContent).toContain('Finished1');
    expect(summary.textContent).toContain('Failed1');

    const row = await rowOf('Omnissiah');
    expect(within(row).getByText('4')).toBeTruthy();
    expect(within(row).getByText('1 running, 1 queued')).toBeTruthy();
  });

  it('lists the agents flat in the tree view when the hierarchy is missing', async () => {
    renderWithApp('/agents', { routes: ROUTES });

    expect(await screen.findByRole('treeitem', { name: 'Omnissiah' })).toBeTruthy();
    expect(screen.getByRole('treeitem', { name: 'CarModPicker' })).toBeTruthy();
    expect(await screen.findByText(/listed flat/)).toBeTruthy();
  });

  it('filters by the search in the query string', async () => {
    const { router } = renderWithApp('/agents?view=table&q=car', { routes: ROUTES });

    expect(await rowOf('CarModPicker')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Omnissiah' })).toBeNull();

    fireEvent.change(screen.getByRole('searchbox', { name: 'Search agents' }), {
      target: { value: 'nothing' },
    });
    expect(await screen.findByText('No matching agents')).toBeTruthy();
    expect(router.state.location.search).toBe('?view=table&q=nothing');

    const [clear] = screen.getAllByRole('button', { name: 'Clear filters' });
    if (clear === undefined) {
      throw new Error('no clear button');
    }
    fireEvent.click(clear);
    await waitFor(() => {
      expect(router.state.location.search).toBe('?view=table');
    });
  });

  it('sends an older agent anchor to the agent page', async () => {
    const { router } = renderWithApp('/agents#agent-project-OMNI', { routes: ROUTES });

    await waitFor(() => {
      expect(router.state.location.pathname).toBe('/agents/project-OMNI');
    });
  });

  it('says when there are no agents yet', async () => {
    renderWithApp('/agents', {
      routes: {
        ...ROUTES,
        '/agents': { as_of: AS_OF, kill_switch: null, agents: [], swarm: swarmOf([]) },
      },
    });

    expect(await screen.findByText('No agents yet')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'View scopes' })).toBeTruthy();
  });

  it('offers a retry when the agents cannot be read', async () => {
    renderWithApp('/agents', { routes: {} });

    expect(await screen.findByRole('button', { name: 'Retry' })).toBeTruthy();
  });
});

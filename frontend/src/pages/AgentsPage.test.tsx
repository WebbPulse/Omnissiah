import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import AgentsPage from './AgentsPage';
import { AgentsScreen } from './agents/AgentsScreen';
import { AS_OF, agent, fakeApi } from './agents/fixtures';
import { entry } from './audit/fixtures';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/**
 * Finds the table row naming an agent.
 *
 * @param name - The agent's display name.
 * @returns The row.
 */
function rowOf(name: string): HTMLElement {
  const row = screen.getByRole('rowheader', { name: new RegExp(name) }).closest('tr');
  if (row === null) {
    throw new Error(`no row for ${name}`);
  }
  return row;
}

describe('AgentsPage', () => {
  it('reads the agents from the configured API', async () => {
    const fetch = vi.fn((input: string) =>
      Promise.resolve(
        new Response(
          JSON.stringify(
            input.endsWith('/agents')
              ? { as_of: AS_OF, kill_switch: null, agents: [] }
              : {
                  day: '2026-12-10',
                  resets_at: '2026-12-11T00:00:00Z',
                  spent_usd: 0,
                  reserved_usd: 0,
                  cap: { daily_budget_usd: null, source: 'unset' },
                  remaining_usd: null,
                  agents: [],
                },
          ),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        ),
      ),
    );
    vi.stubGlobal('fetch', fetch);

    render(<AgentsPage />);

    expect(screen.getByRole('heading', { name: 'Agents' })).toBeTruthy();
    expect(await screen.findByText(/No SMEs yet/)).toBeTruthy();
    expect(fetch.mock.calls.map(([input]) => input)).toEqual([
      '/api/agents',
      '/api/spend',
      '/api/audit/latest',
    ]);
  });
});

describe('AgentsScreen', () => {
  it('lists each agent with its status, queue, last wake and spend', async () => {
    render(<AgentsScreen api={fakeApi()} />);
    await screen.findByRole('table');

    const row = rowOf('Omnissiah');
    expect(await within(row).findByText('Dormant')).toBeTruthy();
    expect(within(row).getByText('project-OMNI')).toBeTruthy();
    expect(within(row).getByText('2')).toBeTruthy();
    expect(within(row).getByText('3 minutes ago')).toBeTruthy();
    expect(within(row).getByText('$1.50')).toBeTruthy();
  });

  it('shows each agent’s last action and links to its action log', async () => {
    const api = fakeApi([agent(), agent({ agent_id: 'project-CAR', name: 'CarModPicker' })]);
    api.latest = [
      entry({ tool: 'set_issue_status', outcome: 'shadowed', at: '2026-12-10T11:58:00Z' }),
    ];
    render(<AgentsScreen api={api} />);
    await screen.findByRole('table');

    const omni = rowOf('Omnissiah');
    expect(omni.id).toBe('agent-project-OMNI');
    expect(await within(omni).findByText('set_issue_status')).toBeTruthy();
    expect(within(omni).getByText(/shadowed/)).toBeTruthy();
    expect(within(omni).getByText('2 minutes ago')).toBeTruthy();
    expect(
      within(omni).getByRole('link', { name: 'Action log of Omnissiah' }).getAttribute('href'),
    ).toBe('/audit?agent=project-OMNI');
    expect(
      within(rowOf('CarModPicker'))
        .getByRole('link', { name: 'Action log of CarModPicker' })
        .getAttribute('href'),
    ).toBe('/audit?agent=project-CAR');
  });

  it('still lists the agents when the last actions cannot be read', async () => {
    const api = fakeApi();
    api.latestActions = () => Promise.reject(new Error('no audit store'));
    render(<AgentsScreen api={api} />);

    expect(await screen.findByRole('table')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows today’s spend against the global cap', async () => {
    render(<AgentsScreen api={fakeApi()} />);

    const header = await screen.findByRole('region', { name: /Spend today/ });
    expect(within(header).getByText('$2.00')).toBeTruthy();
    expect(within(header).getByText('$0.75')).toBeTruthy();
    expect(within(header).getByText('$10.00')).toBeTruthy();
    expect(within(header).getByText('$7.25')).toBeTruthy();
  });

  it('shows a lease holder and who paused an agent', async () => {
    const api = fakeApi([
      agent({
        lease_holder: 'worker-1',
        lease_expires_at: '2026-12-10T12:05:00Z',
        status: 'running',
      }),
      agent({
        agent_id: 'adhoc-summons',
        name: 'Ad-hoc summons',
        status: 'paused',
        paused_by: 'operator',
      }),
    ]);
    render(<AgentsScreen api={api} />);
    await screen.findByRole('table');

    expect(within(rowOf('Omnissiah')).getByText(/worker-1/)).toBeTruthy();
    expect(within(rowOf('Omnissiah')).getByText('in 5 minutes')).toBeTruthy();
    expect(within(rowOf('Ad-hoc summons')).getByText('by operator')).toBeTruthy();
    expect(
      within(rowOf('Ad-hoc summons')).getByRole('button', { name: 'Resume Ad-hoc summons' }),
    ).toBeTruthy();
  });

  it('pauses and resumes an agent, then shows the new status', async () => {
    const api = fakeApi();
    render(<AgentsScreen api={api} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Pause Omnissiah' }));
    expect(await screen.findByText('Paused project-OMNI.')).toBeTruthy();
    expect(within(rowOf('Omnissiah')).getByText('Paused')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Resume Omnissiah' }));
    expect(await screen.findByText('Resumed project-OMNI.')).toBeTruthy();
    expect(api.actions).toEqual([
      { agentId: 'project-OMNI', action: 'pause' },
      { agentId: 'project-OMNI', action: 'resume' },
    ]);
  });

  it('wakes an agent and shows its queue grow', async () => {
    const api = fakeApi();
    render(<AgentsScreen api={api} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Wake Omnissiah' }));

    expect(await screen.findByText('Queued a wake for project-OMNI.')).toBeTruthy();
    expect(within(rowOf('Omnissiah')).getByText('3')).toBeTruthy();
  });

  it('reports a refused action', async () => {
    const api = fakeApi();
    api.failActions = 'project-OMNI is retired';
    render(<AgentsScreen api={api} />);

    fireEvent.click(await screen.findByRole('button', { name: 'Wake Omnissiah' }));

    expect((await screen.findByRole('alert')).textContent).toBe('project-OMNI is retired');
  });

  it('disables the actions of a retired agent', async () => {
    render(<AgentsScreen api={fakeApi([agent({ status: 'retired' })])} />);

    const wake = await screen.findByRole('button', { name: 'Wake Omnissiah' });
    expect(wake).toHaveProperty('disabled', true);
    expect(screen.getByRole('button', { name: 'Pause Omnissiah' })).toHaveProperty(
      'disabled',
      true,
    );
  });

  it('shows a read failure', async () => {
    const api = fakeApi();
    api.failReads = 'the config or manifest is invalid';
    render(<AgentsScreen api={api} />);

    expect((await screen.findByRole('alert')).textContent).toContain(
      'the config or manifest is invalid',
    );
  });

  it('warns while the kill switch is engaged', async () => {
    const api = fakeApi();
    api.list = { ...api.list, kill_switch: { engaged_at: AS_OF, reason: 'runaway spend' } };
    render(<AgentsScreen api={api} />);

    expect((await screen.findByRole('alert')).textContent).toContain('runaway spend');
  });

  it('polls on its interval and stops when unmounted', async () => {
    vi.useFakeTimers();
    const api = fakeApi();
    const { unmount } = render(<AgentsScreen api={api} intervalMs={5000} />);
    await act(async () => {
      await Promise.resolve();
    });
    expect(api.reads).toBe(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(api.reads).toBe(2);

    unmount();
    await vi.advanceTimersByTimeAsync(10000);
    expect(api.reads).toBe(2);
  });

  it('shows a loading line before the first read', () => {
    const api = fakeApi();
    api.listAgents = () => new Promise(() => undefined);
    render(<AgentsScreen api={api} />);

    expect(screen.getByRole('status').textContent).toBe('Loading agents…');
  });
});

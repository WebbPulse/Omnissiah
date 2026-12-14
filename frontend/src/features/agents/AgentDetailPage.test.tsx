import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';

import { createApis, defaultAppConfig } from '../../data/apis';
import { ApiProvider } from '../../data/ApiProvider';
import { jsonFetch, type JsonRoutes } from '../../test/renderWithApp';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { ToastProvider } from '../../vendor/webbpulse-ui/src';
import { entry } from '../audit/fixtures';
import AgentDetailPage from './AgentDetailPage';
import { AS_OF, agent, spend, subagent, swarmOf } from './fixtures';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
});

const LISTED = [
  agent({
    lease_holder: 'host-1',
    lease_expires_at: '2099-01-01T00:00:00Z',
    last_capped: '2026-12-09T12:00:00Z',
    overridden: true,
  }),
];

const ROUTES: JsonRoutes = {
  '/agents': { as_of: AS_OF, kill_switch: null, agents: LISTED, swarm: swarmOf(LISTED) },
  '/spend': spend(),
  '/audit': {
    entries: [entry({ seq: 2, tool: 'comment_on_issue' }), entry({ seq: 1 })],
    next_before: null,
  },
  '/audit/latest': { entries: [] },
};

/** What {@link renderDetail} returns. */
interface RenderedDetail {
  /** The memory router. */
  router: ReturnType<typeof createMemoryRouter>;
  /** The URLs the page requested. */
  calls: string[];
}

/**
 * Renders the agent page at a path over a fake API.
 *
 * @param path - The starting path.
 * @param routes - The API's answers.
 * @returns The router and the request log.
 */
function renderDetail(path: string, routes: JsonRoutes = ROUTES): RenderedDetail {
  const { fetch, calls } = jsonFetch(routes);
  const config = defaultAppConfig();
  const pages = [{ path: '/agents/:agentId', Component: AgentDetailPage }];
  const router = createMemoryRouter(pages, { initialEntries: [path] });
  render(
    <ApiProvider apis={createApis(config.apiBaseUrl, fetch)} config={config}>
      <ToastProvider>
        <RouterProvider router={router} />
      </ToastProvider>
    </ApiProvider>,
  );
  return { router, calls };
}

describe('AgentDetailPage', () => {
  it('shows the agent state, queue, lease, spend and scopes', async () => {
    renderDetail('/agents/project-OMNI');

    expect(await screen.findByRole('heading', { level: 2, name: 'Omnissiah' })).toBeTruthy();
    const queue = screen.getByRole('region', { name: 'Queue' });
    expect(within(queue).getByText('2')).toBeTruthy();
    const lease = screen.getByRole('region', { name: 'Lease' });
    expect(within(lease).getByText('host-1')).toBeTruthy();
    const scopes = screen.getByRole('region', { name: 'Scopes' });
    expect(within(scopes).getByRole('link', { name: 'omnissiah' })).toBeTruthy();
    expect(screen.getByText('Overridden')).toBeTruthy();
    const money = await screen.findByRole('region', { name: 'Spend today' });
    expect(await within(money).findByText('$10.00')).toBeTruthy();
  });

  it('says when the agent has spawned no subagent', async () => {
    renderDetail('/agents/project-OMNI');

    const panel = await screen.findByRole('region', { name: 'Subagents' });
    expect(within(panel).getByText('This agent has spawned no subagent.')).toBeTruthy();
    expect(screen.getByText('0 subagents')).toBeTruthy();
  });

  it('lists the subagents it spawned with their state, work, PR and threads', async () => {
    const spawning = [
      agent({
        subagents: [
          subagent(),
          subagent({
            name: 'docs',
            status: 'done',
            state: 'finished',
            issue: null,
            branch: 'omni-8-docs',
            pull_request: 12,
            pull_request_url: 'https://github.com/WebbPulse/Omnissiah/pull/12',
            delegations: ['d-1'],
            chats: [{ thread_id: 't-1', turn_id: 'turn-1', delegation_id: 'd-1' }],
          }),
          subagent({
            name: 'asked',
            status: 'failed',
            state: 'failed',
            error: 'tests failed',
            chats: [{ thread_id: 't-2', turn_id: 'turn-2', delegation_id: null }],
          }),
        ],
      }),
    ];
    renderDetail('/agents/project-OMNI', {
      ...ROUTES,
      '/agents': { as_of: AS_OF, kill_switch: null, agents: spawning, swarm: swarmOf(spawning) },
    });

    const panel = await screen.findByRole('region', { name: 'Subagents' });
    expect(screen.getByText('3 subagents')).toBeTruthy();
    expect(within(panel).getByText('3 (0 queued, 1 running, 1 finished, 1 failed)')).toBeTruthy();

    const running = within(panel).getByRole('listitem', { name: 'fix-login' });
    expect(within(running).getByText('Running')).toBeTruthy();
    expect(within(running).getByText('OMNI-7')).toBeTruthy();
    expect(within(running).getByText('omni-7-fix-login')).toBeTruthy();
    expect(within(running).getByRole('link', { name: 'Omnissiah' }).getAttribute('href')).toBe(
      '/agents/project-OMNI',
    );

    const docs = within(panel).getByRole('listitem', { name: 'docs' });
    expect(within(docs).getByText('Finished')).toBeTruthy();
    expect(within(docs).getByText('omni-8-docs')).toBeTruthy();
    expect(within(docs).getByRole('link', { name: 'PR #12' }).getAttribute('href')).toBe(
      'https://github.com/WebbPulse/Omnissiah/pull/12',
    );
    expect(within(docs).getByRole('link', { name: 'Delegation' }).getAttribute('href')).toBe(
      '/chat/t-1?turn=turn-1&inspect=1',
    );

    const asked = within(panel).getByRole('listitem', { name: 'asked' });
    expect(within(asked).getByText('Failed')).toBeTruthy();
    expect(within(asked).getByText('tests failed')).toBeTruthy();
    expect(within(asked).getByRole('link', { name: 'Chat' }).getAttribute('href')).toBe(
      '/chat/t-2?turn=turn-2',
    );
  });

  it('highlights the subagent the link points at', async () => {
    const spawning = [agent({ subagents: [subagent(), subagent({ name: 'docs' })] })];
    renderDetail('/agents/project-OMNI#subagent-WebbPulse%2FOmnissiah%2Ffix-login', {
      ...ROUTES,
      '/agents': { as_of: AS_OF, kill_switch: null, agents: spawning, swarm: swarmOf(spawning) },
    });

    const panel = await screen.findByRole('region', { name: 'Subagents' });
    const target = within(panel).getByRole('listitem', { name: 'fix-login' });
    expect(target.getAttribute('aria-current')).toBe('true');
    expect(target.id).toBe('subagent-WebbPulse%2FOmnissiah%2Ffix-login');
    const other = within(panel).getByRole('listitem', { name: 'docs' });
    expect(other.getAttribute('aria-current')).toBeNull();
  });

  it('pauses the agent and confirms it', async () => {
    const { calls } = renderDetail('/agents/project-OMNI', {
      ...ROUTES,
      '/agents/project-OMNI/pause': { paused: true, changed: ['omnissiah'] },
    });

    fireEvent.click(await screen.findByRole('button', { name: 'Pause' }));

    expect(await screen.findByText('Paused Omnissiah.')).toBeTruthy();
    expect(calls.some((url) => url.endsWith('/agents/project-OMNI/pause'))).toBe(true);
  });

  it('rolls a refused pause back and says why', async () => {
    renderDetail('/agents/project-OMNI');

    fireEvent.click(await screen.findByRole('button', { name: 'Pause' }));

    expect(await screen.findByText(/404/)).toBeTruthy();
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Pause' })).toBeTruthy();
    });
  });

  it('shows the agent activity on its tab', async () => {
    const { router, calls } = renderDetail('/agents/project-OMNI?tab=activity');

    expect(await screen.findByRole('button', { name: /Open entry 2/ })).toBeTruthy();
    const read = calls.find((url) => url.includes('/audit?'));
    expect(read).toContain('agent=project-OMNI');

    fireEvent.mouseDown(screen.getByRole('tab', { name: 'Overview' }));
    await waitFor(() => {
      expect(router.state.location.search).toBe('');
    });
  });

  it('says when no agent has the ID', async () => {
    renderDetail('/agents/project-NONE');

    expect(await screen.findByText('Agent not found')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'View every agent' })).toBeTruthy();
  });

  it('offers a retry when the agents cannot be read', async () => {
    renderDetail('/agents/project-OMNI', {});

    expect(await screen.findByRole('button', { name: 'Retry' })).toBeTruthy();
  });
});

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
import { AS_OF, agent, spend } from './fixtures';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
});

const ROUTES: JsonRoutes = {
  '/agents': {
    as_of: AS_OF,
    kill_switch: null,
    agents: [
      agent({
        lease_holder: 'host-1',
        lease_expires_at: '2099-01-01T00:00:00Z',
        last_capped: '2026-12-09T12:00:00Z',
        overridden: true,
      }),
    ],
  },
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

import { cleanup, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { renderWithApp } from '../test/renderWithApp';
import { auditRedirect, rootRedirect } from './router';

afterEach(() => {
  cleanup();
});

const AGENTS = {
  as_of: '2026-12-10T12:00:00Z',
  kill_switch: null,
  agents: [],
  swarm: { smes: 0, subagents: 0, queued: 0, running: 0, finished: 0, failed: 0, total: 0 },
};

describe('redirects', () => {
  it('sends the root to chat', () => {
    const response = rootRedirect({ request: new Request('http://localhost/') });
    expect(response.headers.get('Location')).toBe('/chat');
  });

  it('keeps a thread from an older link', () => {
    const response = rootRedirect({ request: new Request('http://localhost/?thread=t-9') });
    expect(response.headers.get('Location')).toBe('/chat/t-9');
  });

  it('sends the audit page to activity with its filters', () => {
    const response = auditRedirect({
      request: new Request('http://localhost/audit?agent=project-OMNI&turn=abc'),
    });
    expect(response.headers.get('Location')).toBe('/activity?agent=project-OMNI&turn=abc');
  });
});

describe('the routed app', () => {
  it('opens the audit view at activity inside the shell', async () => {
    const { router } = renderWithApp('/audit?agent=project-CAR', {
      routes: { '/audit': { entries: [], next_before: null }, '/agents': AGENTS },
    });

    expect(await screen.findByRole('heading', { level: 2, name: 'Activity' })).toBeTruthy();
    expect(router.state.location.pathname).toBe('/activity');
    expect(router.state.location.search).toBe('?agent=project-CAR');

    const navigation = screen.getAllByRole('navigation');
    expect(navigation).toHaveLength(1);
    const primary = navigation[0];
    if (primary === undefined) {
      throw new Error('no navigation');
    }
    const activity = within(primary).getByRole('link', { name: 'Activity' });
    expect(activity.getAttribute('aria-current')).toBe('page');
  });

  it('shows a not-found page for an unknown address', async () => {
    renderWithApp('/nowhere', { routes: { '/agents': AGENTS } });
    expect(await screen.findByText('Page not found')).toBeTruthy();
  });

  it('names the section in the breadcrumb trail', async () => {
    renderWithApp('/settings', { routes: { '/agents': AGENTS } });
    const trail = await screen.findByRole('list', { name: 'Breadcrumb' });
    await waitFor(() => {
      expect(within(trail).getByText('Settings')).toBeTruthy();
    });
  });
});

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { App } from './App';
import { loadOmnissiahConfig } from './config';

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(() =>
      Promise.resolve(
        new Response('[]', { status: 200, headers: { 'content-type': 'application/json' } }),
      ),
    ),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('App', () => {
  it('renders the shell with the local navigation and lands on the chat', async () => {
    const { container } = render(
      <App config={loadOmnissiahConfig({ MODE: 'test' })} pathname="/" />,
    );

    const nav = screen.getByRole('navigation', { name: 'Primary' });
    expect(nav.textContent).toBe('ChatScopesBudgetsAgentsAuditConstraints');
    expect(screen.getByRole('link', { name: 'Chat' }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('link', { name: 'Scopes' }).getAttribute('href')).toBe('/scopes');
    expect(await screen.findByRole('heading', { name: 'Chat' })).toBeTruthy();
    expect(container.querySelector('.shell')?.classList.contains('shell--fill')).toBe(true);
    expect(screen.getByRole('button', { name: /Switch to (light|dark) theme/ })).toBeTruthy();
  });

  it.each([
    ['/scopes', 'Scopes'],
    ['/budgets/', 'Budgets'],
    ['/agents', 'Agents'],
    ['/audit', 'Audit'],
    ['/constraints', 'Constraints'],
  ])('routes %s to the %s page and marks it current', async (pathname, label) => {
    render(<App config={loadOmnissiahConfig({ MODE: 'test' })} pathname={pathname} />);

    expect(await screen.findByRole('heading', { name: label })).toBeTruthy();
    expect(screen.getByRole('link', { name: label }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('link', { name: 'Chat' }).getAttribute('aria-current')).toBeNull();
  });

  it('shows the chat for a path no section owns', async () => {
    render(<App config={loadOmnissiahConfig({ MODE: 'test' })} pathname="/nowhere" />);

    expect(await screen.findByRole('heading', { name: 'Chat' })).toBeTruthy();
  });
});

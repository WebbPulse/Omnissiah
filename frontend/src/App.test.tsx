import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { App } from './App';
import { loadOmnissiahConfig } from './config';

afterEach(() => {
  cleanup();
});

describe('App', () => {
  it('renders the shell with the local navigation and the home page', async () => {
    render(<App config={loadOmnissiahConfig({ MODE: 'test' })} pathname="/" />);

    const nav = screen.getByRole('navigation', { name: 'Primary' });
    expect(nav.textContent).toBe('HomeScopesBudgetsAgentsAuditConstraints');
    expect(screen.getByRole('link', { name: 'Home' }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByRole('link', { name: 'Scopes' }).getAttribute('href')).toBe('/scopes');
    expect(await screen.findByRole('heading', { name: 'Home' })).toBeTruthy();
    expect(screen.getByText('local').tagName).toBe('STRONG');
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
    expect(screen.getByRole('link', { name: 'Home' }).getAttribute('aria-current')).toBeNull();
  });

  it('shows the home page for a path no section owns', async () => {
    render(<App config={loadOmnissiahConfig({ MODE: 'test' })} pathname="/nowhere" />);

    expect(await screen.findByRole('heading', { name: 'Home' })).toBeTruthy();
  });
});

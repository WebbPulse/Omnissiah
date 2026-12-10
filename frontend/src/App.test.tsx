import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { App } from './App';
import { loadOmnissiahConfig } from './config';

afterEach(() => {
  cleanup();
});

describe('App', () => {
  it('renders the shell with the local navigation and the home page', async () => {
    render(<App config={loadOmnissiahConfig({ MODE: 'test' })} />);

    const nav = screen.getByRole('navigation', { name: 'Primary' });
    expect(nav.textContent).toBe('HomeScopesBudgetsAgents');
    expect(screen.getByRole('link', { name: 'Home' }).getAttribute('aria-current')).toBe('page');
    expect(screen.getByText('Scopes').getAttribute('aria-disabled')).toBe('true');
    expect(await screen.findByRole('heading', { name: 'Home' })).toBeTruthy();
    expect(screen.getByText('local').tagName).toBe('STRONG');
  });
});

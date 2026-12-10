import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import AgentsPage from './AgentsPage';

afterEach(() => {
  cleanup();
});

describe('AgentsPage', () => {
  it('renders the agents section heading', () => {
    render(<AgentsPage />);

    expect(screen.getByRole('heading', { name: 'Agents' })).toBeTruthy();
  });
});

import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import ScopesPage from './ScopesPage';

afterEach(() => {
  cleanup();
});

describe('ScopesPage', () => {
  it('renders the scopes section heading', () => {
    render(<ScopesPage />);

    expect(screen.getByRole('heading', { name: 'Scopes' })).toBeTruthy();
  });
});

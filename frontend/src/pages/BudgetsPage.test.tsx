import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import BudgetsPage from './BudgetsPage';

afterEach(() => {
  cleanup();
});

describe('BudgetsPage', () => {
  it('renders the budgets section heading', () => {
    render(<BudgetsPage />);

    expect(screen.getByRole('heading', { name: 'Budgets' })).toBeTruthy();
  });
});

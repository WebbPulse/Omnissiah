import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
  type BoundFunctions,
  type queries,
} from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import BudgetsPage from './BudgetsPage';
import {
  BudgetRequestError,
  type BudgetsApi,
  type BudgetsView,
  type ScopeBudget,
} from '../../api/budgets';

afterEach(() => {
  cleanup();
});

/**
 * Builds one scope's budget with sensible defaults.
 *
 * @param overrides - The fields to change.
 * @returns The scope's budget.
 */
function scope(overrides: Partial<ScopeBudget> & Pick<ScopeBudget, 'scope_id'>): ScopeBudget {
  return {
    enabled: true,
    daily_budget_usd: null,
    spent_usd: 0,
    committed_usd: 0,
    remaining_usd: null,
    at_cap: false,
    ...overrides,
  };
}

/**
 * Builds today's budgets with sensible defaults.
 *
 * @param overrides - The fields to change.
 * @returns The budgets.
 */
function view(overrides: Partial<BudgetsView> = {}): BudgetsView {
  return {
    day: '2026-12-10',
    resets_at: '2026-12-11T00:00:00Z',
    ceiling: { daily_budget_usd: 4, source: 'file' },
    spent_usd: 1.25,
    committed_usd: 1.5,
    remaining_usd: 2.5,
    at_cap: false,
    strict_scope_budgets: false,
    scopes: [scope({ scope_id: 'omnissiah' }), scope({ scope_id: 'site' })],
    warnings: [],
    ...overrides,
  };
}

/** A fake API that keeps the budgets in memory and can refuse the next write. */
class FakeBudgetsApi implements BudgetsApi {
  budgets: BudgetsView;
  refuseNext: string | null = null;
  readonly writes: string[] = [];

  /**
   * Builds the fake.
   *
   * @param budgets - The stored budgets.
   */
  constructor(budgets: BudgetsView) {
    this.budgets = budgets;
  }

  getBudgets = (): Promise<BudgetsView> => Promise.resolve(this.budgets);

  setScopeBudget = (scopeId: string, usd: number | null): Promise<void> =>
    this.write(`scope ${scopeId} ${String(usd)}`, (budgets) => ({
      ...budgets,
      scopes: budgets.scopes.map((entry) =>
        entry.scope_id === scopeId
          ? {
              ...entry,
              daily_budget_usd: usd,
              remaining_usd: usd === null ? null : Math.max(usd - entry.committed_usd, 0),
            }
          : entry,
      ),
    }));

  setGlobalCap = (usd: number | null): Promise<void> =>
    this.write(`cap ${String(usd)}`, (budgets) => ({
      ...budgets,
      ceiling: { daily_budget_usd: usd, source: usd === null ? 'unset' : 'file' },
      remaining_usd: usd === null ? null : Math.max(usd - budgets.committed_usd, 0),
    }));

  /**
   * Records a write and applies it, or refuses it when asked to.
   *
   * @param label - What the write was.
   * @param apply - How it changes the stored budgets.
   * @returns A promise that settles once the write is applied or refused.
   */
  private write(label: string, apply: (budgets: BudgetsView) => BudgetsView): Promise<void> {
    this.writes.push(label);
    if (this.refuseNext !== null) {
      const detail = this.refuseNext;
      this.refuseNext = null;
      return Promise.reject(new BudgetRequestError(detail, 422, []));
    }
    this.budgets = apply(this.budgets);
    return Promise.resolve();
  }
}

/**
 * Renders the page over a fake API and waits for the budgets to load.
 *
 * @param api - The fake API.
 * @returns The scope budgets table.
 */
async function renderPage(api: FakeBudgetsApi): Promise<HTMLElement> {
  render(<BudgetsPage mode="local" api={api} />);
  return screen.findByRole('table', { name: 'Scope daily budgets' });
}

/**
 * Finds the row of one scope.
 *
 * @param scopeId - The scope.
 * @returns The row's queries.
 */
function rowOf(scopeId: string): BoundFunctions<typeof queries> {
  const header = screen.getByRole('rowheader', { name: new RegExp(`^${scopeId}`) });
  const element = header.closest('tr');
  if (element === null) {
    throw new Error(`no row for ${scopeId}`);
  }
  return within(element);
}

/**
 * Reads the value shown under one figure of the ceiling panel.
 *
 * @param term - The figure's label.
 * @returns The value's text.
 */
function figure(term: string): string | null {
  const label = screen.getByText(term, { selector: 'dt' });
  return label.nextElementSibling?.textContent ?? null;
}

describe('BudgetsPage', () => {
  it('shows the ceiling with spend, committed, remaining and the reset time', async () => {
    await renderPage(new FakeBudgetsApi(view()));

    expect(figure('Ceiling')).toBe('$4.00');
    expect(figure('Spent')).toBe('$1.25');
    expect(figure('Committed')).toBe('$1.50');
    expect(figure('Remaining')).toBe('$2.50');
    expect(screen.getByText('2026-12-11 00:00 UTC').getAttribute('datetime')).toBe(
      '2026-12-11T00:00:00Z',
    );
    expect(
      screen.getByRole<HTMLMeterElement>('meter', { name: 'Committed against the global ceiling' })
        .value,
    ).toBe(1.5);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows each scope budget, its spend and when it is at its cap', async () => {
    await renderPage(
      new FakeBudgetsApi(
        view({
          scopes: [
            scope({
              scope_id: 'omnissiah',
              daily_budget_usd: 3,
              spent_usd: 3,
              committed_usd: 3,
              remaining_usd: 0,
              at_cap: true,
            }),
            scope({ scope_id: 'site' }),
          ],
        }),
      ),
    );

    const core = rowOf('omnissiah');
    expect(
      core.getByRole('switch', { name: 'Daily budget for omnissiah' }).getAttribute('aria-checked'),
    ).toBe('true');
    expect(core.getAllByText('$3.00')).toHaveLength(3);
    expect(core.getByText('At its budget: paused until the reset.')).toBeTruthy();
    const site = rowOf('site');
    expect(
      site.getByRole('switch', { name: 'Daily budget for site' }).getAttribute('aria-checked'),
    ).toBe('false');
    expect(site.getByText('No budget of its own; only the global ceiling applies.')).toBeTruthy();
  });

  it('shows the at-cap alert and the over-ceiling warning', async () => {
    await renderPage(
      new FakeBudgetsApi(
        view({
          at_cap: true,
          remaining_usd: 0,
          warnings: ['scope daily budgets add up to $5.00, more than the global daily ceiling'],
        }),
      ),
    );

    expect(screen.getByRole('alert').textContent).toContain(
      'At the global ceiling: no new turns start until the budget resets at 2026-12-11 00:00 UTC',
    );
    const warnings = screen.getByRole('status', { name: 'Budget warnings' });
    expect(warnings.textContent).toContain('more than the global daily ceiling');
  });

  it('turns a scope budget on through the inline editor', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api);

    fireEvent.click(rowOf('site').getByRole('switch', { name: 'Daily budget for site' }));
    fireEvent.change(
      rowOf('site').getByRole('spinbutton', { name: 'Daily budget for site in US dollars' }),
      {
        target: { value: '2.5' },
      },
    );
    fireEvent.click(rowOf('site').getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(rowOf('site').getByRole('button', { name: 'Edit site budget' })).toBeTruthy();
    });
    expect(api.writes).toEqual(['scope site 2.5']);
    expect(rowOf('site').queryByRole('spinbutton')).toBeNull();
  });

  it('edits a scope budget and clears it to off', async () => {
    const api = new FakeBudgetsApi(
      view({ scopes: [scope({ scope_id: 'site', daily_budget_usd: 2, remaining_usd: 2 })] }),
    );
    await renderPage(api);

    fireEvent.click(rowOf('site').getByRole('button', { name: 'Edit site budget' }));
    const input = rowOf('site').getByRole<HTMLInputElement>('spinbutton');
    expect(input.value).toBe('2');
    fireEvent.change(input, { target: { value: '3' } });
    fireEvent.click(rowOf('site').getByRole('button', { name: 'Save' }));
    await waitFor(() => {
      expect(api.writes).toEqual(['scope site 3']);
    });

    fireEvent.click(rowOf('site').getByRole('switch', { name: 'Daily budget for site' }));

    await waitFor(() => {
      expect(rowOf('site').getByRole('switch').getAttribute('aria-checked')).toBe('false');
    });
    expect(api.writes).toEqual(['scope site 3', 'scope site null']);
  });

  it('refuses an amount that is not a positive number without sending it', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api);

    fireEvent.click(rowOf('site').getByRole('switch', { name: 'Daily budget for site' }));
    fireEvent.change(rowOf('site').getByRole('spinbutton'), { target: { value: '0' } });
    fireEvent.click(rowOf('site').getByRole('button', { name: 'Save' }));

    expect(rowOf('site').getByRole('alert').textContent).toBe(
      'Enter a positive amount in US dollars.',
    );
    expect(api.writes).toEqual([]);
  });

  it('shows a refused scope write and keeps the editor open', async () => {
    const api = new FakeBudgetsApi(view());
    api.refuseNext = 'the write was refused: more than the global daily ceiling';
    await renderPage(api);

    fireEvent.click(rowOf('site').getByRole('switch', { name: 'Daily budget for site' }));
    fireEvent.change(rowOf('site').getByRole('spinbutton'), { target: { value: '9' } });
    fireEvent.click(rowOf('site').getByRole('button', { name: 'Save' }));

    expect((await rowOf('site').findByRole('alert')).textContent).toBe(
      'the write was refused: more than the global daily ceiling',
    );
    expect(rowOf('site').getByRole('spinbutton')).toBeTruthy();
  });

  it('edits the global ceiling', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api);

    fireEvent.click(screen.getByRole('button', { name: 'Edit ceiling' }));
    fireEvent.change(
      screen.getByRole('spinbutton', { name: 'Global daily ceiling in US dollars' }),
      {
        target: { value: '10' },
      },
    );
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(figure('Ceiling')).toBe('$10.00');
    });
    expect(api.writes).toEqual(['cap 10']);
  });

  it('removes the global ceiling only after confirming in a dialog', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api);

    fireEvent.click(screen.getByRole('button', { name: 'Remove ceiling' }));
    const dialog = screen.getByRole('dialog', { name: 'Remove the global ceiling?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Keep it' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(api.writes).toEqual([]);

    fireEvent.click(screen.getByRole('button', { name: 'Remove ceiling' }));
    fireEvent.click(
      within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove ceiling' }),
    );

    await waitFor(() => {
      expect(figure('Ceiling')).toBe('None');
    });
    expect(api.writes).toEqual(['cap null']);
    expect(screen.getByRole('button', { name: 'Set a ceiling' })).toBeTruthy();
  });

  it('explains a ceiling set by the environment and offers no removal', async () => {
    await renderPage(
      new FakeBudgetsApi(view({ ceiling: { daily_budget_usd: 4, source: 'environment' } })),
    );

    expect(screen.getByText(/OMNISSIAH_ environment variable/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Remove ceiling' })).toBeNull();
  });

  it('reports a failed load', async () => {
    const api = new FakeBudgetsApi(view());
    api.getBudgets = () => Promise.reject(new Error('HTTP 500'));
    render(<BudgetsPage mode="local" api={api} />);

    expect((await screen.findByRole('alert')).textContent).toBe(
      'Could not load the budgets: HTTP 500',
    );
  });
});

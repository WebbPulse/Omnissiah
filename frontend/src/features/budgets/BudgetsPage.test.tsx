import {
  type BoundFunctions,
  cleanup,
  fireEvent,
  type queries,
  screen,
  waitFor,
  within,
} from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import {
  BudgetRequestError,
  type BudgetsApi,
  type BudgetsView,
  type ScopeBudget,
} from '../../api/budgets';
import { clearPolledQueryCache } from '../../vendor/webbpulse-api-client/src/react';
import { renderGovernance, type RenderGovernanceResult } from '../scopes/renderGovernance';
import { parseUsdInput } from './format';

afterEach(() => {
  cleanup();
  clearPolledQueryCache();
});

/** Today's spend per agent, as `GET /spend` answers it. */
const SPEND = {
  day: '2026-12-10',
  resets_at: '2026-12-11T00:00:00Z',
  spent_usd: 1.25,
  reserved_usd: 0.25,
  cap: { daily_budget_usd: 4, source: 'file' },
  remaining_usd: 2.5,
  agents: [{ agent_id: 'project-OMNI', spent_usd: 1.25, reserved_usd: 0.25 }],
};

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
 * Renders the page at a path over a fake API and waits for the budgets.
 *
 * @param api - The fake API.
 * @param path - The starting path.
 * @returns The render result.
 */
async function renderPage(api: FakeBudgetsApi, path = '/budgets'): Promise<RenderGovernanceResult> {
  const result = renderGovernance(path, { apis: { budgets: api }, routes: { '/spend': SPEND } });
  await screen.findByRole('table', { name: 'Scope daily budgets', hidden: true });
  return result;
}

/**
 * Finds the row of one scope.
 *
 * @param scopeId - The scope.
 * @returns The row's queries.
 */
function rowOf(scopeId: string): BoundFunctions<typeof queries> {
  const table = screen.getByRole('table', { name: 'Scope daily budgets' });
  const element = within(table).getByRole('link', { name: scopeId }).closest('tr');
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
  it('shows the day with spend, committed, remaining and the strict-mode flag', async () => {
    await renderPage(new FakeBudgetsApi(view()));

    expect(figure('Ceiling')).toBe('$4.00');
    expect(figure('Spent')).toBe('$1.25');
    expect(figure('Committed')).toBe('$1.50');
    expect(figure('Remaining')).toBe('$2.50');
    expect(screen.getByText('Lenient scope budgets')).toBeTruthy();
    expect(
      screen.getByRole('progressbar', { name: 'Committed against the global ceiling' }),
    ).toBeTruthy();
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
    expect(core.getAllByText('$3.00')).toHaveLength(3);
    expect(core.getByText('At its budget: paused until the reset.')).toBeTruthy();
    expect(core.getByRole('button', { name: 'Remove budget for omnissiah' })).toBeTruthy();
    const site = rowOf('site');
    expect(site.getByText('No budget of its own; only the global ceiling applies.')).toBeTruthy();
    expect(site.queryByRole('button', { name: 'Remove budget for site' })).toBeNull();
  });

  it('shows the at-cap alert and the strict warnings', async () => {
    await renderPage(
      new FakeBudgetsApi(
        view({
          at_cap: true,
          remaining_usd: 0,
          strict_scope_budgets: true,
          warnings: ['scope daily budgets add up to $5.00, more than the global daily ceiling'],
        }),
      ),
    );

    expect(screen.getByRole('alert').textContent).toContain(
      'At the global ceiling: no new turns start until the budget resets at 2026-12-11 00:00 UTC',
    );
    expect(screen.getByText('At the ceiling')).toBeTruthy();
    const warnings = screen.getByRole('status', { name: 'Budget warnings' });
    expect(warnings.textContent).toContain('omnissiah up refuses to start');
    expect(warnings.textContent).toContain('more than the global daily ceiling');
  });

  it('lists the spend per agent', async () => {
    await renderPage(new FakeBudgetsApi(view()));

    const table = await screen.findByRole('table', { name: 'Spend by agent' });
    const agent = within(table).getByRole('link', { name: 'project-OMNI' });
    expect(agent.getAttribute('href')).toBe('/agents/project-OMNI');
    expect(within(table).getByText('$0.25')).toBeTruthy();
  });

  it('opens the editor from the edit query and saves a scope budget', async () => {
    const api = new FakeBudgetsApi(view());
    const { router } = await renderPage(api, '/budgets?edit=site');

    const dialog = within(screen.getByRole('dialog', { name: 'Daily budget for site' }));
    fireEvent.change(
      dialog.getByRole('spinbutton', { name: 'Daily budget for site in US dollars' }),
      { target: { value: '2.5' } },
    );
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['scope site 2.5']);
    });
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(router.state.location.search).toBe('');
    expect(rowOf('site').getAllByText('$2.50').length).toBeGreaterThan(0);
  });

  it('opens the editor from the row link with the current amount', async () => {
    const api = new FakeBudgetsApi(
      view({ scopes: [scope({ scope_id: 'site', daily_budget_usd: 2, remaining_usd: 2 })] }),
    );
    const { router } = await renderPage(api);

    fireEvent.click(rowOf('site').getByRole('link', { name: 'Edit budget for site' }));

    const dialog = await screen.findByRole('dialog', { name: 'Daily budget for site' });
    expect(router.state.location.search).toBe('?edit=site');
    expect(within(dialog).getByRole<HTMLInputElement>('spinbutton').value).toBe('2');
  });

  it('refuses an amount that is not a positive number without sending it', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api, '/budgets?edit=site');

    const dialog = within(screen.getByRole('dialog', { name: 'Daily budget for site' }));
    fireEvent.change(dialog.getByRole('spinbutton'), { target: { value: '0' } });
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }));

    expect(dialog.getByRole('alert').textContent).toBe('Enter a positive amount in US dollars.');
    expect(api.writes).toEqual([]);
  });

  it('shows a refused write and keeps the editor open', async () => {
    const api = new FakeBudgetsApi(view());
    api.refuseNext = 'the write was refused: more than the global daily ceiling';
    await renderPage(api, '/budgets?edit=site');

    const dialog = within(screen.getByRole('dialog', { name: 'Daily budget for site' }));
    fireEvent.change(dialog.getByRole('spinbutton'), { target: { value: '9' } });
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }));

    expect((await dialog.findByRole('alert')).textContent).toBe(
      'the write was refused: more than the global daily ceiling',
    );
    expect(dialog.getByRole('spinbutton')).toBeTruthy();
  });

  it('edits the global ceiling', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api);

    fireEvent.click(screen.getByRole('link', { name: 'Edit ceiling' }));
    const dialog = within(await screen.findByRole('dialog', { name: 'Global daily ceiling' }));
    fireEvent.change(
      dialog.getByRole('spinbutton', { name: 'Global daily ceiling in US dollars' }),
      { target: { value: '10' } },
    );
    fireEvent.click(dialog.getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(figure('Ceiling')).toBe('$10.00');
    });
    expect(api.writes).toEqual(['cap 10']);
  });

  it('removes the global ceiling only after confirming', async () => {
    const api = new FakeBudgetsApi(view());
    await renderPage(api);

    fireEvent.click(screen.getByRole('button', { name: 'Remove ceiling' }));
    const first = screen.getByRole('dialog', { name: 'Remove the global ceiling?' });
    fireEvent.click(within(first).getByRole('button', { name: 'Keep it' }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(api.writes).toEqual([]);

    fireEvent.click(screen.getByRole('button', { name: 'Remove ceiling' }));
    const second = screen.getByRole('dialog', { name: 'Remove the global ceiling?' });
    fireEvent.click(within(second).getByRole('button', { name: 'Remove ceiling' }));

    await waitFor(() => {
      expect(figure('Ceiling')).toBe('None');
    });
    expect(api.writes).toEqual(['cap null']);
    expect(screen.getByRole('link', { name: 'Set a ceiling' })).toBeTruthy();
  });

  it('removes a scope budget after confirming', async () => {
    const api = new FakeBudgetsApi(
      view({ scopes: [scope({ scope_id: 'site', daily_budget_usd: 2, remaining_usd: 2 })] }),
    );
    await renderPage(api);

    fireEvent.click(rowOf('site').getByRole('button', { name: 'Remove budget for site' }));
    const dialog = screen.getByRole('dialog', { name: 'Remove the budget for site?' });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove budget' }));

    await waitFor(() => {
      expect(api.writes).toEqual(['scope site null']);
    });
    await waitFor(() => {
      expect(rowOf('site').getByText('No budget')).toBeTruthy();
    });
  });

  it('explains a ceiling set by the environment and offers no removal', async () => {
    await renderPage(
      new FakeBudgetsApi(view({ ceiling: { daily_budget_usd: 4, source: 'environment' } })),
    );

    expect(screen.getByText(/OMNISSIAH_ environment variable/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Remove ceiling' })).toBeNull();
  });

  it('reports a failed load with a retry', async () => {
    const api = new FakeBudgetsApi(view());
    api.getBudgets = () => Promise.reject(new Error('HTTP 500'));
    renderGovernance('/budgets', { apis: { budgets: api }, routes: { '/spend': SPEND } });

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Could not load the budgets: HTTP 500');
    expect(within(alert).getByRole('button', { name: 'Retry' })).toBeTruthy();
  });
});

describe('parseUsdInput', () => {
  it('reads a dollar amount with or without the sign', () => {
    expect(parseUsdInput(' $2.50 ')).toEqual({ ok: true, usd: 2.5 });
    expect(parseUsdInput('10')).toEqual({ ok: true, usd: 10 });
  });

  it('refuses empty, zero, negative and non-numeric amounts', () => {
    for (const text of ['', '0', '-1', 'ten']) {
      expect(parseUsdInput(text)).toEqual({
        ok: false,
        problem: 'Enter a positive amount in US dollars.',
      });
    }
  });
});

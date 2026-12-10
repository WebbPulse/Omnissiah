import { describe, expect, it } from 'vitest';

import type { FetchLike } from '../../api/client';
import { ApiContractError } from '../../api/contract';
import { BudgetRequestError, createBudgetsApi } from './api';

interface Call {
  input: string;
  init: RequestInit;
}

/**
 * A fake fetch that answers every request with one JSON body and status.
 *
 * @param body - The JSON body to answer with.
 * @param status - The HTTP status to answer with.
 * @returns The fake and the calls it received.
 */
function fakeFetch(body: unknown, status = 200): { fetch: FetchLike; calls: Call[] } {
  const calls: Call[] = [];
  const fetch: FetchLike = (input, init) => {
    calls.push({ input, init });
    return Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
  };
  return { fetch, calls };
}

const SCOPE = {
  scope_id: 'omnissiah',
  enabled: true,
  daily_budget_usd: 3,
  spent_usd: 1,
  committed_usd: 1.5,
  remaining_usd: 1.5,
  at_cap: false,
};

const BUDGETS = {
  day: '2026-12-10',
  resets_at: '2026-12-11T00:00:00Z',
  ceiling: { daily_budget_usd: null, source: 'unset' },
  spent_usd: 1,
  committed_usd: 1.5,
  remaining_usd: null,
  at_cap: false,
  strict_scope_budgets: false,
  scopes: [SCOPE],
  warnings: ['over the ceiling'],
};

describe('createBudgetsApi', () => {
  it('reads and validates the budgets', async () => {
    const { fetch, calls } = fakeFetch(BUDGETS);

    const budgets = await createBudgetsApi({ baseUrl: '/api/', fetch }).getBudgets();

    expect(calls[0]?.input).toBe('/api/budgets');
    expect(calls[0]?.init.credentials).toBe('same-origin');
    expect(budgets).toEqual(BUDGETS);
  });

  it('rejects a body that breaks the contract', async () => {
    const { fetch } = fakeFetch({ ...BUDGETS, scopes: [{ ...SCOPE, spent_usd: 'lots' }] });

    await expect(createBudgetsApi({ baseUrl: '/api', fetch }).getBudgets()).rejects.toThrow(
      ApiContractError,
    );
  });

  it('rejects an unknown ceiling source', async () => {
    const { fetch } = fakeFetch({ ...BUDGETS, ceiling: { daily_budget_usd: 1, source: 'magic' } });

    await expect(createBudgetsApi({ baseUrl: '/api', fetch }).getBudgets()).rejects.toThrow(
      'budgets.ceiling.source',
    );
  });

  it('sets and clears a scope budget', async () => {
    const { fetch, calls } = fakeFetch({ scope_id: 'a b', daily_budget_usd: 2, changed: true });
    const api = createBudgetsApi({ baseUrl: '/api', fetch });

    await api.setScopeBudget('a b', 2);
    await api.setScopeBudget('a b', null);

    expect(calls.map((call) => [call.input, call.init.method, call.init.body])).toEqual([
      ['/api/budgets/scopes/a%20b', 'PUT', '{"daily_budget_usd":2}'],
      ['/api/budgets/scopes/a%20b', 'PUT', '{"daily_budget_usd":null}'],
    ]);
  });

  it('sets the global cap', async () => {
    const { fetch, calls } = fakeFetch({ daily_budget_usd: 5, source: 'file' });

    await createBudgetsApi({ baseUrl: '/api', fetch }).setGlobalCap(5);

    expect([calls[0]?.input, calls[0]?.init.method, calls[0]?.init.body]).toEqual([
      '/api/global-cap',
      'PUT',
      '{"daily_budget_usd":5}',
    ]);
  });

  it('surfaces a refused write with the server problems', async () => {
    const { fetch } = fakeFetch(
      { detail: 'the write was refused', problems: ['more than the ceiling'] },
      422,
    );

    const write = createBudgetsApi({ baseUrl: '/api', fetch }).setScopeBudget('site', 9);

    await expect(write).rejects.toBeInstanceOf(BudgetRequestError);
    await expect(write).rejects.toThrow('the write was refused: more than the ceiling');
  });
});

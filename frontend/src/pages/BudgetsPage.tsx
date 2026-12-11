/**
 * The budgets page: the global daily ceiling and each scope's daily budget,
 * with today's spend against each and when they reset, editable through the
 * same local config service the CLI uses.
 */

import { useMemo, type ReactElement } from 'react';

import { loadOmnissiahConfig } from '../config';
import { Spinner } from '../vendor/webbpulse-ui/src';
import type { PageProps } from './PageProps';
import { createBudgetsApi, type BudgetsApi } from './budgets/api';
import { CeilingPanel } from './budgets/CeilingPanel';
import { formatUtc } from './budgets/format';
import { ScopeBudgetsTable } from './budgets/ScopeBudgetsTable';
import { CEILING_KEY, useBudgets, type WriteKey } from './budgets/useBudgets';
import './budgets/budgets.css';

/** Props for {@link BudgetsPage}. */
export interface BudgetsPageProps extends PageProps {
  /** The client to call. Defaults to one over the configured API root. */
  api?: BudgetsApi;
}

/**
 * Keeps the entries kept under scope IDs, dropping the ceiling's.
 *
 * @param entries - Entries keyed by scope ID or the ceiling key.
 * @returns The scope entries.
 */
function scopeEntries<T>(entries: ReadonlyMap<WriteKey, T>): ReadonlyMap<string, T> {
  const scoped = new Map<string, T>();
  for (const [key, value] of entries) {
    if (typeof key === 'string') {
      scoped.set(key, value);
    }
  }
  return scoped;
}

/**
 * Keeps the scope IDs in a set, dropping the ceiling key.
 *
 * @param keys - Scope IDs and perhaps the ceiling key.
 * @returns The scope IDs.
 */
function scopeKeys(keys: ReadonlySet<WriteKey>): ReadonlySet<string> {
  return new Set([...keys].filter((key): key is string => typeof key === 'string'));
}

/**
 * Renders the budgets page.
 *
 * @param props - The page's props.
 * @returns The page.
 */
export default function BudgetsPage({ api }: BudgetsPageProps): ReactElement {
  const client = useMemo(
    () => api ?? createBudgetsApi({ baseUrl: loadOmnissiahConfig(import.meta.env).apiBaseUrl }),
    [api],
  );
  const state = useBudgets(client);
  const { budgets } = state;
  return (
    <section aria-labelledby="budgets-heading">
      <h2 id="budgets-heading">Budgets</h2>
      <p>
        Set the global daily ceiling and each scope&apos;s daily budget. Changes write the same
        config <code>omnissiah budgets</code> reads; the next <code>omnissiah up</code> enforces
        them.
      </p>
      {state.loadError === null ? null : (
        <p role="alert" className="budgets-error">
          Could not load the budgets: {state.loadError}
        </p>
      )}
      {budgets === null ? (
        state.loadError === null ? (
          <Spinner label="Loading budgets…" showLabel />
        ) : null
      ) : (
        <>
          <p>
            Budget day <time dateTime={budgets.day}>{budgets.day}</time> (UTC). Every budget resets
            at{' '}
            <time dateTime={budgets.resets_at} title={new Date(budgets.resets_at).toLocaleString()}>
              {formatUtc(budgets.resets_at)}
            </time>
            .
          </p>
          {budgets.warnings.length === 0 ? null : (
            <div className="budgets-warnings" role="status" aria-label="Budget warnings">
              <strong>
                {budgets.strict_scope_budgets
                  ? 'Strict scope budgets: omnissiah up refuses to start until this is fixed.'
                  : 'Warning'}
              </strong>
              <ul>
                {budgets.warnings.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            </div>
          )}
          <CeilingPanel
            budgets={budgets}
            busy={state.pending.has(CEILING_KEY)}
            error={state.errors.get(CEILING_KEY)}
            onChange={state.setGlobalCap}
          />
          <ScopeBudgetsTable
            scopes={budgets.scopes}
            errors={scopeEntries(state.errors)}
            pending={scopeKeys(state.pending)}
            onChange={state.setScopeBudget}
          />
        </>
      )}
    </section>
  );
}

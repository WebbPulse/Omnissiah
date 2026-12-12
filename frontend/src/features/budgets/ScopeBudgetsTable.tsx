/**
 * The per-scope budgets table: each scope's daily budget with an on/off
 * switch and an inline editor, and today's spend against it.
 */

import { useState, type ReactElement } from 'react';

import { Button } from '../../vendor/webbpulse-ui/src';
import { AmountEditor } from './AmountEditor';
import type { ScopeBudget } from '../../api/budgets';
import { formatUsd } from './format';

/** Props for {@link ScopeBudgetsTable}. */
export interface ScopeBudgetsTableProps {
  /** Every manifest scope's budget, in manifest order. */
  scopes: readonly ScopeBudget[];
  /** The last refused write per scope. */
  errors: ReadonlyMap<string, string>;
  /** The scopes with a write in flight. */
  pending: ReadonlySet<string>;
  /** Sets a scope's budget, or turns it off with null; resolves true once it lands. */
  onChange: (scopeId: string, usd: number | null) => Promise<boolean>;
}

/**
 * Describes where a scope stands against its budget today.
 *
 * @param scope - The scope's budget.
 * @returns One line for the state column.
 */
function stateOf(scope: ScopeBudget): string {
  if (scope.daily_budget_usd === null) {
    return 'No budget of its own; only the global ceiling applies.';
  }
  if (!scope.enabled) {
    return 'Opted out; its budget is not enforced.';
  }
  if (scope.at_cap) {
    return 'At its budget: paused until the reset.';
  }
  return 'Under budget.';
}

/** Props for {@link ScopeBudgetRow}. */
interface ScopeBudgetRowProps {
  /** The scope's budget. */
  scope: ScopeBudget;
  /** The last refused write for the scope, if any. */
  error: string | undefined;
  /** Whether a write is in flight for the scope. */
  busy: boolean;
  /** Sets the budget, or turns it off with null. */
  onChange: (usd: number | null) => Promise<boolean>;
}

/**
 * Renders one scope's row.
 *
 * @param props - The row's props.
 * @returns The row.
 */
function ScopeBudgetRow({ scope, error, busy, onChange }: ScopeBudgetRowProps): ReactElement {
  const [editing, setEditing] = useState(false);
  const budget = scope.daily_budget_usd;
  const on = budget !== null || editing;

  /** Turns the budget off when it has one, and otherwise opens or closes the editor. */
  function toggle(): void {
    if (budget !== null) {
      setEditing(false);
      void onChange(null);
      return;
    }
    setEditing(!editing);
  }

  return (
    <tr aria-busy={busy} className={scope.at_cap && scope.enabled ? 'budgets-row-at-cap' : ''}>
      <th scope="row">
        <code>{scope.scope_id}</code>
        {scope.enabled ? null : <p className="budgets-muted">Opted out</p>}
        {error === undefined ? null : (
          <p role="alert" className="budgets-error">
            {error}
          </p>
        )}
      </th>
      <td>
        <button
          type="button"
          role="switch"
          aria-checked={on}
          aria-label={`Daily budget for ${scope.scope_id}`}
          className="budgets-switch"
          disabled={busy}
          onClick={toggle}
        >
          {on ? 'On' : 'Off'}
        </button>
      </td>
      <td>
        {editing ? (
          <AmountEditor
            label={`Daily budget for ${scope.scope_id} in US dollars`}
            initial={budget}
            busy={busy}
            onSave={onChange}
            onCancel={() => {
              setEditing(false);
            }}
          />
        ) : budget === null ? (
          <span className="budgets-muted">Off</span>
        ) : (
          <div className="budgets-amount">
            {formatUsd(budget)}
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => {
                setEditing(true);
              }}
            >
              Edit <span className="budgets-visually-hidden">{scope.scope_id} budget</span>
            </Button>
          </div>
        )}
      </td>
      <td>{formatUsd(scope.spent_usd)}</td>
      <td>{formatUsd(scope.committed_usd)}</td>
      <td>
        {scope.remaining_usd === null ? '—' : formatUsd(scope.remaining_usd)}
        {budget === null ? null : (
          <meter
            className="budgets-meter"
            aria-label={`Committed against ${scope.scope_id}'s budget`}
            min={0}
            max={budget}
            high={budget * 0.8}
            value={Math.min(scope.committed_usd, budget)}
          />
        )}
      </td>
      <td>{stateOf(scope)}</td>
    </tr>
  );
}

/**
 * Renders the per-scope budgets table.
 *
 * @param props - The table's props.
 * @returns The table.
 */
export function ScopeBudgetsTable({
  scopes,
  errors,
  pending,
  onChange,
}: ScopeBudgetsTableProps): ReactElement {
  return (
    <table className="budgets-table">
      <caption>Scope daily budgets</caption>
      <thead>
        <tr>
          <th scope="col">Scope</th>
          <th scope="col">Budget</th>
          <th scope="col">Daily budget</th>
          <th scope="col">Spent</th>
          <th scope="col">Committed</th>
          <th scope="col">Remaining</th>
          <th scope="col">State</th>
        </tr>
      </thead>
      <tbody>
        {scopes.map((scope) => (
          <ScopeBudgetRow
            key={scope.scope_id}
            scope={scope}
            error={errors.get(scope.scope_id)}
            busy={pending.has(scope.scope_id)}
            onChange={(usd) => onChange(scope.scope_id, usd)}
          />
        ))}
      </tbody>
    </table>
  );
}

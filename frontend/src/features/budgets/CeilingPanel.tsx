/**
 * The day at a glance: spend, committed and remaining against the global
 * ceiling, when the budget day resets, the strict-mode flag and any warnings.
 */

import type { ReactElement } from 'react';
import { Link } from 'react-router-dom';

import type { BudgetsView, CapSource } from '../../api/budgets';
import { paths } from '../../app/paths';
import { Money, Panel, ProgressBar, RelativeTime } from '../../ui';
import { Badge, Button } from '../../vendor/webbpulse-ui/src';
import { formatUtc } from './format';
import { GLOBAL_TARGET } from './useBudgets';

/** What each ceiling source means for the operator. */
const SOURCE_NOTES: Record<CapSource, string> = {
  file: 'Set in the config file.',
  environment:
    'Set by an OMNISSIAH_ environment variable, which overrides the config file. Edits here write the file, but the variable stays in force while it is set.',
  unset: 'No ceiling: turns are not limited by a global daily total.',
};

/** The strict-mode heading over the warnings. */
const STRICT_NOTE = 'Strict scope budgets: omnissiah up refuses to start until this is fixed.';

/** Props for {@link CeilingPanel}. */
export interface CeilingPanelProps {
  /** Today's budgets. */
  budgets: BudgetsView;
  /** Whether a ceiling write is in flight. */
  busy: boolean;
  /** Asks to remove the ceiling. */
  onRemove: () => void;
}

/** Props for {@link Figure}. */
interface FigureProps {
  /** What the figure is. */
  label: string;
  /** The amount, or null for none. */
  amount: number | null;
}

/**
 * Renders one labelled amount.
 *
 * @param props - The label and amount.
 * @returns The figure.
 */
function Figure({ label, amount }: FigureProps): ReactElement {
  return (
    <div className="flex flex-col gap-0.5">
      <dt className="text-xs text-text-muted">{label}</dt>
      <dd className="text-lg text-text">{amount === null ? 'None' : <Money amount={amount} />}</dd>
    </div>
  );
}

/**
 * Renders the warnings, headed by the strict-mode note when it applies.
 *
 * @param props - Today's budgets.
 * @returns The warnings, or nothing when there are none.
 */
function Warnings({ budgets }: Pick<CeilingPanelProps, 'budgets'>): ReactElement | null {
  if (budgets.warnings.length === 0) {
    return null;
  }
  return (
    <div
      role="status"
      aria-label="Budget warnings"
      className="flex flex-col gap-1 rounded-md border border-warning/40 bg-warning/10 p-3 text-sm"
    >
      <strong className="text-text">
        {budgets.strict_scope_budgets ? STRICT_NOTE : 'Warning'}
      </strong>
      <ul className="list-disc pl-5 text-text-muted">
        {budgets.warnings.map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
    </div>
  );
}

/**
 * Renders the ceiling panel.
 *
 * @param props - The panel's props.
 * @returns The panel.
 */
export function CeilingPanel({ budgets, busy, onRemove }: CeilingPanelProps): ReactElement {
  const cap = budgets.ceiling.daily_budget_usd;
  const removable = cap !== null && budgets.ceiling.source === 'file';
  return (
    <Panel
      title="Global daily ceiling"
      actions={
        <div className="flex items-center gap-2">
          {removable ? (
            <Button variant="ghost" size="sm" disabled={busy} onClick={onRemove}>
              Remove ceiling
            </Button>
          ) : null}
          <Button asChild variant="outline" size="sm">
            <Link to={paths.budgets(GLOBAL_TARGET)}>
              {cap === null ? 'Set a ceiling' : 'Edit ceiling'}
            </Link>
          </Button>
        </div>
      }
    >
      <div className="flex flex-col gap-4 p-4 text-sm">
        <div className="flex flex-wrap items-center gap-2">
          {budgets.at_cap ? <Badge variant="destructive">At the ceiling</Badge> : null}
          {budgets.strict_scope_budgets ? (
            <Badge variant="info">Strict scope budgets</Badge>
          ) : (
            <Badge variant="neutral">Lenient scope budgets</Badge>
          )}
          <span className="text-text-muted">{`Budget day ${budgets.day} (UTC), resets`}</span>
          <span className="text-text-muted" title={formatUtc(budgets.resets_at)}>
            <RelativeTime value={budgets.resets_at} />
          </span>
        </div>
        {budgets.at_cap ? (
          <p role="alert" className="text-danger">
            At the global ceiling: no new turns start until the budget resets at{' '}
            {formatUtc(budgets.resets_at)}.
          </p>
        ) : null}
        <dl className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <Figure label="Ceiling" amount={cap} />
          <Figure label="Spent" amount={budgets.spent_usd} />
          <Figure label="Committed" amount={budgets.committed_usd} />
          <Figure label="Remaining" amount={budgets.remaining_usd} />
        </dl>
        {cap === null ? null : (
          <ProgressBar
            value={Math.min(budgets.committed_usd, cap)}
            max={cap}
            label="Committed against the global ceiling"
          />
        )}
        <p className="text-text-muted">
          {SOURCE_NOTES[budgets.ceiling.source]} Committed counts settled spend and what running
          turns still hold.
        </p>
        <Warnings budgets={budgets} />
      </div>
    </Panel>
  );
}

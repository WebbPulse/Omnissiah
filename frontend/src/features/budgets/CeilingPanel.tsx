/**
 * The global daily ceiling: today's spend, committed and remaining against it,
 * when it resets, and the controls to set or remove it.
 */

import { useId, useState, type ReactElement } from 'react';

import { Button } from '../../vendor/webbpulse-ui/src';
import { AmountEditor } from './AmountEditor';
import type { BudgetsView, CapSource } from '../../api/budgets';
import { formatUsd, formatUtc } from './format';

/** What each ceiling source means for the operator. */
const SOURCE_NOTES: Record<CapSource, string> = {
  file: 'Set in the config file.',
  environment:
    'Set by an OMNISSIAH_ environment variable, which overrides the config file. Edits here write the file, but the variable stays in force while it is set.',
  unset: 'No ceiling: turns are not limited by a global daily total.',
};

/** Props for {@link CeilingPanel}. */
export interface CeilingPanelProps {
  /** Today's budgets. */
  budgets: BudgetsView;
  /** Whether a ceiling write is in flight. */
  busy: boolean;
  /** The last refused ceiling write, if any. */
  error: string | undefined;
  /** Sets the ceiling, or removes it with null; resolves true once it lands. */
  onChange: (usd: number | null) => Promise<boolean>;
}

/**
 * Renders the ceiling panel.
 *
 * @param props - The panel's props.
 * @returns The panel.
 */
export function CeilingPanel({ budgets, busy, error, onChange }: CeilingPanelProps): ReactElement {
  const [editing, setEditing] = useState(false);
  const [confirmingRemoval, setConfirmingRemoval] = useState(false);
  const dialogHeading = useId();
  const cap = budgets.ceiling.daily_budget_usd;

  return (
    <section aria-labelledby="ceiling-heading" className="budgets-ceiling">
      <h3 id="ceiling-heading">Global daily ceiling</h3>
      {budgets.at_cap ? (
        <p role="alert" className="budgets-at-cap">
          At the global ceiling: no new turns start until the budget resets at{' '}
          {formatUtc(budgets.resets_at)}.
        </p>
      ) : null}
      <dl className="budgets-figures">
        <div>
          <dt>Ceiling</dt>
          <dd>{cap === null ? 'None' : formatUsd(cap)}</dd>
        </div>
        <div>
          <dt>Spent</dt>
          <dd>{formatUsd(budgets.spent_usd)}</dd>
        </div>
        <div>
          <dt>Committed</dt>
          <dd>{formatUsd(budgets.committed_usd)}</dd>
        </div>
        <div>
          <dt>Remaining</dt>
          <dd>{budgets.remaining_usd === null ? '—' : formatUsd(budgets.remaining_usd)}</dd>
        </div>
      </dl>
      {cap === null ? null : (
        <meter
          className="budgets-meter"
          aria-label="Committed against the global ceiling"
          min={0}
          max={cap}
          high={cap * 0.8}
          value={Math.min(budgets.committed_usd, cap)}
        />
      )}
      <p className="budgets-muted">
        {SOURCE_NOTES[budgets.ceiling.source]} Committed counts settled spend and what running turns
        still hold.
      </p>
      {editing ? (
        <AmountEditor
          label="Global daily ceiling in US dollars"
          initial={cap}
          busy={busy}
          onSave={onChange}
          onCancel={() => {
            setEditing(false);
          }}
        />
      ) : (
        <div className="budgets-actions">
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => {
              setEditing(true);
            }}
          >
            {cap === null ? 'Set a ceiling' : 'Edit ceiling'}
          </Button>
          {cap === null || budgets.ceiling.source !== 'file' ? null : (
            <Button
              variant="ghost"
              disabled={busy}
              onClick={() => {
                setConfirmingRemoval(true);
              }}
            >
              Remove ceiling
            </Button>
          )}
        </div>
      )}
      {error === undefined ? null : (
        <p role="alert" className="budgets-error">
          {error}
        </p>
      )}
      {confirmingRemoval ? (
        <dialog open aria-labelledby={dialogHeading} className="budgets-dialog">
          <h4 id={dialogHeading}>Remove the global ceiling?</h4>
          <p>
            Without a ceiling, only scope budgets limit what agents spend each day. Scopes without a
            budget of their own are not limited at all.
          </p>
          <Button
            variant="destructive"
            onClick={() => {
              setConfirmingRemoval(false);
              void onChange(null);
            }}
          >
            Remove ceiling
          </Button>{' '}
          <Button
            variant="outline"
            onClick={() => {
              setConfirmingRemoval(false);
            }}
          >
            Keep it
          </Button>
        </dialog>
      ) : null}
    </section>
  );
}

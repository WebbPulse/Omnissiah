/**
 * The autonomy control: a four-step segmented control from shadow to act that
 * names what the chosen level permits, with a reset to the manifest's level.
 */

import type { ReactElement } from 'react';

import { AUTONOMY_LEVELS, type AutonomyLevel } from '../../api/contract';
import type { ScopeRow } from '../../api/scopes';
import { Button, cn } from '../../vendor/webbpulse-ui/src';
import { AUTONOMY_DESCRIPTIONS } from './autonomy';

const LEVEL_LABELS: Readonly<Record<AutonomyLevel, string>> = {
  shadow: 'Shadow',
  observe: 'Observe',
  propose: 'Propose',
  act: 'Act',
};

const LEVEL_TONES: Readonly<Record<AutonomyLevel, string>> = {
  shadow: 'bg-autonomy-shadow',
  observe: 'bg-autonomy-observe',
  propose: 'bg-autonomy-propose',
  act: 'bg-autonomy-act',
};

/** Props for {@link AutonomyControl}. */
export interface AutonomyControlProps {
  /** The scope. */
  scope: ScopeRow;
  /** Whether a write is in flight for the scope. */
  busy: boolean;
  /** Called with the chosen level, or null to reset to the manifest's. */
  onChoose: (level: AutonomyLevel | null) => void;
}

/**
 * Renders the autonomy control for one scope.
 *
 * @param props - The scope, whether it is busy and the chooser.
 * @returns The control.
 */
export function AutonomyControl({ scope, busy, onChoose }: AutonomyControlProps): ReactElement {
  const overridden = scope.source === 'override';
  return (
    <div className="flex flex-col gap-3">
      <div
        role="group"
        aria-label={`Autonomy for ${scope.scope_id}`}
        className="inline-flex w-fit rounded-md border border-line p-0.5"
      >
        {AUTONOMY_LEVELS.map((level) => {
          const chosen = level === scope.autonomy;
          return (
            <button
              key={level}
              type="button"
              aria-pressed={chosen}
              disabled={busy}
              title={AUTONOMY_DESCRIPTIONS[level]}
              onClick={() => {
                if (!chosen) {
                  onChoose(level);
                }
              }}
              className={cn(
                'flex items-center gap-2 rounded-sm px-3 py-1 text-sm text-text-muted hover:text-text disabled:opacity-60',
                chosen && 'bg-raised text-text',
              )}
            >
              <span aria-hidden className={cn('size-2 rounded-full', LEVEL_TONES[level])} />
              {LEVEL_LABELS[level]}
            </button>
          );
        })}
      </div>
      <p className="text-sm text-text">{AUTONOMY_DESCRIPTIONS[scope.autonomy]}</p>
      <div className="flex flex-wrap items-center gap-3 text-sm text-text-muted">
        {overridden ? (
          <>
            <span>
              Runtime override. The manifest sets{' '}
              <span className="text-text">{LEVEL_LABELS[scope.manifest_autonomy]}</span>.
            </span>
            <Button
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => {
                onChoose(null);
              }}
            >
              Reset to manifest ({LEVEL_LABELS[scope.manifest_autonomy]})
            </Button>
          </>
        ) : (
          <span>Set by the manifest.</span>
        )}
      </div>
    </div>
  );
}
